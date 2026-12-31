"""Stand-ins for the game side of the hotseat bridge, for offline tests.

Two of them, and it matters which one a test uses:

``LuaGame``
    Runs the mod's real Lua (``mods/civ6-mcp-hotseat-bridge/UI``) under
    lupa (Lua 5.1) with the game's globals stubbed: ``include``, ``print``,
    ``GameConfiguration``, ``Game``, ``Players``, ``PlayerConfigurations``,
    ``ContextPtr`` (including the hand-off screen's controls), ``UIManager``,
    ``Events`` and a three-line model of hotseat turn order. The mod's logic is real; everything the game would supply is
    not. In particular ``include`` here re-reads the command file from disk
    on every call because this stub was written to; whether the game's
    ``include`` does is a thing to verify in the game.

``ScriptedMod``
    No Lua at all: a thread that watches the command file and appends
    whatever log lines the test's responder returns. For replies the real
    mod never produces (lost chunks, wrong ids, a log that starts over).
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MOD_SOURCE = REPO / "mods" / "civ6-mcp-hotseat-bridge"
MOD_UI = MOD_SOURCE / "UI"
CONTEXT = "C6HotseatBridge"

RAW_LUA_SWITCH = "local ALLOW_RAW_LUA = true"

_STUB_GAME = """
STUB = STUB or {}
INCLUDES = {}
GameConfiguration = {
    IsHotseat = function() return STUB.hotseat end,
    IsNetworkMultiplayer = function() return STUB.network end,
    IsInternetMultiplayer = function() return false end,
    IsPlayByCloud = function() return STUB.cloud end,
}
Game = {
    GetLocalPlayer = function() return STUB.seat end,
    GetCurrentGameTurn = function() return STUB.turn end,
}
Players = setmetatable({}, { __index = function()
    return { IsTurnActive = function() return STUB.active end }
end })
PlayerConfigurations = setmetatable({}, { __index = function(_, seat)
    return {
        GetHotseatPassword = function() return STUB.passwords[seat] or "" end,
        GetWantsPause = function() return STUB.paused end,
        SetWantsPause = function(_, wants) STUB.paused = wants end,
        GetLeaderTypeName = function() return "LEADER_SEAT" .. seat end,
    }
end })
PlayerManager = { GetAliveMajors = function()
    local out = {}
    for _, id in ipairs(STUB.humans) do
        out[#out + 1] = { IsHuman = function() return true end, GetID = function() return id end }
    end
    out[#out + 1] = { IsHuman = function() return false end, GetID = function() return 9 end }
    return out
end }
-- The hand-off screen (PlayerChange) as seen from another context.
local playerChange = { IsHidden = function() return STUB.screen == "none" end }
local popupBox = {
    IsHidden = function() return STUB.screen ~= "handoff" end,
    SetHide = function(_, hide) STUB.box_hidden = hide end,
    SetToBeginning = function() end,
}
ContextPtr = {
    SetHide = function(self, hidden) STUB.hidden = hidden end,
    SetUpdate = function(self, fn) STUB.update = fn end,
    LookUpControl = function(self, path)
        if STUB.no_controls then return nil end
        if path == "/InGame/PlayerChange" then return playerChange end
        if path == "/InGame/PlayerChange/PopupAlphaIn" then return popupBox end
        return nil
    end,
}
UIManager = { DequeuePopup = function(self, context)
    assert(context == playerChange, "DequeuePopup got the wrong context")
    STUB.screen = "none"
end }
EffectsManager = { ResumeAllEffects = function() STUB.effects_resumed = true end }
Network = { BroadcastPlayerInfo = function() STUB.broadcasts = (STUB.broadcasts or 0) + 1 end }
LuaEvents = { PlayerChange_Close = function(seat) STUB.closed_for = seat end }
Events = { LocalPlayerTurnBegin = { Add = function(fn) STUB.turn_begin = fn end } }

-- A hotseat game's turn order, as far as the bridge can see it. Ending a
-- turn hands the keyboard to the next human seat after STUB.handoff_ticks
-- update ticks; after the last one, the turn is inactive for STUB.ai_ticks
-- ticks ("AI players moving") and then the next game turn begins at the
-- first human seat. STUB.block_end makes the request do nothing (a blocker).
ActionTypes = { ACTION_ENDTURN = 1 }
UI = {
    CanEndTurn = function() return not STUB.block_end end,
    RequestAction = function(action)
        assert(action == ActionTypes.ACTION_ENDTURN)
        STUB.end_requests = (STUB.end_requests or 0) + 1
        if STUB.block_end or STUB.screen ~= "none" or not STUB.active then return end
        STUB.countdown = STUB.handoff_ticks
    end,
}
local function nextSeat()
    for i, id in ipairs(STUB.humans) do
        if id == STUB.seat then return STUB.humans[i + 1] end
    end
end
local function handOff(seat)
    STUB.seat = seat
    STUB.active = true
    STUB.screen = "handoff"
    STUB.paused = true
    if STUB.turn_begin then STUB.turn_begin() end
end
function STUB_Tick()
    if STUB.countdown == nil then return end
    STUB.countdown = STUB.countdown - 1
    if STUB.countdown > 0 then return end
    STUB.countdown = nil
    if STUB.ai_running then
        STUB.ai_running = false
        STUB.turn = STUB.turn + 1
        handOff(STUB.humans[1])
        return
    end
    local seat = nextSeat()
    if seat ~= nil then handOff(seat) return end
    STUB.active = false
    STUB.screen = "wait"
    STUB.ai_running = true
    STUB.countdown = STUB.ai_ticks
end
"""


def install_mod(mods_dir: Path) -> Path:
    """An "installed" copy of the mod's UI folder with an idle command file."""
    ui = mods_dir / MOD_SOURCE.name / "UI"
    ui.mkdir(parents=True)
    (ui / "c6hb_command.lua").write_bytes((MOD_UI / "c6hb_command.lua").read_bytes())
    return ui / "c6hb_command.lua"


class LuaGame:
    """The mod's Lua in a stubbed game. Not thread-safe: use from one thread."""

    def __init__(
        self,
        command_file: Path,
        log_file: Path | None = None,
        *,
        hotseat: object = True,
        network: object = False,
        cloud: object = False,
        seat: int = 3,
        turn: int = 41,
        allow_raw_lua: bool = True,
        humans: tuple[int, ...] = (3, 5),
        screen: str = "none",
        passwords: dict[int, str] | None = None,
        handoff_ticks: int = 2,
        ai_ticks: int = 4,
    ):
        from lupa import lua51

        self.command_file = command_file
        self.log_file = log_file
        self.printed: list[str] = []
        self.lua = lua51.LuaRuntime(unpack_returned_tuples=True)
        g = self.lua.globals()
        g.print = self._print
        g.include = self._include
        self.lua.execute(_STUB_GAME)
        self.stub = g.STUB
        self.stub.hotseat = hotseat
        self.stub.network = network
        self.stub.cloud = cloud
        self.stub.seat = seat
        self.stub.turn = turn
        self.stub.active = True
        self.stub.screen = screen
        self.stub.paused = screen == "handoff"
        self.stub.humans = self.lua.table_from(list(humans))
        self.stub.passwords = self.lua.table_from(passwords or {})
        self.stub.handoff_ticks = handoff_ticks
        self.stub.ai_ticks = ai_ticks
        core = (MOD_UI / "C6HotseatBridgeCore.lua").read_text(encoding="utf-8")
        assert core.count(RAW_LUA_SWITCH) == 1
        if not allow_raw_lua:
            core = core.replace(RAW_LUA_SWITCH, "local ALLOW_RAW_LUA = false")
            core = core.replace(
                "local DATA_PATH = nil",
                f"local DATA_PATH = [[{command_file.with_suffix('.txt').as_posix()}]]",
            )
        self._core = core
        self.game_print = g.print

    # -- what the game would provide ---------------------------------------

    def _print(self, *values: object) -> None:
        text = "\t".join(str(v) for v in values)
        self.printed.append(text)
        if self.log_file is not None:
            with open(self.log_file, "ab") as f:
                f.write(f"{CONTEXT}: {text}\r\n".encode("utf-8"))

    def _include(self, name: str) -> None:
        g = self.lua.globals()
        g.INCLUDES[name] = (g.INCLUDES[name] or 0) + 1
        if name == "C6HotseatBridgeCore":
            self.lua.execute(self._core)
        elif name == "c6hb_command":
            try:
                source = self.command_file.read_bytes()
            except OSError:
                return
            self.lua.execute(source)
        else:
            raise AssertionError(f"unexpected include({name!r})")

    # -- driving it --------------------------------------------------------

    def start(self) -> None:
        """Load the context's Lua file, as the game does when InGame loads."""
        self.lua.execute((MOD_UI / "C6HotseatBridge.lua").read_text(encoding="utf-8"))

    def tick(self, seconds: float = 0.2) -> None:
        """One update tick: the stub game's turn order, then the mod."""
        self.lua.globals().STUB_Tick()
        update = self.stub.update
        if update is not None:
            update(seconds)

    def includes(self, name: str) -> int:
        return self.lua.globals().INCLUDES[name] or 0

    def frames(self, request_id: str | None = None) -> list[str]:
        """Printed bridge lines, optionally only those of one request."""
        out = [p for p in self.printed if p.startswith("C6HB|")]
        if request_id is not None:
            out = [p for p in out if p.split("|")[1] == request_id]
        return out


class GameThread:
    """Runs something tick-shaped in the background while a test awaits."""

    def __init__(
        self, step: Callable[[], None], setup: Callable[[], None] | None = None
    ):
        self._step = step
        self._setup = setup
        self._stop = threading.Event()
        self._ready = threading.Event()
        self.error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        try:
            if self._setup is not None:
                self._setup()
            self._ready.set()
            while not self._stop.is_set():
                self._step()
                time.sleep(0.005)
        except BaseException as e:  # surfaced by __exit__
            self.error = e
            self._ready.set()

    def __enter__(self) -> "GameThread":
        self._thread.start()
        # A loaded game has emitted its startup mode and consumed any stale
        # command before a client connects. Do not race the fixture startup.
        if not self._ready.wait(timeout=5):
            self._stop.set()
            raise TimeoutError("fake hotseat game did not start")
        if self.error:
            raise self.error
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        if self.error is not None and exc[0] is None:
            raise self.error


def lua_game_thread(
    command_file: Path, log_file: Path, **options: object
) -> GameThread:
    """The real mod Lua, ticking in a thread and printing to ``log_file``."""
    box: dict[str, LuaGame] = {}

    def setup() -> None:
        box["game"] = LuaGame(command_file, log_file, **options)
        box["game"].start()

    thread = GameThread(lambda: box["game"].tick(0.2), setup)
    thread.box = box  # the LuaGame, for assertions after the thread has stopped
    return thread


# ---------------------------------------------------------------------------
# Scripted replies
# ---------------------------------------------------------------------------


def reply_frames(
    request_id: str,
    lines: list[str],
    *,
    seat: int = 3,
    turn: int = 41,
    status: str = "ok",
    error: str | None = None,
) -> list[str]:
    """A well-formed reply, the way the mod frames one."""
    out = [f"C6HB|{request_id}|B|1"]
    n = 0
    for line in lines:
        n += 1
        out.append(f"C6HB|{request_id}|O|{n}|{line}")
    if error is not None:
        n += 1
        out.append(f"C6HB|{request_id}|E|{n}|{error}")
        status = "error"
    out.append(f"C6HB|{request_id}|X|{n}|{status}|{seat}|{turn}")
    return out


Responder = Callable[[str, str], list[str] | None]


class ScriptedMod:
    """Answers each new command id with whatever ``responder`` returns.

    ``responder(request_id, command_text)`` returns bare bridge lines (the
    ``Context: `` prefix is added here), or None to stay silent. The
    connection's handshake ping is answered automatically.
    """

    def __init__(self, command_file: Path, log_file: Path, responder: Responder):
        self.command_file = command_file
        self.log_file = log_file
        self.responder = responder
        self.seen: list[str] = []
        self.answer_ping = True

    def append(self, lines: list[str]) -> None:
        with open(self.log_file, "ab") as f:
            for line in lines:
                f.write(f"{CONTEXT}: {line}\r\n".encode("utf-8"))

    def step(self) -> None:
        try:
            text = self.command_file.read_text(encoding="utf-8")
        except OSError:
            return
        m = re.search(r'C6HB_COMMAND = \{ id = "([^"]+)"', text)
        if not m or m.group(1) in self.seen:
            return
        request_id = m.group(1)
        self.seen.append(request_id)
        if 'name = "ping"' in text:
            if self.answer_ping:
                self.append(reply_frames(request_id, ["pong"]))
            return
        lines = self.responder(request_id, text)
        if lines:
            self.append(lines)

    def thread(self) -> GameThread:
        return GameThread(self.step)
