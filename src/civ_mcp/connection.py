"""Persistent, reconnectable FireTuner connection to Civilization VI.

Wraps tuner_client.py into a stateful connection manager with:
- Lua state index discovery (GameCore_Tuner, InGame)
- asyncio lock for serializing commands
- Sentinel-based multi-line response collection
- Output prefix parsing (O\x00<context>: <value>)
- Reconnection on connection loss
- A settle window after commands that change game state (SETTLE_SECONDS)
"""

from __future__ import annotations

import asyncio
import logging
import re

from civ_mcp import tuner_client
from civ_mcp.lua._helpers import SENTINEL

log = logging.getLogger(__name__)

# Minimum gap between a command that can change game or UI state and the
# next command sent to the game.
#
# Actions like UnitManager.RequestOperation or UI.RequestPlayerOperation are
# applied by the engine over the following frames, and many callers read the
# effect back with their next command (unit position after a move, the
# production after set_city_production, a popup queue after Close()).
# Every round trip used to end with fixed 0.1 s + 0.2 s drain waits, which
# gave the engine ~0.3 s between any two commands. Those waits are gone, so
# that gap is kept explicitly, but only after commands that need it.
SETTLE_SECONDS = 0.3

# Lua that can change game or UI state (see SETTLE_SECONDS). Deliberately
# broad: a false positive only costs SETTLE_SECONDS, as every command did.
_STATE_CHANGING_LUA = re.compile(
    # UnitManager/CityManager.Request*, UI.RequestPlayerOperation/Action,
    # RequestPolicyChanges, DiplomacyManager.RequestSession, ...
    r"Request[A-Z]\w*\s*\("
    r"|\b(?:AddResponse|CloseSession|SendWorkingDeal|SendActivated|FinishMoves)\s*\("
    r"|NotificationManager\.Dismiss\s*\("
    r"|\bNetwork\.\w+\s*\("  # SaveGame, LoadGame, LeaveGame
    r"|:(?:Set|Change)\w*\s*\("  # GameCore setters, control:SetHide(), ...
    r"|DequeuePopup|PopContext|HideLeaderScreen|SetInterfaceMode"
    r"|\b(?:On)?Close\s*[()]"  # popup Close() / pcall(Close) / pcall(OnClose)
    r"|LuaEvents\.\w+\s*\("
)

# What may follow the final sentinel print without more Lua running after it
# (checked after Lua comments are removed).
_LUA_COMMENT = re.compile(r"--[^\n]*")
_HARMLESS_TAIL = re.compile(r"(?:[\s;)]|\bend\b|\breturn\b)*")


def _needs_settle(lua_code: str) -> bool:
    """Whether the next command must wait SETTLE_SECONDS after this one.

    True for Lua that can change state, and for Lua that keeps running after
    printing the sentinel (its late output or error is drained during the
    wait instead of landing in the next command's reply).
    """
    if _STATE_CHANGING_LUA.search(lua_code):
        return True
    i = lua_code.rfind(SENTINEL)
    if i < 0:
        return False  # no sentinel: the read times out and drains as before
    close = lua_code.find(")", i)
    tail = lua_code[close + 1 :] if close >= 0 else lua_code[i + len(SENTINEL) :]
    return _HARMLESS_TAIL.fullmatch(_LUA_COMMENT.sub("", tail)) is None


class LuaError(Exception):
    """Raised when Lua code execution returns an error."""


