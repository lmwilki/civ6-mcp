"""Diplomacy watcher: in-game event handlers that flag a waiting leader screen.

``end_turn`` must not query the InGame (UI) Lua state while the AI players
take their turns, so it could only guess when an AI leader had opened a
diplomacy screen. This module removes the guess:

* ``build_diplomacy_watch_install`` (InGame, once before the end-turn request)
  registers small handlers on the events the game's own diplomacy UI uses.
  Each handler only writes scalars to one table on the global
  ``ExposedMembers``, which every Lua state can see.
* ``build_diplomacy_watch_read`` (GameCore) prints that table as one line. It
  is as cheap as the turn-number read and is safe on every poll tick.

Which events the game's UI uses (Base/Assets/UI, Gathering Storm includes the
same file):

* ``Events.DiplomacyStatement(fromPlayer, toPlayer, kVariants)`` opens the
  leader screen: DiplomacyActionView.lua:2745 takes ``kVariants.SessionID``,
  calls ``InitializeView`` (2102), which takes the engine lock
  ``UI.ReferenceCurrentEvent()`` (2116) and raises
  ``LuaEvents.DiplomacyActionView_HideIngameUI`` (2122). First meetings, war
  declarations, denouncements and deal proposals all arrive this way; the
  statement type name tells them apart (``FIRST_MEET_*``, ``DECLARE_*_WAR``,
  ``MAKE_DEAL`` / ``MAKE_DEMAND``, anything else).
* ``Events.DiplomacySessionClosed(sessionID)`` ends it:
  DiplomacyActionView.lua:2479 calls ``Close()`` when the other player started
  the session, which raises ``Events.HideLeaderScreen`` (2140), releases the
  engine lock (2175) and raises ``LuaEvents.DiplomacyActionView_ShowIngameUI``
  (2874).
* ``Events.ShowLeaderScreen`` / ``Events.HideLeaderScreen`` are raised by the
  UI itself (2085, 2140) around the 3D leader.

The table (``ExposedMembers.CivMcpDiplo``), all scalars:

    ver, epoch       version of this script, and a token naming this install
    seed             game seed, to reject a table left by another game
    seq              event counter, only ever increases
    answered, answeredTurn    last opening and turn sent to RequestAction
    kind, other,     the last event: its kind, the other player (-1 if none)
    turn             and the game turn it happened in
    waiting          true while a session another player opened with the local
                     player is open (set by its first statement, cleared when
                     the session closes)
    wkind, wother,   the waiting screen: kind (statement / deal / first-meet /
    wsid, wseq,      war), other player, session id, ``seq`` and game turn at
    wturn, stype     which it opened, and the latest statement type name
    lead             true between ShowLeaderScreen and HideLeaderScreen
    scene            true while the diplomacy view has the in-game UI hidden
    oseq, oturn,     the last time the local player's turn opened: ``seq``,
    opid             game turn, player id
    cseq, cturn,     the same for the last time it closed
    cpid
    fix              times an install found ``waiting`` wrong and corrected it

Kinds: statement, deal, first-meet, war, session-closed, leader-screen-shown,
leader-screen-hidden, ui-hidden, ui-shown, deal-incoming, war-declared, met,
turn-begin, turn-end, reconciled.

The second half of the module is a verbose recorder for
``scripts/diplomacy_event_probe.py``. ``end_turn`` does not use it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from civ_mcp.lua._helpers import SENTINEL, lua_int, lua_str

# Bump when the handlers or the table layout change; an install then replaces
# an older one, and a read of an older table reports "not installed".
WATCH_VERSION = 3

# The kinds a waiting screen can have (``wkind``).
SCREEN_KINDS = ("statement", "deal", "first-meet", "war")

_WATCH_INSTALL_LUA = """
local VER = {VER}
if type(ExposedMembers) ~= "table" and type(ExposedMembers) ~= "userdata" then
    print("DWHOOK|0|no ExposedMembers")
    print("{SENTINEL}")
    return
end
local W = __civmcp_dw
local S = ExposedMembers.CivMcpDiplo
local seed = GameConfiguration and GameConfiguration.GetValue("GAME_SYNC_RANDOM_SEED")
local fresh = not (W and W.ver == VER and type(S) == "table" and S.ver == VER
    and S.epoch == W.epoch and S.seed == seed and S.turn <= Game.GetCurrentGameTurn())
