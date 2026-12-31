"""File-and-log transport to Civilization VI for hotseat sessions.

The game closes its FireTuner port when a hotseat or multiplayer game
loads, so ``GameConnection`` cannot reach it there. This module talks to
the ``civ6-mcp-hotseat-bridge`` UI mod instead (``mods/`` in this repo):

* a request is a small Lua file written into the installed mod's ``UI``
  folder; the mod ``include()``s that file a few times a second and runs a
  command whose id it has not seen before;
* the reply is a run of framed lines the mod prints to the game's
  ``Lua.log``, which this module tails.

``ModBridgeConnection`` has the surface the server uses from
``GameConnection`` and returns printed lines in the same shape, so the
Lua builders and parsers work unchanged. Select it with
``CIV_MCP_TRANSPORT=modbridge``.

In allow-list mode the mod reads only the data format in render_named_request.
The default raw mode uses the following request file (``UI/c6hb_command.lua``), replaced atomically::

    C6HB_COMMAND = { id = "<id>", kind = "lua", code = "<Lua source>" }
    C6HB_COMMAND = { id = "<id>", kind = "call", name = "ping", args = { ... } }

An optional ``seat = <n>`` makes the mod refuse the command unless player
``n`` is the local player. A pinned connection sends it with everything but
the handshake and the ``status`` command; the refusal is raised as
``SeatNotLocalError``.

Reply lines in ``Lua.log`` (the game prefixes each with ``<Context>: ``)::

    C6HB|<id>|B|<protocol>                          command picked up
    C6HB|<id>|P|<n>|<text>                          chunk n: part of a line
    C6HB|<id>|O|<n>|<text>                          chunk n: a line, or its end
    C6HB|<id>|E|<n>|<text>                          chunk n: the command failed
    C6HB|<id>|X|<chunks>|<ok|error>|<seat>|<turn>   end of the reply

and, outside any reply::

    C6HB|0|S|<on|off>|<protocol>|<mode>|<seat>|<reason>   bridge started (or stayed off)
    C6HB|0|T|<seat>|<turn>                                a hotseat turn began

Limits of this transport, all of them consequences of having only the
game's UI Lua state:

* There is no GameCore state. ``execute_read`` runs in the UI context like
  ``execute_write``. The builders that needed a GameCore-only function
  feature-test it and take a UI path instead (see the table in the mod's
  README); one that has no UI equivalent prints ``ERR:UNSUPPORTED|...``.
* No other Lua state can be addressed: ``execute_in_state`` always raises,
  so popups that must be closed from their own state stay open.
* The game lifecycle tools (launch, kill, load a save from the menu) are
  built on the tuner port and process control and do not apply.
* One server per game: nothing stops a second process from overwriting
  the command file.

The hotseat turn flow built on this transport is in ``civ_mcp.hotseat``.
The mod's README records what has been seen working in a live game and
what is still to be checked there.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import math
import os
import re
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.lua._helpers import SENTINEL, lua_str
from civ_mcp.settings import TRANSPORT_MODBRIDGE, transport_name

log = logging.getLogger(__name__)

PROTOCOL = 1
MOD_DIR_NAME = "civ6-mcp-hotseat-bridge"
COMMAND_FILE_NAME = "c6hb_command.lua"
IDLE_COMMAND = (
    "-- Written by the civ6-mcp server. "
    "The hotseat bridge includes this file on every poll.\n"
    "C6HB_COMMAND = nil\n"
)

MODS_DIR_ENV = "CIV_MCP_MODS_DIR"
LUA_LOG_ENV = "CIV_MCP_LUA_LOG"
BRIDGE_SEAT_ENV = "CIV_MCP_BRIDGE_SEAT"

_GAME_NAME = "Sid Meier's Civilization VI"
_SEAT_REFUSAL = (
    "seat: command is for seat "  # the mod's refusal, see handle() in the mod
)

_FRAME_RE = re.compile(
    r"^(?:[^|]*?: )?C6HB\|(?P<id>[A-Za-z0-9_-]+)\|(?P<kind>[STBPOEX])\|(?P<rest>.*)$"
)


class BridgeReplyError(LuaError):
    """A reply arrived but is not usable: chunks are missing or malformed.

    A ``LuaError`` rather than a ``ConnectionError`` on purpose: the command
    did run in the game, so nothing may treat this as "not sent, try again".
    """


class SeatNotLocalError(Exception):
    """A command for one hotseat seat was refused: another player is local.

    Deliberately neither a ``LuaError`` nor a ``ConnectionError``. Nothing is
    wrong with the Lua or the connection, nothing was run, and the server
    reports it as "not your turn yet" instead of as a failure.
    """

    def __init__(self, required_seat: int, local_seat: int | None):
        self.required_seat = required_seat
        self.local_seat = local_seat
        who = "another player" if local_seat is None else f"seat {local_seat}"
        super().__init__(
            f"Waiting: it is {who}'s turn at the keyboard, not seat "
            f"{required_seat}'s. Nothing was sent to the game. Call hotseat_status "
            "to see when your seat comes round."
        )


_ENV_SEAT = object()  # "read CIV_MCP_BRIDGE_SEAT", as opposed to None = unpinned


# ---------------------------------------------------------------------------
# Where the game keeps its mods and its log
# ---------------------------------------------------------------------------


def _windows_documents_dir() -> Path:
    """The user's Documents folder, which may be redirected (OneDrive)."""
    try:
        import ctypes
        from ctypes import wintypes

        buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
        # CSIDL_PERSONAL (5), SHGFP_TYPE_CURRENT (0)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0:
            if buf.value:
                return Path(buf.value)
    except Exception:  # no shell32, or not really Windows
        pass
    return Path.home() / "Documents"