class GameConnection:
    """Persistent FireTuner TCP connection to Civ 6."""

    def __init__(self, host: str = "127.0.0.1", port: int = 4318):
        self.host = host
        self.port = port
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self.app_identity: str | None = None  # APP: reply from the last handshake
        self.lua_states: dict[int, str] = {}  # index -> name
        self.gamecore_index: int | None = None
        self.ingame_index: int | None = None
        # Event-loop times: when the last command finished, and before when
        # no command may be sent (see SETTLE_SECONDS).
        self._last_done: float = 0.0
        self._settle_until: float = 0.0
        # Set from sending a command until its reply has been read to the
        # end. Still set when the next command starts, it means the last one
        # was cut short (timeout, Lua error, cancellation) and output from it
        # may still be in flight.
        self._resync: bool = False

    @property
    def is_connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def connect(self) -> None:
        """Connect to Civ 6 and discover Lua state indexes."""
        log.info("Connecting to Civ 6 at %s:%d", self.host, self.port)
        try:
            self._reader, self._writer = await tuner_client.connect(
                self.host, self.port
            )
        except (asyncio.TimeoutError, OSError) as e:
            raise ConnectionError(
                f"Cannot connect to Civ 6 at {self.host}:{self.port}. "
                "Is the game running with EnableTuner=1?"
            ) from e
        app_identity, raw_states = await tuner_client.handshake(
            self._reader, self._writer
        )
        self._resync = False  # fresh stream; the handshake drained it
        self.app_identity = app_identity
        log.info("Connected: %s", app_identity)

        # The state list is alternating [index_number, state_name] pairs
        self.lua_states = tuner_client.pair_lua_states(raw_states)
        self.gamecore_index = tuner_client.find_lua_state(
            self.lua_states, tuner_client.GAMECORE_STATE
        )
        self.ingame_index = tuner_client.find_lua_state(
            self.lua_states, tuner_client.INGAME_STATE
        )

        log.info(
            "Discovered %d Lua states (GameCore=%s, InGame=%s)",
            len(self.lua_states),
            self.gamecore_index,
            self.ingame_index,
        )

    async def disconnect(self) -> None:
        if self._writer and not self._writer.is_closing():
            self._writer.close()
            await self._writer.wait_closed()
        self._writer = None
        self._reader = None

    async def ensure_connected(self) -> None:
        """Connect (or reconnect) if not connected. Raises ConnectionError on failure."""
        if self.is_connected:
            return
        log.info("Connecting to Civ 6...")
        await self.connect()

    async def reconnect(self) -> None:
        """Force a fresh connection and re-discover Lua states."""
        await self.disconnect()
        await self.connect()

    async def _ensure_game_states(self) -> None:
        """Ensure we have GameCore and InGame state indexes.

        If connected but missing game states (e.g. connected at main menu),
        reconnect to re-discover states now that a game may be loaded.
        """
        await self.ensure_connected()
        if self.gamecore_index is None or self.ingame_index is None:
            log.info("Game states not found, reconnecting to re-discover...")
            await self.reconnect()
        if self.gamecore_index is None or self.ingame_index is None:
            raise ConnectionError(
                "GameCore_Tuner/InGame states not found. "
                "Make sure a game is in progress (not at the main menu)."
            )

    async def execute_read(
        self, lua_code: str, timeout: float = 5.0, *, settle: bool | None = None
    ) -> list[str]:
        """Execute Lua in GameCore context (read state). Returns parsed output lines.

        ``settle``: whether the next command waits SETTLE_SECONDS after this
        one. None (default) decides from the Lua code (see _needs_settle).
        """
        await self._ensure_game_states()
        return await self._execute_and_collect(
            self.gamecore_index, lua_code, timeout, settle
        )

    async def execute_write(
        self, lua_code: str, timeout: float = 5.0, *, settle: bool | None = None
    ) -> list[str]:
        """Execute Lua in InGame context (issue commands). Returns parsed output lines.

        ``settle``: as for execute_read.
        """
        await self._ensure_game_states()
        return await self._execute_and_collect(
            self.ingame_index, lua_code, timeout, settle
        )

    async def execute_in_state(
        self,
        state_index: int,
        lua_code: str,
        timeout: float = 5.0,
        *,
        settle: bool | None = None,
    ) -> list[str]:
        """Execute Lua in an arbitrary state index. Returns parsed output lines."""
        return await self._execute_and_collect(state_index, lua_code, timeout, settle)

    def require_settle(self) -> None:
        """Make the next command wait SETTLE_SECONDS after the last one finished.

        For callers that ran a command with ``settle=False`` and then learned
        from its output that it did change state.
        """
        self._settle_until = max(self._settle_until, self._last_done + SETTLE_SECONDS)

    async def settle(self, extra: float = 0.0) -> None:
        """Sleep until SETTLE_SECONDS + ``extra`` after the last command finished.

        For callers that deliberately wait before reading back the effect of
        an action. Those waits used to come on top of the ~0.3 s of fixed
        drain time every round trip had; this keeps the same total.
        """
        loop = asyncio.get_running_loop()
        delay = self._last_done + SETTLE_SECONDS + extra - loop.time()
        if delay > 0:
            await asyncio.sleep(delay)

    async def _execute_and_collect(
        self,
        state_index: int,
        lua_code: str,
        timeout: float,
        settle: bool | None = None,
    ) -> list[str]:
        """Send Lua code and collect output lines until sentinel or timeout.

        Auto-reconnects once on dead socket (e.g. after game crash/reload).
        """
        await self.ensure_connected()
        async with self._lock:
            try:
                return await self._locked_execute(
                    state_index, lua_code, timeout, settle
                )
            except (ConnectionError, OSError, asyncio.IncompleteReadError):
                # Dead socket — reconnect once and retry (still holding lock)
                log.info("Connection lost, reconnecting...")
                await self.reconnect()
                return await self._locked_execute(
                    state_index, lua_code, timeout, settle
                )

    async def _locked_execute(
        self,
        state_index: int,
        lua_code: str,
        timeout: float,
        settle: bool | None = None,
    ) -> list[str]:
        """Inner execute — must be called while holding self._lock."""
        assert self._reader is not None
        assert self._writer is not None
        loop = asyncio.get_running_loop()
        if settle is None:
            settle = _needs_settle(lua_code)

        # Give the engine time to apply the previous command's state change,
        # discarding whatever the game prints meanwhile.
        if self._settle_until > loop.time():
            await tuner_client.drain_messages_until(self._reader, self._settle_until)
        # Drop stale messages.
        if self._resync:
            # The last command was cut short, so its output may still be on
            # the way: wait for it as every command used to. The flag is
            # cleared only once a reply has been read to the end, so it
            # survives a cancellation during this drain.
            await tuner_client.drain_messages(self._reader, timeout=0.1)
        else:
            # Normally nothing is pending; drop what has arrived, no waiting.
            await tuner_client.drain_buffered(self._reader)
        if tuner_client.mid_message(self._reader):
            # An old message stopped arriving partway, and its rest would be
            # read as the start of this command's reply. This command has not
            # been sent, so start over on a fresh connection; nothing runs
            # twice.
            log.warning("Tuner stream stuck mid-message; reconnecting before sending")
            await self.reconnect()

        lines: list[str] = []
        got_sentinel = False
        # Set until this command's reply has been read to the end. Whatever
        # stops it first (timeout, Lua error, lost connection, or cancellation
        # at any await below) leaves it set for the next command.
        self._resync = True
        try:
            await tuner_client.send_message(
                self._writer, tuner_client.TAG_COMMAND, f"CMD:{state_index}:{lua_code}"
            )
            deadline = loop.time() + timeout
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break

                msg = await tuner_client.recv_message_timeout(
                    self._reader, timeout=min(remaining, 2.0)
                )
                if msg is None:
                    break

                if msg.payload.startswith("ERR:"):
                    raise LuaError(msg.payload)

                text = _parse_output(msg.payload)
                if text is not None:
                    if text.strip() == SENTINEL:
                        got_sentinel = True
                        break
                    lines.append(text)
                # Ignore non-output messages (e.g. tag=3 empty ack)
        finally:
            # Recorded before the next await, so neither a Lua error nor a
            # cancellation can skip it: a command that was sent may have
            # changed state even if it was cut short.
            self._last_done = loop.time()
            if settle:
                self.require_settle()

        if got_sentinel:
            # The sentinel is the snippet's last output: drop anything that
            # came with it (e.g. the empty ack) without waiting for more.
            await tuner_client.drain_buffered(self._reader)
            self._resync = False
        else:
            # No sentinel (timeout): late output may follow, drain as before.
            # _resync stays set, so the next command drains again.
            await tuner_client.drain_messages(self._reader, timeout=0.2)
        return lines


def _parse_output(payload: str) -> str | None:
    """Extract value from a print() output message.

    Format: O\\x00<context_name>: <value>
    Returns the value part, or None if not an output message.
    """
    if not payload.startswith("O"):
        return None

    # Find the ': ' separator after the context name
    sep = payload.find(": ", 2)
    if sep >= 0:
        return payload[sep + 2 :]

    # Fallback: strip the O and null byte prefix
    return payload.lstrip("O").lstrip("\x00").strip()
