"""Persistent, reconnectable FireTuner connection to Civilization VI.

Wraps tuner_client.py into a stateful connection manager with:
- Lua state index discovery (GameCore_Tuner, InGame)
- asyncio lock for serializing commands
- Sentinel-based multi-line response collection
- Output prefix parsing (O\x00<context>: <value>)
- Reconnection on connection loss
"""

from __future__ import annotations

import asyncio
import logging

from civ_mcp import settings, tuner_broker, tuner_client
from civ_mcp.lua._helpers import SENTINEL

log = logging.getLogger(__name__)


# How long a command may wait in a broker's queue before its own timeout starts.
_BROKER_QUEUE_WAIT = 60.0


class LuaError(Exception):
    """Raised when Lua code execution returns an error."""


class GameConnection:
    """Persistent FireTuner TCP connection to Civ 6."""

    def __init__(self, host: str | None = None, port: int | None = None):
        """With no port given (and none in CIV_MCP_TUNER_PORT), each connect
        uses a tuner broker if one is running and the game's own port if not.
        """
        env_host, env_port = settings.tuner_endpoint()
        self.host = host or env_host
        self._fixed_port = port if port is not None else env_port
        self.port = self._fixed_port or tuner_client.DEFAULT_PORT
        self.via_broker = False
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self.app_identity: str | None = None  # APP: reply from the last handshake
        self.lua_states: dict[int, str] = {}  # index -> name
        self.gamecore_index: int | None = None
        self.ingame_index: int | None = None

    @property
    def is_connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def connect(self) -> None:
        """Connect to Civ 6 and discover Lua state indexes."""
        self.via_broker = False
        if self._fixed_port is None:
            self.port = tuner_client.DEFAULT_PORT
        # Only the broker's own port is ever asked "are you a broker?": the
        # game's tuner is not sent requests it does not know.
        if settings.broker_enabled() and self._fixed_port in (
            None,
            settings.broker_port(),
        ):
            await self._try_broker()
        if not self.via_broker:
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
        try:
            # Through a broker the two handshake requests queue behind other
            # clients like any request, so allow for that wait.
            app_identity, raw_states = await tuner_client.handshake(
                self._reader,
                self._writer,
                reply_timeout=5.0 + (_BROKER_QUEUE_WAIT if self.via_broker else 0),
            )
            if self.via_broker and not raw_states:
                raise ConnectionError("no reply")
        except (asyncio.IncompleteReadError, OSError) as e:
            # A broker hangs up when it has no game to talk to, and gives no
            # reply at all if the game never answers the handshake.
            await self.disconnect()
            via = "the tuner broker at " if self.via_broker else ""
            raise ConnectionError(
                f"Connection to {via}{self.host}:{self.port} closed during the "
                "handshake. Is the game running with EnableTuner=1?"
            ) from e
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

    async def _try_broker(self) -> None:
        """Use a tuner broker for this connection if one answers."""
        port = settings.broker_port()
        try:
            reader, writer = await tuner_client.connect(self.host, port, timeout=0.25)
        except (asyncio.TimeoutError, OSError):
            return
        try:
            await tuner_client.send_message(
                writer, tuner_client.TAG_HANDSHAKE, tuner_broker.STATUS_REQUEST
            )
            reply = await tuner_client.recv_message_timeout(reader, timeout=1.0)
            status = tuner_broker.parse_status(reply.payload) if reply else None
        except (asyncio.IncompleteReadError, OSError):
            status = None
        if status is None:  # something else is listening there
            writer.close()
            return
        if status.get("settling"):
            # The broker has only just taken the game's connection and is
            # leaving a possibly starting game alone. Do not fall back to the
            # game's own port, and do not make the broker hang up on us.
            writer.close()
            held = float(status.get("game_for") or 0.0)
            wait = max(0.0, float(status.get("settle") or 0.0) - held)
            raise ConnectionError(
                f"The tuner broker took the game's connection {held:.0f} s ago "
                f"and leaves a starting game alone for {status.get('settle'):.0f} s. "
                f"Try again in about {wait:.0f} s."
            )
        # A broker without the game right now still gets the connection: it
        # takes the game's port on the first request, and hangs up if it
        # cannot, which the handshake reports as a connection error.
        log.info("Using the tuner broker at %s:%d", self.host, port)
        self._reader, self._writer = reader, writer
        self.port = port
        self.via_broker = True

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

    async def refresh_states(self) -> None:
        """Ask again which Lua states exist, on the connection already open.

        For a client that waits at the main menu for a game to load: one
        handshake, no new connection. Connects first if not connected.
        """
        if not self.is_connected:
            await self.connect()
            return
        async with self._lock:
            try:
                app_identity, raw_states = await tuner_client.handshake(
                    self._reader,
                    self._writer,
                    reply_timeout=5.0 + (_BROKER_QUEUE_WAIT if self.via_broker else 0),
                )
            except (asyncio.IncompleteReadError, OSError) as e:
                await self.disconnect()
                raise ConnectionError(
                    f"Connection to {self.host}:{self.port} closed during the handshake."
                ) from e
        if app_identity == "<no response>" and not raw_states:
            await self.disconnect()
            raise ConnectionError(
                f"No answer to the handshake from {self.host}:{self.port}."
            )
        self.app_identity = app_identity
        self.lua_states = tuner_client.pair_lua_states(raw_states)
        self.gamecore_index = tuner_client.find_lua_state(
            self.lua_states, tuner_client.GAMECORE_STATE
        )
        self.ingame_index = tuner_client.find_lua_state(
            self.lua_states, tuner_client.INGAME_STATE
        )

    @property
    def has_game_states(self) -> bool:
        return self.gamecore_index is not None and self.ingame_index is not None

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

    async def execute_read(self, lua_code: str, timeout: float = 5.0) -> list[str]:
        """Execute Lua in GameCore context (read state). Returns parsed output lines."""
        await self._ensure_game_states()
        return await self._execute_and_collect("gamecore_index", lua_code, timeout)

    async def execute_write(
        self, lua_code: str, timeout: float = 5.0, *, replay_on_disconnect: bool = True
    ) -> list[str]:
        """Execute InGame Lua. Disable replay for actions that cannot run twice."""
        await self._ensure_game_states()
        return await self._execute_and_collect(
            "ingame_index", lua_code, timeout, replay_on_disconnect=replay_on_disconnect
        )

    async def execute_in_state(
        self, state_index: int, lua_code: str, timeout: float = 5.0
    ) -> list[str]:
        """Execute Lua in an arbitrary state index. Returns parsed output lines."""
        return await self._execute_and_collect(state_index, lua_code, timeout)

    async def _execute_and_collect(
        self,
        state: int | str,
        lua_code: str,
        timeout: float,
        *,
        replay_on_disconnect: bool = True,
    ) -> list[str]:
        """Send Lua code and collect output lines until sentinel or timeout.

        ``state`` is a state index, or the name of the attribute that holds
        one ("gamecore_index" / "ingame_index"). A named state is looked up
        again after a reconnect: a restarted game numbers its states afresh.

        Auto-reconnects once on dead socket (e.g. after game crash/reload).
        """
        await self.ensure_connected()
        async with self._lock:
            try:
                return await self._locked_execute(
                    self._state_index(state), lua_code, timeout
                )
            except (ConnectionError, OSError, asyncio.IncompleteReadError):
                # A lost reply does not tell us whether the game acted.
                log.info("Connection lost, reconnecting...")
                await self.reconnect()
                if not replay_on_disconnect:
                    raise
                return await self._locked_execute(
                    self._state_index(state), lua_code, timeout
                )

    def _state_index(self, state: int | str) -> int:
        if isinstance(state, int):
            return state
        index = getattr(self, state)
        if index is None:
            raise ConnectionError(
                "GameCore_Tuner/InGame states not found. "
                "Make sure a game is in progress (not at the main menu)."
            )
        return index

    async def _locked_execute(
        self, state_index: int, lua_code: str, timeout: float
    ) -> list[str]:
        """Inner execute — must be called while holding self._lock."""
        assert self._reader is not None
        assert self._writer is not None

        # Drain any stale messages
        await tuner_client.drain_messages(self._reader, timeout=0.1)

        await tuner_client.send_message(
            self._writer, tuner_client.TAG_COMMAND, f"CMD:{state_index}:{lua_code}"
        )

        lines: list[str] = []
        finished = False  # saw the sentinel
        loop = asyncio.get_running_loop()
        # Through a broker the command may wait its turn behind other
        # clients. The broker says when it goes to the game; only then does
        # silence mean anything, and only then does ``timeout`` start.
        queued = self.via_broker
        deadline = loop.time() + timeout + (_BROKER_QUEUE_WAIT if queued else 0)

        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break

            msg = await tuner_client.recv_message_timeout(
                self._reader, timeout=min(remaining, 2.0)
            )
            if msg is None:
                if queued:
                    continue
                break

            if msg.payload == tuner_broker.DISPATCHED_NOTICE:
                queued = False
                deadline = loop.time() + timeout
                continue

            if msg.payload.startswith("ERR:"):
                raise LuaError(msg.payload)

            text = _parse_output(msg.payload)
            if text is not None:
                if text.strip() == SENTINEL:
                    finished = True
                    break
                lines.append(text)
            # Ignore non-output messages (e.g. tag=3 empty ack)

        if self.via_broker and not finished:
            # Gave up waiting: tell the broker, so other clients can go on.
            await tuner_client.send_message(
                self._writer,
                tuner_client.TAG_HANDSHAKE,
                tuner_broker.RELEASE_REQUEST,
            )

        # Drain any trailing unsolicited output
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