if fresh then
    -- A different version, or a table without handlers behind it (the game
    -- was reloaded): remove what can be removed and start again.
    if W and W.handlers then
        for name, fn in pairs(W.handlers) do
            pcall(function() Events[name].Remove(fn) end)
        end
        for name, fn in pairs(W.lhandlers or {}) do
            pcall(function() LuaEvents[name].Remove(fn) end)
        end
    end
    S = { ver = VER, seed = seed, epoch = "{EPOCH}", seq = 0, kind = "", other = -1, turn = -1,
        waiting = false, wkind = "", wother = -1, wsid = -1, wseq = 0, wturn = -1, stype = "",
        lead = false, scene = false,
        oseq = 0, oturn = -1, opid = -1, cseq = 0, cturn = -1, cpid = -1, fix = 0 }
    ExposedMembers.CivMcpDiplo = S
    W = { ver = VER, epoch = S.epoch, handlers = {}, lhandlers = {}, hooked = {}, open = {} }
    __civmcp_dw = W

    local function bump(kind, other)
        S.seq = S.seq + 1
        S.kind = kind
        S.other = other or -1
        S.turn = Game.GetCurrentGameTurn()
    end
    local function classify(st)
        if st:find("^FIRST_MEET") then return "first-meet" end
        if st:find("^DECLARE_") and st:find("WAR") then return "war" end
        if st == "MAKE_DEAL" or st == "MAKE_DEMAND" then return "deal" end
        return "statement"
    end
    function W.select_session(entry)
        S.waiting = entry ~= nil
        S.wkind = entry and entry.kind or ""
        S.wother = entry and entry.other or -1
        S.wsid = entry and entry.sid or -1
        S.stype = entry and entry.stype or ""
        if entry then S.wseq, S.wturn = entry.seq, entry.turn end
    end
    -- Every handler body runs inside pcall and only writes to S and W.
    local function hook(tbl, list, name, fn)
        local h = function(...) pcall(fn, ...) end
        local ok = pcall(function() tbl[name].Add(h) end)
        if ok then
            list[name] = h
            W.hooked[#W.hooked + 1] = name
        end
    end
    local function ev(name, fn) hook(Events, W.handlers, name, fn) end
    local function lev(name, fn) hook(LuaEvents, W.lhandlers, name, fn) end

    ev("DiplomacyStatement", function(fromPlayer, toPlayer, kv)
        local me = Game.GetLocalPlayer()
        if fromPlayer ~= me and toPlayer ~= me then return end
        local other = (toPlayer == me) and fromPlayer or toPlayer
        local sid, stype, init = nil, "", fromPlayer
        if type(kv) == "table" then
            sid = kv.SessionID
            pcall(function() stype = DiplomacyManager.GetKeyName(kv.StatementType) or "" end)
        end
        pcall(function()
            local info = DiplomacyManager.GetSessionInfo(sid)
            if info and info.FromPlayer ~= nil then init = info.FromPlayer end
        end)
        local kind = classify(stype)
        bump(kind, other)
        if init == me then return end  -- the local player opened this one
        local key = sid or ("p" .. other)
        local entry = W.open[key] or { other=other, sid=sid, kind=kind, seq=S.seq, turn=S.turn }
        entry.stype = stype
        W.open[key] = entry
        W.select_session(entry)
    end)
    ev("DiplomacySessionClosed", function(sid)
        local me = Game.GetLocalPlayer()
        local key, other = sid, W.open[sid] and W.open[sid].other
        if other == nil then
            -- Not tracked by id: find the other player from the session.
            local from, to
            pcall(function()
                local info = DiplomacyManager.GetSessionInfo(sid)
                from, to = info.FromPlayer, info.ToPlayer
            end)
            if from ~= me and to ~= me then return end
            other = (from == me) and to or from
            key = "p" .. other
        end
        local closing = W.open[key]
        if closing then
            W.open[key] = nil
            if closing.seq == S.wseq then
                local _, remaining = next(W.open)
                W.select_session(remaining)
            end
        end
        bump("session-closed", other)
    end)
    ev("ShowLeaderScreen", function()
        S.lead = true
        bump("leader-screen-shown", S.wother)
    end)
    ev("HideLeaderScreen", function()
        S.lead = false
        bump("leader-screen-hidden", S.wother)
    end)
    lev("DiplomacyActionView_HideIngameUI", function()
        S.scene = true
        bump("ui-hidden", S.wother)
    end)
    lev("DiplomacyActionView_ShowIngameUI", function()
        S.scene = false
        bump("ui-shown", S.wother)
    end)
    ev("DiplomacyIncomingDeal", function(fromPlayer, toPlayer)
        local me = Game.GetLocalPlayer()
        if toPlayer == me and fromPlayer ~= me then bump("deal-incoming", fromPlayer) end
    end)
    ev("DiplomacyDeclareWar", function(acting, reacting)
        local me = Game.GetLocalPlayer()
        if reacting == me then bump("war-declared", acting)
        elseif acting == me then bump("war-declared", reacting) end
    end)
    ev("DiplomacyMeet", function(p1, p2)
        local me = Game.GetLocalPlayer()
        if p1 == me then bump("met", p2) elseif p2 == me then bump("met", p1) end
    end)

    local function turn_open(pid)
        bump("turn-begin", -1)
        S.oseq, S.oturn, S.opid = S.seq, S.turn, pid
    end
    local function turn_close(pid)
        bump("turn-end", -1)
        S.cseq, S.cturn, S.cpid = S.seq, S.turn, pid
    end
    ev("LocalPlayerTurnBegin", function() turn_open(Game.GetLocalPlayer()) end)
    ev("LocalPlayerTurnEnd", function() turn_close(Game.GetLocalPlayer()) end)
    ev("PlayerTurnActivated", function(pid)
        if pid == Game.GetLocalPlayer() then turn_open(pid) end
    end)
    ev("PlayerTurnDeactivated", function(pid)
        if pid == Game.GetLocalPlayer() then turn_close(pid) end
    end)
end

-- Reconcile with the sessions the game holds now. This runs in the UI state
-- before the end-turn request, where DiplomacyManager can be asked directly;
-- it corrects a flag left over from a missed event, and picks up a screen
-- that was already open when the handlers were installed.
if DiplomacyManager and DiplomacyManager.FindOpenSessionID then
    local me = Game.GetLocalPlayer()
    local found = {}
    for i = 0, 62 do
        if i ~= me and Players[i] and Players[i]:IsAlive() then
            local ok, sid = pcall(function() return DiplomacyManager.FindOpenSessionID(me, i) end)
            if ok and sid and sid >= 0 then
                local from = i
                pcall(function()
                    local info = DiplomacyManager.GetSessionInfo(sid)
                    if info and info.FromPlayer ~= nil then from = info.FromPlayer end
                end)
                if from ~= me then
                    found[sid] = W.open[sid] or {other=i, sid=sid, kind="statement",
                        stype="", seq=S.seq+1, turn=Game.GetCurrentGameTurn()}
                end
            end
        end
    end
    W.open = found
    local _, remaining = next(found)
    if (S.waiting and not found[S.wsid]) or (not S.waiting and remaining) then
        W.select_session(remaining)
        S.fix = S.fix + 1
        S.seq = S.seq + 1
        S.kind, S.other, S.turn = "reconciled", S.wother, Game.GetCurrentGameTurn()
    end
end
print("DWHOOK|1|" .. S.epoch .. "|" .. (fresh and "new" or "kept") .. "|" .. (S.waiting and "1" or "0")
    .. "|" .. table.concat(W.hooked, ","))
print("{SENTINEL}")
"""

_WATCH_READ_LUA = """
local turn, me, act = -1, -1, "?"
pcall(function() turn = Game.GetCurrentGameTurn() end)
pcall(function() me = Game.GetLocalPlayer() end)
pcall(function() act = Players[me]:IsTurnActive() and "1" or "0" end)
local line = nil
pcall(function()
    local S = ExposedMembers.CivMcpDiplo
    -- ExposedMembers can survive a save load after the UI handlers are gone.
    if type(S) ~= "table" or S.ver ~= {VER} or S.turn > turn then return end
    local seed = GameConfiguration and GameConfiguration.GetValue("GAME_SYNC_RANDOM_SEED")
    if S.seed ~= seed then return end
    local function b(v) return v and "1" or "0" end
    local function s(v) return (tostring(v):gsub("[|%c]", "_")) end
    line = table.concat({ "DW", "1", turn, me, act, s(S.epoch), S.seq, s(S.kind), S.other, S.turn,
        b(S.waiting), s(S.wkind), S.wother, S.wsid, S.wseq, S.wturn, s(S.stype), b(S.lead), b(S.scene),
        S.oseq, S.oturn, S.opid, S.cseq, S.cturn, S.cpid, S.fix }, "|")
end)
print(line or ("DW|0|" .. turn .. "|" .. me .. "|" .. act))
print("{SENTINEL}")
"""


def _token(text: str) -> str:
    """Keep only characters that are safe inside a Lua string and a | line."""
    return "".join(c for c in text if c.isalnum() or c in "-_")


def build_diplomacy_watch_install(epoch: str | None = None) -> str:
    """Register the watcher's handlers (idempotent). InGame context.

    A current install is kept, with its epoch; anything else is replaced.
    Either way the ``waiting`` flag is then checked against the sessions the
    game holds. Output: ``DWHOOK|1|<epoch>|new|kept|<waiting>|<hooked,...>``,
    or ``DWHOOK|0|<reason>`` when the shared table cannot exist.
    """
    return (
        _WATCH_INSTALL_LUA.replace("{VER}", str(WATCH_VERSION))
        .replace("{EPOCH}", _token(epoch or uuid.uuid4().hex[:12]))
        .replace("{SENTINEL}", SENTINEL)
    )


def parse_diplomacy_watch_install(lines: list[str]) -> list[str] | None:
    """Names of the events hooked, or None when the watcher is unavailable."""
    for line in lines:
        if line.startswith("DWHOOK|"):
            p = line.split("|")
            if len(p) < 6 or p[1] != "1":
                return None
            return [n for n in p[5].split(",") if n]
    return None


def build_diplomacy_handlers_check(epoch: str, probe_epoch: str | None = None) -> str:
    """Check the UI globals themselves, only while the local turn is active."""
    check = f"__civmcp_dw and __civmcp_dw.epoch == {lua_str(epoch)}"
    if probe_epoch is not None:
        check += f" and __civmcp_dp and __civmcp_dp.epoch == {lua_str(probe_epoch)}"
    return f'print(({check}) and "LIVE" or "ABSENT"); print("{SENTINEL}")'


def build_diplomacy_watch_read() -> str:
    """Print the watcher's table as one line. GameCore context.

    Safe to run on every poll tick while the AI players move. The line also
    carries the game turn, the local player and whether that player's turn is
    active, so one read serves a whole tick. Without a current watcher table
    (never installed, another version, or the game restarted) the line is
    ``DW|0|<turn>|<local player>|<turn active>``.
    """
    return _WATCH_READ_LUA.replace("{VER}", str(WATCH_VERSION)).replace(
        "{SENTINEL}", SENTINEL
    )


@dataclass
class DiplomacyWatchState:
    """One read of the watcher's table."""

    installed: bool
    game_turn: int = -1
    local_player: int = -1
    # None when the game did not answer IsTurnActive
    turn_active: bool | None = None
    epoch: str = ""
    seq: int = 0
    kind: str = ""
    other: int = -1
    turn: int = -1
    waiting: bool = False
    wkind: str = ""
    wother: int = -1
    wsid: int = -1
    wseq: int = 0
    wturn: int = -1
    stype: str = ""
    leader_shown: bool = False
    scene_open: bool = False
    open_seq: int = 0
    open_turn: int = -1
    open_player: int = -1
    close_seq: int = 0
    close_turn: int = -1
    close_player: int = -1
    fixes: int = 0

    def reopened_in(self, turn: int | None) -> bool:
        """True when the local turn closed and then opened again in ``turn``.

        That is the engine finishing the AI turns and handing the turn back
        without advancing: the end-turn request that closed it is used up.
        A normal advance opens the turn in the next game turn, and a second
        human player (hotseat) opens it under another player id; neither
        counts. Stays false while a screen is waiting or when the game says
        the local turn is not active.
        """
        return (
            self.installed
            and turn is not None
            and not self.waiting
            and self.turn_active is not False
            and self.game_turn == turn
            and self.close_turn == turn
            and self.open_turn == turn
            and self.open_seq > self.close_seq > 0
            and self.open_player == self.close_player == self.local_player
        )


def build_reopened_end_turn(
    state: DiplomacyWatchState, *, uncertain: bool = False
) -> str:
    """Check the same opening in the UI immediately before requesting an action.

    A disconnect can lose the reply after RequestAction ran. Remember the
    opening in the game too, so stale reads cannot repeat an accepted action.
    """
    return f"""
local me = Game.GetLocalPlayer()
local turn = Game.GetCurrentGameTurn()
local S = ExposedMembers and ExposedMembers.CivMcpDiplo
local epoch = {lua_str(state.epoch)}
local seq = {lua_int(state.open_seq)}
local function recover()
    if turn ~= {lua_int(state.game_turn)} or me ~= {lua_int(state.local_player)} then return end
    if not Players[me] or not Players[me]:IsTurnActive() then return end
    if epoch ~= "" then
        if not __civmcp_dw or __civmcp_dw.epoch ~= epoch then return end
        if not S or S.epoch ~= epoch or S.oseq ~= seq or S.waiting then return end
        if S.cseq ~= {lua_int(state.close_seq)} then return end
        if S.cseq > seq or (S.cseq == seq and not {"true" if uncertain else "false"}) then return end
        if seq > 0 and (S.opid ~= me or S.oturn ~= turn) then return end
        if S.answered == seq and S.answeredTurn == turn then return "ALREADY_SENT" end
        UI.RequestAction(ActionTypes.ACTION_ENDTURN)
        S.answered, S.answeredTurn = seq, turn
    else
        -- No watcher. Permit one recovery per turn in this InGame state.
        if S then return end
        if CivMcpRecoveredTurn == turn or ({"true" if uncertain else "false"} and CivMcpSentTurn == turn) then
            return "ALREADY_SENT"
        end
        UI.RequestAction(ActionTypes.ACTION_ENDTURN)
        CivMcpRecoveredTurn = turn
    end
    return "OK:TURN_ENDED"
end
print(recover() or "STALE")
print("{SENTINEL}")
"""


def parse_diplomacy_watch(lines: list[str]) -> DiplomacyWatchState | None:
    """Parse ``build_diplomacy_watch_read`` output; None when it is unusable."""
    for line in lines:
        if not line.startswith("DW|"):
            continue
        p = line.split("|")
        try:
            base = DiplomacyWatchState(
                installed=False,
                game_turn=int(p[2]),
                local_player=int(p[3]),
                turn_active={"1": True, "0": False}.get(p[4]),
            )
            if p[1] == "0":
                return base if len(p) == 5 else None
            if p[1] != "1":
                return None
            return DiplomacyWatchState(
                installed=True,
                game_turn=base.game_turn,
                local_player=base.local_player,
                turn_active=base.turn_active,
                epoch=p[5],
                seq=int(p[6]),
                kind=p[7],
                other=int(p[8]),
                turn=int(p[9]),
                waiting=p[10] == "1",
                wkind=p[11],
                wother=int(p[12]),
                wsid=int(p[13]),
                wseq=int(p[14]),
                wturn=int(p[15]),
                stype=p[16],
                leader_shown=p[17] == "1",
                scene_open=p[18] == "1",
                open_seq=int(p[19]),
                open_turn=int(p[20]),
                open_player=int(p[21]),
                close_seq=int(p[22]),
                close_turn=int(p[23]),
                close_player=int(p[24]),
                fixes=int(p[25]),
            )
        except (IndexError, ValueError):
            return None
    return None


_PLAYER_NAME_LUA = """
local civ, leader = "", ""
pcall(function()
    local cfg = PlayerConfigurations[{PID}]
    civ, leader = cfg:GetCivilizationTypeName() or "", cfg:GetLeaderTypeName() or ""
    pcall(function()
        civ = Locale.Lookup(cfg:GetCivilizationShortDescription())
        leader = Locale.Lookup(cfg:GetLeaderName())
    end)
end)
print("PNAME|" .. (civ:gsub("[|%c]", " ")) .. "|" .. (leader:gsub("[|%c]", " ")))
print("{SENTINEL}")
"""


def build_player_name_query(player_id: int) -> str:
    """Civilization and leader name of one player. GameCore context."""
    return _PLAYER_NAME_LUA.replace("{PID}", str(int(player_id))).replace(
        "{SENTINEL}", SENTINEL
    )


def _pretty(name: str) -> str:
    """LEADER_TRAJAN -> Trajan, for when the game gave a type name only."""
    for prefix in ("CIVILIZATION_", "LEADER_"):
        if name.startswith(prefix):
            return name[len(prefix) :].replace("_", " ").title()
    return name


def parse_player_name(lines: list[str]) -> str:
    """ "Rome (Trajan)", or "" when the game gave no name."""
    for line in lines:
        if line.startswith("PNAME|"):
            p = line.split("|")
            civ = _pretty(p[1].strip()) if len(p) > 1 else ""
            leader = _pretty(p[2].strip()) if len(p) > 2 else ""
            if civ and leader:
                return f"{civ} ({leader})"
            return civ or leader
    return ""


# ---------------------------------------------------------------------------
# Probe recorder (scripts/diplomacy_event_probe.py only)
# ---------------------------------------------------------------------------

PROBE_VERSION = 1
PROBE_BUFFER_CAP = 600
PROBE_ENTRY_MAX = 300

# Every event that might mark a diplomacy screen opening or closing, or the
# local turn changing hands. Names the game does not have are skipped.
PROBE_EVENTS = (
    "DiplomacyStatement",
    "DiplomacySessionClosed",
    "DiplomacyMeet",
    "DiplomacyMeetMajors",
    "DiplomacyRelationshipChanged",
    "DiplomacyIncomingDeal",
    "DiplomacyDealEnacted",
    "DiplomacyDeclareWar",
    "DiplomacyMakePeace",
    "DiplomacyRefusePeace",
    "LeaderScreenFinishedLoading",
    "LeaderAnimationComplete",
    "ShowLeaderScreen",
    "HideLeaderScreen",
    "LeaderPopup",
    "LocalPlayerTurnBegin",
    "LocalPlayerTurnEnd",
    "RemotePlayerTurnBegin",
    "RemotePlayerTurnEnd",
    "PlayerTurnActivated",
    "PlayerTurnDeactivated",
    "EndTurnBlockingChanged",
    "NotificationAdded",
)
PROBE_LUA_EVENTS = (
    "DiplomacyActionView_ShowIngameUI",
    "DiplomacyActionView_HideIngameUI",
    "DiploScene_SceneOpened",
    "DiploScene_SceneClosed",
    "DiploScene_LeaderSelect",
    "DiploScene_CinemaSequence",
    "DiploPopup_ShowMakeDeal",
    "DiploPopup_ShowMakeDemand",
    "DiploPopup_HideDeal",
    "DiploPopup_DealUpdated",
    "DiploBasePopup_HideUI",
)

_PROBE_INSTALL_LUA = """
local VER = {VER}
local CAP = {CAP}
if type(ExposedMembers) ~= "table" and type(ExposedMembers) ~= "userdata" then
    print("DPHOOK|0|no ExposedMembers")
    print("{SENTINEL}")
    return
end
local R = __civmcp_dp
local P = ExposedMembers.CivMcpDiploProbe
if not (R and R.ver == VER and type(P) == "table" and P.ver == VER and P.epoch == R.epoch) then
    if R and R.handlers then
        for name, fn in pairs(R.handlers) do
            pcall(function() Events[name].Remove(fn) end)
        end
        for name, fn in pairs(R.lhandlers or {}) do
            pcall(function() LuaEvents[name].Remove(fn) end)
        end
    end
    -- Entries are P[1..CAP], a ring indexed by sequence number: the table
    -- stays flat, with nothing nested for another Lua state to follow.
    P = { ver = VER, epoch = "{EPOCH}", seq = 0, cap = CAP, clk = "none" }
    ExposedMembers.CivMcpDiploProbe = P
    R = { ver = VER, epoch = P.epoch, handlers = {}, lhandlers = {}, hooked = {}, missing = {} }
    __civmcp_dp = R

    -- The game's clock: the first of these that answers with a number.
    local clock = nil
    for _, c in ipairs({
        { "Automation.GetTime", function() return Automation.GetTime() end },
        { "os.clock", function() return os.clock() end },
        { "os.time", function() return os.time() end },
    }) do
        local ok, t = pcall(c[2])
        if ok and type(t) == "number" then
            clock = c[2]
            P.clk = c[1]
            break
        end
    end

    local function ser(v)
        local t = type(v)
        if t == "number" then
            if v == math.floor(v) then return string.format("%d", v) end
            return string.format("%.2f", v)
        elseif t == "boolean" then return v and "T" or "F"
        elseif t == "string" then return (v:sub(1, 48):gsub("[|;,%c ]", "_"))
        elseif t == "nil" then return "nil"
        elseif t == "table" then
            -- Scalar fields only, in key order, a few of them.
            local keys = {}
            for k, x in pairs(v) do
                local tx = type(x)
                if tx == "number" or tx == "boolean" or tx == "string" then keys[#keys + 1] = tostring(k) end
            end
            table.sort(keys)
            local parts = {}
            for i = 1, math.min(#keys, 12) do
                local x = v[keys[i]]
                if x == nil then x = v[tonumber(keys[i])] end
                parts[#parts + 1] = keys[i] .. ":" .. ser(x)
            end
            return "{" .. table.concat(parts, "/") .. "}"
        end
        return "<" .. t .. ">"
    end
    local function shown(path)
        local r = "?"
        pcall(function()
            local c = ContextPtr:LookUpControl(path)
            if c then r = c:IsHidden() and "0" or "1" end
        end)
        return r
    end
    local function push(name, ...)
        local args = { ... }
        local nargs = select("#", ...)
        pcall(function()
            local me = Game.GetLocalPlayer()
            local t = -1
            if clock then pcall(function() t = clock() end) end
            local S = ExposedMembers.CivMcpDiplo
            -- w: the watcher's waiting flag; a, d: is the leader screen / the
            -- deal screen visible right now (read only).
            local flags = "w" .. ((type(S) == "table" and S.waiting) and "1" or "0")
                .. "a" .. shown("/InGame/DiplomacyActionView")
                .. "d" .. shown("/InGame/DiplomacyDealView")
            local parts = { P.seq + 1, Game.GetCurrentGameTurn(), string.format("%.2f", t), name, flags }
            if name == "DiplomacyStatement" then
                local kv = type(args[3]) == "table" and args[3] or {}
                local function key(v)
                    local r = ser(v)
                    pcall(function() r = DiplomacyManager.GetKeyName(v) or r end)
                    return ser(r)
                end
                local init = "?"
                pcall(function() init = ser(DiplomacyManager.GetSessionInfo(kv.SessionID).FromPlayer) end)
                parts[#parts + 1] = "from=" .. ser(args[1])
                parts[#parts + 1] = "to=" .. ser(args[2])
                parts[#parts + 1] = "local=" .. ((args[1] == me or args[2] == me) and "1" or "0")
                parts[#parts + 1] = "sid=" .. ser(kv.SessionID)
                parts[#parts + 1] = "type=" .. key(kv.StatementType)
                parts[#parts + 1] = "sub=" .. key(kv.StatementSubType)
                parts[#parts + 1] = "init=" .. init
                parts[#parts + 1] = "resp=" .. ser(kv.ResponseType)
                parts[#parts + 1] = "deal=" .. ser(kv.DealAction)
            elseif name == "DiplomacySessionClosed" then
                local from, to = "?", "?"
                pcall(function()
                    local info = DiplomacyManager.GetSessionInfo(args[1])
                    from, to = ser(info.FromPlayer), ser(info.ToPlayer)
                end)
                parts[#parts + 1] = "sid=" .. ser(args[1])
                parts[#parts + 1] = "from=" .. from
                parts[#parts + 1] = "to=" .. to
                parts[#parts + 1] = "local=" .. ((from == ser(me) or to == ser(me)) and "1" or "0")
            else
                for i = 1, math.min(nargs, 8) do parts[#parts + 1] = ser(args[i]) end
                if name == "LocalPlayerTurnBegin" or name == "LocalPlayerTurnEnd" then
                    parts[#parts + 1] = "me=" .. ser(me)
                end
            end
            local s = table.concat(parts, ",")
            if #s > {ENTRY_MAX} then s = s:sub(1, {ENTRY_MAX}) end
            P.seq = P.seq + 1
            P[(P.seq - 1) % P.cap + 1] = s
        end)
    end
    local function hook(tbl, list, label, name)
        local h = function(...) push(label, ...) end
        local ok = pcall(function() tbl[name].Add(h) end)
        if ok then
            list[name] = h
            R.hooked[#R.hooked + 1] = label
        else
            R.missing[#R.missing + 1] = label
        end
    end
    for _, name in ipairs({ {NAMES} }) do hook(Events, R.handlers, name, name) end
    for _, name in ipairs({ {LNAMES} }) do hook(LuaEvents, R.lhandlers, "L." .. name, name) end
end
print("DPHOOK|1|" .. P.epoch .. "|" .. P.clk .. "|" .. table.concat(R.hooked, ",") .. "|"
    .. table.concat(R.missing, ","))
print("{SENTINEL}")
"""

_PROBE_TAIL_LUA = """
local ok = pcall(function()
    local P = ExposedMembers.CivMcpDiploProbe
    if type(P) ~= "table" or P.ver ~= {VER} then error("absent") end
    local first = math.max({SINCE} + 1, P.seq - P.cap + 1, 1)
    local last = math.min(P.seq, first + {MAXN} - 1)
    print("DP|1|" .. P.epoch .. "|" .. P.seq .. "|" .. first .. "|" .. last)
    local i = first
    while i <= last do
        local parts, len = {}, 0
        while i <= last do
            local e = P[(i - 1) % P.cap + 1] or ""
            if #parts > 0 and len + 1 + #e > 1200 then break end
            parts[#parts + 1] = e
            len = len + 1 + #e
            i = i + 1
        end
        print("DE|" .. table.concat(parts, ";"))
    end
end)
if not ok then print("DP|0") end
print("DONE")
print("{SENTINEL}")
"""


def build_diplomacy_probe_install(epoch: str | None = None) -> str:
    """Hook every candidate event with a verbose recorder. InGame context.

    Output: ``DPHOOK|1|<epoch>|<clock>|<hooked,...>|<missing,...>``.
    """
    return (
        _PROBE_INSTALL_LUA.replace("{VER}", str(PROBE_VERSION))
        .replace("{CAP}", str(PROBE_BUFFER_CAP))
        .replace("{ENTRY_MAX}", str(PROBE_ENTRY_MAX))
        .replace("{EPOCH}", _token(epoch or uuid.uuid4().hex[:12]))
        .replace("{NAMES}", ", ".join(f'"{n}"' for n in PROBE_EVENTS))
        .replace("{LNAMES}", ", ".join(f'"{n}"' for n in PROBE_LUA_EVENTS))
        .replace("{SENTINEL}", SENTINEL)
    )


def parse_diplomacy_probe_install(
    lines: list[str],
) -> tuple[str, str, list[str], list[str]] | None:
    """(epoch, clock, hooked, missing), or None when the install failed."""
    for line in lines:
        if line.startswith("DPHOOK|"):
            p = line.split("|")
            if len(p) < 6 or p[1] != "1":
                return None
            names = lambda s: [n for n in s.split(",") if n]  # noqa: E731
            return p[2], p[3], names(p[4]), names(p[5])
    return None


def build_diplomacy_probe_tail(since: int = 0, max_entries: int = 120) -> str:
    """Print recorded entries after sequence number ``since``. GameCore context."""
    return (
        _PROBE_TAIL_LUA.replace("{VER}", str(PROBE_VERSION))
        .replace("{SINCE}", str(int(since)))
        .replace("{MAXN}", str(int(max_entries)))
        .replace("{SENTINEL}", SENTINEL)
    )


@dataclass
class ProbeEntry:
    seq: int
    turn: int
    clock: float
    name: str
    flags: str
    args: list[str]


@dataclass
class ProbeTail:
    """One tail of the recorder."""

    installed: bool
    epoch: str = ""
    seq: int = 0  # the recorder's latest sequence number
    first: int = 0  # the first sequence number this tail could still send
    last: int = 0  # the last one it sent
    entries: list[ProbeEntry] | None = None
    # False when a line was cut short or an entry is missing
    complete: bool = True


def parse_diplomacy_probe_tail(lines: list[str]) -> ProbeTail:
    out = ProbeTail(installed=False, entries=[], complete=False)
    done = False
    damaged = False
    for line in lines:
        tag, _, rest = line.partition("|")
        if tag == "DP":
            p = rest.split("|")
            out.installed = p[0] == "1"
            if out.installed:
                try:
                    out.epoch = p[1]
                    out.seq, out.first, out.last = int(p[2]), int(p[3]), int(p[4])
                except (IndexError, ValueError):
                    damaged = True
        elif tag == "DE" and rest:
            for entry in rest.split(";"):
                p = entry.split(",")
                try:
                    out.entries.append(
                        ProbeEntry(int(p[0]), int(p[1]), float(p[2]), p[3], p[4], p[5:])
                    )
                except (IndexError, ValueError):
                    damaged = True
        elif tag == "DONE":
            done = True
    if out.installed:
        expected = max(0, out.last - out.first + 1)
        out.complete = done and not damaged and len(out.entries) == expected
    else:
        out.complete = done
    return out