def default_mods_dir(environ: Mapping[str, str] | None = None) -> Path:
    """The game's user Mods folder: ``CIV_MCP_MODS_DIR`` or the per-OS default.

    Only the Windows default has been checked against a real install.
    """
    env = os.environ if environ is None else environ
    override = env.get(MODS_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        return _windows_documents_dir() / "My Games" / _GAME_NAME / "Mods"
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
        return base / _GAME_NAME / _GAME_NAME / "Mods"
    return Path.home() / ".local/share/aspyr-media" / _GAME_NAME / "Mods"


def default_lua_log(environ: Mapping[str, str] | None = None) -> Path:
    """The game's Lua.log: ``CIV_MCP_LUA_LOG`` or the per-OS default.

    Only the Windows default has been checked against a real install.
    """
    env = os.environ if environ is None else environ
    override = env.get(LUA_LOG_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        local = env.get("LOCALAPPDATA", "").strip()
        base = Path(local) if local else Path.home() / "AppData" / "Local"
        return base / "Firaxis Games" / _GAME_NAME / "Logs" / "Lua.log"
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / _GAME_NAME
        return base / "Firaxis Games" / _GAME_NAME / "Logs" / "Lua.log"
    base = Path.home() / ".local/share/aspyr-media" / _GAME_NAME
    return base / "Logs" / "Lua.log"


def bridge_seat(environ: Mapping[str, str] | None = None) -> int | None:
    """``CIV_MCP_BRIDGE_SEAT``: the one player id this server may act for."""
    env = os.environ if environ is None else environ
    raw = env.get(BRIDGE_SEAT_ENV, "").strip()
    if not raw:
        return None
    try:
        seat = int(raw)
    except ValueError:
        raise ValueError(
            f"{BRIDGE_SEAT_ENV} must be a player id (a whole number), got {raw!r}"
        ) from None
    if seat < 0:
        raise ValueError(f"{BRIDGE_SEAT_ENV} must not be negative, got {seat}")
    return seat


# ---------------------------------------------------------------------------
# Request file
# ---------------------------------------------------------------------------


def _lua_value(value: object) -> str:
    """A plain Python value as a Lua literal (arguments of a named command)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("command arguments must be finite numbers")
        return repr(value)
    if isinstance(value, str):
        return lua_str(value)
    raise ValueError(
        f"command arguments must be str, int, float or bool, not {type(value).__name__}"
    )


def render_named_request(
    request_id: str, name: str, args: tuple[object, ...], seat: int | None
) -> str:
    """Data only. The named API currently takes no arguments except echo's string."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id) or request_id == "0":
        raise ValueError("invalid request id")
    if not re.fullmatch(r"[a-z_]{1,32}", name):
        raise ValueError("invalid command name")
    if args and (name != "echo" or len(args) != 1 or not isinstance(args[0], str)):
        raise ValueError("only echo accepts one string argument")
    payload = args[0].encode("utf-8").hex() if args else ""
    if len(payload) > 400:
        raise ValueError("echo argument too long")
    return f"C6HB|{request_id}|{seat if seat is not None else '-'}|{name}|{payload}"


def render_command(
    request_id: str,
    *,
    code: str | None = None,
    name: str | None = None,
    args: tuple[object, ...] = (),
    seat: int | None = None,
) -> str:
    """The text of a command file: raw Lua (``code``) or a named call (``name``)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id) or request_id == "0":
        raise ValueError(f"bad request id {request_id!r}")
    if (code is None) == (name is None):
        raise ValueError("give exactly one of code and name")
    fields = [f"id = {lua_str(request_id)}"]
    if seat is not None:
        fields.append(f"seat = {int(seat)}")
    if code is not None:
        fields.append('kind = "lua"')
        fields.append(f"code = {lua_str(code)}")
    else:
        fields.append('kind = "call"')
        fields.append(f"name = {lua_str(name)}")
        rendered = ", ".join(_lua_value(a) for a in args)
        fields.append(f"args = {{ {rendered} }}")
    return (
        "-- Written by the civ6-mcp server. "
        "The hotseat bridge includes this file on every poll.\n"
        "C6HB_COMMAND = { " + ", ".join(fields) + " }\n"
    )


# ---------------------------------------------------------------------------
# Lua.log
# ---------------------------------------------------------------------------


class LogTail:
    """Reads what is appended to a log file, and notices when it starts over.

    The game empties Lua.log when it launches. If the file is now shorter
    than what was already read, it is a new log. If it is a new log that
    has already grown past that point, the bytes just before the read
    position are no longer the ones last seen there. In both cases reading
    restarts from the top of the file and ``restarts`` goes up by one.
    """

    _PROBE = 48  # bytes before the read position that are compared

    def __init__(self, path: Path):
        self.path = path
        self.restarts = 0
        self._offset = 0
        self._probe = b""  # the last bytes read, ending at _offset
        self._pending = b""  # a last line with no newline yet

    def _reset(self) -> None:
        self._offset = 0
        self._probe = b""
        self._pending = b""

    def seek_end(self) -> None:
        """Skip everything already in the file."""
        self._reset()
        try:
            with open(self.path, "rb") as f:
                end = f.seek(0, os.SEEK_END)
                start = max(0, end - self._PROBE)
                f.seek(start)
                self._probe = f.read(end - start)
                self._offset = start + len(self._probe)
        except OSError:
            self._reset()

    def read_lines(self) -> list[str]:
        """Complete lines appended since the last call."""
        try:
            with open(self.path, "rb") as f:
                size = f.seek(0, os.SEEK_END)
                restarted = size < self._offset
                if not restarted and self._probe:
                    f.seek(self._offset - len(self._probe))
                    restarted = f.read(len(self._probe)) != self._probe
                if restarted:
                    self._reset()
                    self.restarts += 1
                if size == self._offset:
                    return []
                f.seek(self._offset)
                data = f.read(size - self._offset)
        except OSError:
            return []  # missing or locked right now; try again next time
        self._offset += len(data)
        self._probe = (self._probe + data)[-self._PROBE :]
        parts = (self._pending + data).split(b"\n")
        self._pending = parts.pop()
        return [p.rstrip(b"\r").decode("utf-8", errors="replace") for p in parts]


@dataclass(frozen=True)
class BridgeStatus:
    """The bridge's own account of itself, from its start line in Lua.log."""

    active: bool
    protocol: int
    mode: str  # "raw-lua" or "allow-list"
    seat: int
    reason: str


def _to_int(text: str, default: int = -1) -> int:
    try:
        return int(text)
    except ValueError:
        return default


def _parse_status(rest: str) -> BridgeStatus | None:
    parts = rest.split("|", 4)
    if len(parts) != 5 or parts[0] not in ("on", "off"):
        return None
    return BridgeStatus(
        active=parts[0] == "on",
        protocol=_to_int(parts[1], 0),
        mode=parts[2],
        seat=_to_int(parts[3]),
        reason=parts[4],
    )


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


class ModBridgeConnection:
    """Runs Lua in a hotseat game through the hotseat bridge mod.

    Drop-in for ``GameConnection`` where the server holds one. There is one
    Lua state, the mod's UI context; ``execute_read`` and ``execute_write``
    both run there, and ``gamecore_index`` and ``ingame_index`` are both 0
    once the bridge has answered. ``execute_in_state`` always fails: code
    written for another context's Lua state (a popup's ``Close``,
    ``ContextPtr:SetHide``) must not run in the bridge's own context.

    ``seat`` pins the connection to one player id: the mod then refuses
    every command while another player is local, and the refusal surfaces
    as ``SeatNotLocalError``. Left out, it is read from
    ``CIV_MCP_BRIDGE_SEAT``; pass ``None`` for an unpinned connection that
    acts for whoever is at the keyboard. A hotseat hand-off screen already
    exposes the next seat's data, so an agent should always run pinned.
    """

    has_gamecore = False  # read by code that must not rely on GameCore

    poll_interval = 0.05  # seconds between looks at Lua.log while waiting
    min_timeout = 2.0  # the mod polls every 0.2 s and the log is not instant
    connect_timeout = 3.0
    write_attempts = 40  # tries at replacing the command file (it may be open)
    write_retry_delay = 0.025

    def __init__(
        self,
        mods_dir: Path | str | None = None,
        lua_log: Path | str | None = None,
        seat: int | None | object = _ENV_SEAT,
    ):
        if seat is _ENV_SEAT:
            seat = bridge_seat()
        mods = Path(mods_dir) if mods_dir is not None else default_mods_dir()
        self.mod_dir = mods / MOD_DIR_NAME
        self.command_path = self.mod_dir / "UI" / COMMAND_FILE_NAME
        self.lua_log = Path(lua_log) if lua_log is not None else default_lua_log()
        self.required_seat = seat
        # What callers read off a GameConnection.
        self.host = "modbridge"
        self.port = 0
        self.app_identity: str | None = None
        self.lua_states: dict[int, str] = {}
        self.gamecore_index: int | None = None
        self.ingame_index: int | None = None
        # What only this transport knows.
        self.status: BridgeStatus | None = None
        self.local_seat: int | None = None  # Game.GetLocalPlayer() at the last reply
        self.game_turn: int | None = None
        self._tail = LogTail(self.lua_log)
        self._lock = asyncio.Lock()
        self._connected = False
        self._ids = itertools.count(1)
        self.turn_lines = 0  # hand-off ("T") lines seen in Lua.log so far

    # -- GameConnection surface ------------------------------------------

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        """Check the mod is installed and answering in a hotseat game."""
        async with self._lock:
            if not self._connected:
                await self._connect_locked()

    async def _connect_locked(self) -> None:
        self._forget_game()
        if not self.command_path.parent.is_dir():
            raise ConnectionError(
                f"Hotseat bridge mod not found at {self.mod_dir}. Copy "
                f"mods/{MOD_DIR_NAME} from the civ6-mcp repo into the game's Mods "
                f"folder (set {MODS_DIR_ENV} if it is somewhere else) and enable "
                "it under Additional Content."
            )
        if not self.lua_log.exists():
            raise ConnectionError(
                f"Lua.log not found at {self.lua_log} (set {LUA_LOG_ENV} if it is "
                "somewhere else). Is Civ 6 running?"
            )
        # Mark the end first, then look back: a start line printed in between
        # is seen by one of the two, never missed by both.
        self._tail.seek_end()
        self.status = self._last_status_in_log()
        if self.status is not None and not self.status.active:
            raise ConnectionError(
                "The hotseat bridge mod is loaded but switched itself off: "
                f"{self.status.reason}. It only runs in a local hotseat game."
            )
        try:
            # The handshake must work for either seat and in either mode.
            lines = await self._round_trip(
                name="ping", timeout=self.connect_timeout, pinned=False
            )
        except LuaError as e:
            raise ConnectionError(f"Hotseat bridge answered with an error: {e}") from e
        if lines != ["pong"]:
            raise ConnectionError(f"Hotseat bridge gave an unexpected answer: {lines}")
        self._connected = True
        mode = self.status.mode if self.status else "unknown mode"
        self.app_identity = f"civ6-mcp hotseat bridge (protocol {PROTOCOL}, {mode})"
        self.lua_states = {}  # no other state can be addressed
        self.gamecore_index = 0
        self.ingame_index = 0
        log.info("Hotseat bridge connected, local seat %s", self.local_seat)

    async def disconnect(self) -> None:
        async with self._lock:
            self._forget_game()

    async def ensure_connected(self) -> None:
        if not self._connected:
            await self.connect()

    async def reconnect(self) -> None:
        await self.disconnect()
        await self.connect()

    async def execute_read(self, lua_code: str, timeout: float = 5.0) -> list[str]:
        """Run Lua in the UI context (there is no GameCore state in hotseat)."""
        return await self._execute(lua_code, timeout)

    async def execute_write(
        self, lua_code: str, timeout: float = 5.0, *, replay_on_disconnect: bool = False
    ) -> list[str]:
        """Match GameConnection's write API. The bridge never replays commands."""
        return await self._execute(lua_code, timeout)

    async def execute_in_state(
        self, state_index: int, lua_code: str, timeout: float = 5.0
    ) -> list[str]:
        """Refused: the bridge cannot reach any Lua state but its own."""
        raise LuaError(
            "ERR:UNSUPPORTED|The hotseat bridge runs Lua in its own UI context "
            "only; it cannot run code in another Lua state (state "
            f"{state_index})."
        )

    # -- Extras ------------------------------------------------------------

    async def call(
        self, name: str, *args: object, timeout: float = 5.0, pinned: bool = True
    ) -> list[str]:
        """Run one of the mod's named (allow-list) commands.

        ``pinned=False`` sends it without the seat pin, for the commands
        that must answer whoever is local (``status``, ``ping``).
        """
        await self.ensure_connected()
        async with self._lock:
            return await self._round_trip(
                name=name, args=args, timeout=timeout, pinned=pinned
            )

    async def wait_for_turn_line(self, seen: int, timeout: float) -> bool:
        """Wait, without sending anything to the game, for a hand-off line.

        ``seen`` is the value of ``turn_lines`` the caller last looked at.
        True as soon as the mod has printed another "a turn began" line
        (which also updates ``local_seat`` and ``game_turn``), False on
        timeout. Reading the log does not touch the game, so this is safe
        while AI players are moving.
        """
        deadline = time.monotonic() + timeout
        async with self._lock:
            while True:
                for line in self._tail.read_lines():
                    m = _FRAME_RE.match(line)
                    if m and m.group("id") == "0":
                        self._note_unsolicited(m.group("kind"), m.group("rest"))
                if self.turn_lines > seen:
                    return True
                if time.monotonic() >= deadline:
                    return False
                await asyncio.sleep(self.poll_interval)

    # -- Internals ---------------------------------------------------------

    def _forget_game(self) -> None:
        self._connected = False
        self.lua_states = {}
        self.gamecore_index = None
        self.ingame_index = None

    async def _execute(self, lua_code: str, timeout: float) -> list[str]:
        await self.ensure_connected()
        async with self._lock:
            return await self._round_trip(code=lua_code, timeout=timeout)

    def _next_id(self) -> str:
        return f"{os.getpid():x}-{int(time.time() * 1000):x}-{next(self._ids)}"

    def _last_status_in_log(self) -> BridgeStatus | None:
        """The newest bridge start line in the last 2 MB of Lua.log, if any."""
        try:
            with open(self.lua_log, "rb") as f:
                size = f.seek(0, os.SEEK_END)
                f.seek(max(0, size - 2 * 1024 * 1024))
                text = f.read().decode("utf-8", errors="replace")
        except OSError:
            return None
        for line in reversed(text.splitlines()):
            m = _FRAME_RE.match(line)
            if m and m.group("kind") == "S":
                status = _parse_status(m.group("rest"))
                if status is not None:
                    return status
        return None

    async def _replace_command_file(self, path: Path, text: str) -> None:
        """Put ``text`` in the command file in one step, so the mod never
        includes half of it."""
        tmp = path.with_suffix(".tmp")
        data = text.encode("utf-8")
        last: OSError | None = None
        for _ in range(self.write_attempts):
            try:
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, path)
                return
            except PermissionError as e:  # Windows: the game has it open right now
                last = e
                await asyncio.sleep(self.write_retry_delay)
            except OSError as e:
                raise ConnectionError(f"Cannot write {path}: {e}") from e
        raise ConnectionError(f"Cannot write {path}: {last}")

    def _note_unsolicited(self, kind: str, rest: str) -> None:
        """Take in a start (S) or turn (T) line. Raises if the bridge went off."""
        if kind == "S":
            status = _parse_status(rest)
            if status is None:
                return
            self.status = status
            if status.seat >= 0:
                self.local_seat = status.seat
            if not status.active:
                self._forget_game()
                raise ConnectionError(
                    "The hotseat bridge mod switched itself off: "
                    f"{status.reason}. It only runs in a local hotseat game."
                )
        elif kind == "T":
            parts = rest.split("|")
            if len(parts) == 2:
                self.local_seat = _to_int(parts[0])
                self.game_turn = _to_int(parts[1])
                self.turn_lines += 1

    async def _round_trip(
        self,
        *,
        timeout: float,
        code: str | None = None,
        name: str | None = None,
        args: tuple[object, ...] = (),
        pinned: bool = True,
    ) -> list[str]:
        """Send one command and return its printed lines. Hold the lock."""
        request_id = self._next_id()
        timeout = max(timeout, self.min_timeout)
        # Whatever was logged before this command is not its reply.
        for line in self._tail.read_lines():
            m = _FRAME_RE.match(line)
            if m and m.group("id") == "0":
                self._note_unsolicited(m.group("kind"), m.group("rest"))
        seat = self.required_seat if pinned else None
        if self.status and self.status.mode == "allow-list":
            if code is not None or name is None:
                raise LuaError("Raw Lua is disabled by the hotseat bridge")
            text = render_named_request(request_id, name, args, seat)
            path = self.command_path.with_suffix(".txt")
            idle = ""
        else:
            text = render_command(
                request_id, code=code, name=name, args=args, seat=seat
            )
            path = self.command_path
            idle = IDLE_COMMAND
        await self._replace_command_file(path, text)
        try:
            return await self._collect(request_id, timeout)
        finally:
            try:
                await self._replace_command_file(path, idle)
            except ConnectionError as e:
                log.warning("Could not clear the bridge command file: %s", e)

    async def _collect(self, request_id: str, timeout: float) -> list[str]:
        deadline = time.monotonic() + timeout
        picked_up = False
        chunks: dict[int, tuple[str, str]] = {}
        while True:
            for line in self._tail.read_lines():
                m = _FRAME_RE.match(line)
                if not m:
                    continue
                kind, rest = m.group("kind"), m.group("rest")
                if m.group("id") == "0":
                    self._note_unsolicited(kind, rest)
                    continue
                if m.group("id") != request_id:
                    continue  # the reply to some other command
                if kind == "B":
                    picked_up = True
                elif kind in "POE":
                    number, sep, body = rest.partition("|")
                    if not sep or not number.isdigit():
                        raise BridgeReplyError(
                            f"ERR:hotseat bridge sent a malformed line: {line[:200]}"
                        )
                    chunks[int(number)] = (kind, body)
                elif kind == "X":
                    return self._assemble(rest, chunks)
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(self.poll_interval)
        if picked_up or chunks:
            # The command ran; only the end of its reply is missing.
            raise BridgeReplyError(
                f"ERR:hotseat bridge reply to {request_id} was still incomplete "
                f"after {timeout:.0f}s ({len(chunks)} chunks, no end marker). The "
                "command ran in the game; check the game state before repeating it."
            )
        self._forget_game()
        raise ConnectionError(
            f"No reply from the hotseat bridge within {timeout:.0f}s. Is a hotseat "
            f"game loaded with the '{MOD_DIR_NAME}' mod enabled? The bridge stays "
            "off outside hotseat, and does not run while the game is loading."
        )

    def _assemble(self, end: str, chunks: dict[int, tuple[str, str]]) -> list[str]:
        """Turn the chunks of a finished reply into printed lines."""
        parts = end.split("|")
        if len(parts) != 4 or not parts[0].isdigit() or parts[1] not in ("ok", "error"):
            raise BridgeReplyError(
                f"ERR:hotseat bridge sent a malformed end marker: {end}"
            )
        count, status = int(parts[0]), parts[1]
        self.local_seat = _to_int(parts[2])
        self.game_turn = _to_int(parts[3])
        missing = [n for n in range(1, count + 1) if n not in chunks]
        if missing or len(chunks) != count:
            raise BridgeReplyError(
                f"ERR:hotseat bridge reply is truncated: the game sent {count} "
                f"chunks, {count - len(missing)} arrived (first missing: "
                f"{missing[0] if missing else 'none'}). The command ran in the game."
            )
        lines: list[str] = []
        partial: list[str] = []
        errors: list[str] = []
        for n in range(1, count + 1):
            kind, body = chunks[n]
            if kind == "P":
                partial.append(body)
            elif kind == "O":
                lines.append("".join(partial) + body)
                partial = []
            else:
                errors.append(body)
        if partial:
            raise BridgeReplyError(
                "ERR:hotseat bridge reply is truncated: it ends in the middle of a line."
            )
        if errors and errors[0].startswith(_SEAT_REFUSAL):
            raise SeatNotLocalError(
                self.required_seat if self.required_seat is not None else -1,
                self.local_seat,
            )
        if status == "error" or errors:
            raise LuaError("ERR:" + (" / ".join(errors) or "the command failed"))
        # Same shape as GameConnection: the lines printed before the sentinel.
        for i, line in enumerate(lines):
            if line.strip() == SENTINEL:
                return lines[:i]
        return lines


def create_connection(
    environ: Mapping[str, str] | None = None,
) -> GameConnection | ModBridgeConnection:
    """The connection the server should use, chosen by ``CIV_MCP_TRANSPORT``."""
    if transport_name(environ) == TRANSPORT_MODBRIDGE:
        log.info("Transport: hotseat bridge mod (file and Lua.log)")
        return ModBridgeConnection(
            mods_dir=default_mods_dir(environ),
            lua_log=default_lua_log(environ),
            seat=bridge_seat(environ),
        )
    return GameConnection()
