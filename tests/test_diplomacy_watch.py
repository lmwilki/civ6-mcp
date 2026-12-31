"""Diplomacy watcher: the in-game handlers, the GameCore read, and end_turn.

The Lua runs under ``lupa`` (Lua 5.1) against a stub of the game's event
tables. Both Lua states of the real game are one runtime here, which models
the one thing the design depends on: a table on ``ExposedMembers`` written in
the UI state is read from GameCore. The event sequences fired below are the
ones the game's own UI scripts follow (see the module docstring); whether the
live game raises them in that order is what
``scripts/diplomacy_event_probe.py`` is for.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from civ_mcp import end_turn as et
from civ_mcp.connection import GameConnection
from civ_mcp.game_state import GameState
from civ_mcp import lua as lq
from civ_mcp import narrate as nr
from civ_mcp.lua import diplomacy_watch as dw
from civ_mcp.lua.models import DiplomacySession

lua51 = pytest.importorskip("lupa.lua51")

_WORLD = r"""
OUT = {}
function print(s) OUT[#OUT + 1] = tostring(s) end

TURN, ME = 10, 0
Game = {
    GetLocalPlayer = function() return ME end,
    GetCurrentGameTurn = function() return TURN end,
}
ACTIVE = true
Players = {}
PlayerConfigurations = {}
for i = 0, 3 do
    Players[i] = {
        IsAlive = function() return true end,
        IsTurnActive = function() return i == ME and ACTIVE end,
    }
    PlayerConfigurations[i] = {
        GetCivilizationTypeName = function() return "CIVILIZATION_" .. i end,
        GetLeaderTypeName = function() return "LEADER_" .. i end,
        GetCivilizationShortDescription = function() return "Civ" .. i end,
        GetLeaderName = function() return "Leader" .. i end,
    }
end
Locale = { Lookup = function(s) return s end }

-- Event tables: record handlers so tests can fire them. MISSING names are
-- events this game does not have.
HANDLERS, LHANDLERS, MISSING = {}, {}, {}
local function evtable(storeName)
    return setmetatable({}, { __index = function(_, name)
        if MISSING[name] then return nil end
        return {
            Add = function(fn)
                local store = _G[storeName]
                store[name] = store[name] or {}
                table.insert(store[name], fn)
            end,
            Remove = function(fn)
                local store = _G[storeName]
                for i, h in ipairs(store[name] or {}) do
                    if h == fn then table.remove(store[name], i) break end
                end
            end,
        }
    end })
end
Events = evtable("HANDLERS")
LuaEvents = evtable("LHANDLERS")
function fire(name, ...)
    for _, fn in ipairs(HANDLERS[name] or {}) do fn(...) end
end
function lfire(name, ...)
    for _, fn in ipairs(LHANDLERS[name] or {}) do fn(...) end
end
function count(store, name) return #(store[name] or {}) end

ExposedMembers = {}

-- Sessions the game holds: sid -> { FromPlayer, ToPlayer }
SESSIONS = {}
DiplomacyManager = {
    GetKeyName = function(v) return v end,
    GetSessionInfo = function(sid) return SESSIONS[sid] end,
    FindOpenSessionID = function(a, b)
        for sid, s in pairs(SESSIONS) do
            if (s.FromPlayer == a and s.ToPlayer == b) or (s.FromPlayer == b and s.ToPlayer == a) then
                return sid
            end
        end
        return -1
    end,
}

-- What the game does, in the order its UI scripts do it.
function ai_opens(sid, from, stype)
    SESSIONS[sid] = { FromPlayer = from, ToPlayer = ME }
    fire("DiplomacyStatement", from, ME, { SessionID = sid, StatementType = stype, StatementSubType = "NONE" })
    lfire("DiplomacyActionView_HideIngameUI")
    fire("ShowLeaderScreen", "LEADER_" .. from, false)
end
function closes(sid)
    fire("DiplomacySessionClosed", sid)  -- session info is still readable here
    SESSIONS[sid] = nil
    fire("HideLeaderScreen")
    lfire("DiplomacyActionView_ShowIngameUI")
end
"""


class World:
    def __init__(self):
        self.lua = lua51.LuaRuntime(unpack_returned_tuples=True)
        self.lua.execute(_WORLD)

    def run(self, code: str) -> list[str]:
        self.lua.execute("OUT = {}")
        self.lua.execute(code)
        out = list(self.lua.globals().OUT.values())
        assert out[-1] == lq.SENTINEL
        return out[:-1]

    def do(self, code: str) -> None:
        self.lua.execute(code)

    def install(self, epoch: str | None = None) -> list[str] | None:
        return lq.parse_diplomacy_watch_install(
            self.run(lq.build_diplomacy_watch_install(epoch))
        )

    def read(self) -> lq.DiplomacyWatchState:
        state = lq.parse_diplomacy_watch(self.run(lq.build_diplomacy_watch_read()))
        assert state is not None
        return state

    def handlers(self, name: str, lua_event: bool = False) -> int:
        store = "LHANDLERS" if lua_event else "HANDLERS"
        return self.lua.eval(f'count({store}, "{name}")')


@pytest.fixture
def world():
    return World()


# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------


class TestInstall:
    def test_hooks_the_events_the_games_ui_uses(self, world):
        hooked = world.install()
        for name in (
            "DiplomacyStatement",
            "DiplomacySessionClosed",
            "ShowLeaderScreen",
            "HideLeaderScreen",
            "DiplomacyActionView_HideIngameUI",
            "DiplomacyActionView_ShowIngameUI",
            "LocalPlayerTurnBegin",
            "LocalPlayerTurnEnd",
            "PlayerTurnActivated",
        ):
            assert name in hooked
        state = world.read()
        assert state.installed and not state.waiting and state.seq == 0
        assert (state.game_turn, state.local_player, state.turn_active) == (10, 0, True)

    def test_second_install_keeps_handlers_state_and_epoch(self, world):
        world.install("first")
        world.do('ai_opens(7, 2, "DENOUNCE")')
        before = world.read()
        world.install("second")
        after = world.read()
        assert world.handlers("DiplomacyStatement") == 1
        assert world.handlers("DiplomacyActionView_HideIngameUI", True) == 1
        assert after.epoch == "first"
        assert (after.seq, after.waiting, after.wsid) == (before.seq, True, 7)

    def test_version_change_replaces_the_handlers(self, world, monkeypatch):
        world.install("old")
        world.do('ai_opens(7, 2, "DENOUNCE")')
        monkeypatch.setattr(dw, "WATCH_VERSION", dw.WATCH_VERSION + 1)
        world.do("SESSIONS = {}")
        world.install("new")
        assert world.handlers("DiplomacyStatement") == 1
        assert world.handlers("DiplomacyActionView_ShowIngameUI", True) == 1
        state = world.read()
        assert state.epoch == "new" and state.seq == 0 and not state.waiting
        # Only the new handlers count events
        world.do('ai_opens(8, 1, "DENOUNCE")')
        assert world.read().seq == 3

    def test_an_event_the_game_lacks_is_skipped(self, world):
        world.do(
            'MISSING["PlayerTurnDeactivated"] = true; MISSING["DiplomacyMeet"] = true'
        )
        hooked = world.install()
        assert "PlayerTurnDeactivated" not in hooked and "DiplomacyMeet" not in hooked
        assert "DiplomacyStatement" in hooked

    def test_game_restart_wipes_everything_and_install_starts_again(self, world):
        world.install("a")
        world.do('ai_opens(7, 2, "DENOUNCE")')
        world.do(
            "__civmcp_dw = nil; HANDLERS = {}; LHANDLERS = {}; ExposedMembers = {}; SESSIONS = {}"
        )
        assert not world.read().installed
        world.install("b")
        state = world.read()
        assert state.installed and state.epoch == "b" and not state.waiting

    @pytest.mark.parametrize("load", ["SEED = 22", "TURN = 9"])
    def test_load_ignores_another_game_or_a_future_turn(self, world, load):
        world.do(
            "SEED = 11; GameConfiguration = {GetValue = function() return SEED end}"
        )
        world.install("a")
        world.do('ai_opens(7, 2, "DENOUNCE")')
        assert world.read().waiting
        world.do("SESSIONS = {}; " + load)
        assert not world.read().installed
        world.install("b")
        state = world.read()
        assert state.epoch == "b" and not state.waiting
        assert world.handlers("DiplomacyStatement") == 1

    def test_a_table_that_outlived_its_handlers_is_replaced(self, world):
        # The UI state was rebuilt (handlers gone) but the shared table stayed.
        world.install("a")
        world.do('ai_opens(7, 2, "DENOUNCE")')
        world.do("__civmcp_dw = nil; HANDLERS = {}; LHANDLERS = {}; SESSIONS = {}")
        assert world.read().waiting  # stale until the next install
        world.install("b")
        state = world.read()
        assert state.epoch == "b" and not state.waiting
        assert world.handlers("DiplomacyStatement") == 1

    def test_without_exposed_members_the_install_reports_unavailable(self, world):
        world.do("ExposedMembers = nil")
        assert world.install() is None

    def test_a_failing_handler_body_cannot_raise_into_the_game(self, world):
        world.install()
        world.do("DiplomacyManager = nil")
        world.do(
            'fire("DiplomacyStatement", 2, 0, { SessionID = 5, StatementType = 1 })'
        )
        state = world.read()
        # Without the manager the statement still counts, as a plain statement
        assert state.waiting and state.wkind == "statement" and state.wother == 2
        world.do('fire("DiplomacySessionClosed", 5)')
        assert not world.read().waiting
        # A close for a session it never saw, with no way to look it up: ignored
        world.do(
            'fire("DiplomacyStatement", 2, 0, { SessionID = 6, StatementType = 1 })'
        )
        world.do('fire("DiplomacySessionClosed", 99)')
        assert world.read().waiting


# ---------------------------------------------------------------------------
# The waiting flag
# ---------------------------------------------------------------------------


class TestWaitingFlag:
    @pytest.mark.parametrize(
        "stype,kind",
        [
            ("FIRST_MEET_NEAR_INITIATOR", "first-meet"),
            ("DECLARE_SURPRISE_WAR", "war"),
            ("DECLARE_JOINT_FORMAL_WAR", "war"),
            ("MAKE_DEAL", "deal"),
            ("MAKE_DEMAND", "deal"),
            ("DENOUNCE", "statement"),
            ("DECLARE_FRIEND", "statement"),
            ("WARNING_TOO_MANY_TROOPS_NEAR_ME", "statement"),
        ],
    )
    def test_open_then_close_for_each_kind(self, world, stype, kind):
        world.install()
        world.do(f'ai_opens(7, 2, "{stype}")')
        state = world.read()
        assert state.waiting and state.wkind == kind
        assert (state.wother, state.wsid, state.stype, state.wturn) == (2, 7, stype, 10)
        assert state.leader_shown and state.scene_open
        assert state.kind == "leader-screen-shown"
        opened = state.seq

        world.do("closes(7)")
        state = world.read()
        assert not state.waiting and state.wkind == "" and state.wother == -1
        assert not state.leader_shown and not state.scene_open
        assert state.seq > opened and state.kind == "ui-shown"

    def test_follow_up_statements_keep_the_screen_and_its_first_kind(self, world):
        world.install()
        world.do('ai_opens(7, 2, "FIRST_MEET_NEAR_INITIATOR")')
        first = world.read()
        world.do(
            'fire("DiplomacyStatement", 2, 0, { SessionID = 7, StatementType = "FIRST_MEET_NO_MANS_INFO_EXCHANGE" })'
        )
        state = world.read()
        assert (
            state.waiting and state.wkind == "first-meet" and state.wseq == first.wseq
        )
        assert state.stype == "FIRST_MEET_NO_MANS_INFO_EXCHANGE"
        assert state.seq == first.seq + 1

    def test_a_queued_second_session_keeps_waiting_until_both_close(self, world):
        world.install()
        world.do('ai_opens(7, 2, "DENOUNCE")')
        world.do('ai_opens(8, 3, "MAKE_DEAL")')
        state = world.read()
        assert state.waiting and state.wother == 3 and state.wkind == "deal"
        world.do("closes(7)")
        assert world.read().waiting
        world.do("closes(8)")
        assert not world.read().waiting

    def test_one_session_after_another_gets_a_new_wseq(self, world):
        world.install()
        world.do('ai_opens(7, 2, "DENOUNCE")')
        first = world.read().wseq
        world.do("closes(7)")
        world.do('ai_opens(8, 3, "DENOUNCE")')
        state = world.read()
        assert state.waiting and state.wseq > first and state.wother == 3

    def test_a_session_the_local_player_opened_is_not_waiting(self, world):
        world.install()
        world.do("SESSIONS[9] = { FromPlayer = 0, ToPlayer = 2 }")
        world.do(
            'fire("DiplomacyStatement", 2, 0, { SessionID = 9, StatementType = "DENOUNCE_FROM_HUMAN" })'
        )
        state = world.read()
        assert not state.waiting and state.seq == 1 and state.other == 2
        world.do('fire("DiplomacySessionClosed", 9)')
        state = world.read()
        assert not state.waiting and state.kind == "session-closed"

    def test_statements_between_other_players_are_ignored(self, world):
        world.install()
        world.do("SESSIONS[4] = { FromPlayer = 2, ToPlayer = 3 }")
        world.do(
            'fire("DiplomacyStatement", 2, 3, { SessionID = 4, StatementType = "DENOUNCE" })'
        )
        world.do('fire("DiplomacySessionClosed", 4)')
        assert world.read().seq == 0

    def test_statement_without_a_session_id_is_tracked_by_player(self, world):
        world.install()
        world.do("SESSIONS[7] = { FromPlayer = 2, ToPlayer = 0 }")
        world.do('fire("DiplomacyStatement", 2, 0, "not a table")')
        state = world.read()
        assert state.waiting and (state.wother, state.wsid) == (2, -1)
        world.do('fire("DiplomacySessionClosed", 7)')
        assert not world.read().waiting

    def test_informational_events_do_not_set_waiting(self, world):
        world.install()
        world.do('fire("DiplomacyDeclareWar", 2, 0)')
        assert (world.read().kind, world.read().other) == ("war-declared", 2)
        world.do('fire("DiplomacyMeet", 0, 3)')
        assert (world.read().kind, world.read().other) == ("met", 3)
        world.do('fire("DiplomacyIncomingDeal", 2, 0, 1)')
        assert (world.read().kind, world.read().other) == ("deal-incoming", 2)
        world.do('fire("DiplomacyDeclareWar", 2, 3)')  # not ours
        state = world.read()
        assert state.seq == 3 and not state.waiting


class TestReconcile:
    def test_install_clears_a_flag_whose_close_was_missed(self, world):
        world.install()
        world.do('ai_opens(7, 2, "DENOUNCE")')
        world.do("SESSIONS = {}")  # closed, but no event reached the handler
        assert world.read().waiting
        world.install()
        state = world.read()
        assert not state.waiting and state.fixes == 1 and state.kind == "reconciled"

    def test_install_picks_up_a_screen_that_is_already_open(self, world):
        world.do("SESSIONS[7] = { FromPlayer = 2, ToPlayer = 0 }")
        world.install()
        state = world.read()
        assert state.waiting and (state.wother, state.wsid) == (2, 7)
        assert state.wkind == "statement" and state.wseq == state.seq == 1
        # ...and its close is then tracked like any other
        world.do("closes(7)")
        assert not world.read().waiting

    def test_install_leaves_a_correct_flag_alone(self, world):
        world.install()
        world.do('ai_opens(7, 2, "MAKE_DEAL")')
        before = world.read()
        world.install()
        after = world.read()
        assert (after.seq, after.wkind, after.fixes) == (before.seq, "deal", 0)

    def test_a_session_the_local_player_opened_is_not_adopted(self, world):
        world.do("SESSIONS[7] = { FromPlayer = 0, ToPlayer = 2 }")
        world.install()
        assert not world.read().waiting


# ---------------------------------------------------------------------------
# The local turn
# ---------------------------------------------------------------------------


class TestLocalTurn:
    def test_normal_advance_is_not_a_reopen(self, world):
        world.install()
        world.do('fire("LocalPlayerTurnEnd"); ACTIVE = false')
        assert not world.read().reopened_in(10)
        world.do('TURN = 11; ACTIVE = true; fire("LocalPlayerTurnBegin")')
        state = world.read()
        assert not state.reopened_in(10) and not state.reopened_in(11)
        assert (state.open_turn, state.close_turn) == (11, 10)

    def test_turn_opening_again_in_the_same_game_turn_is_a_reopen(self, world):
        world.install()
        world.do('fire("LocalPlayerTurnEnd"); ACTIVE = false')
        world.do('ai_opens(7, 2, "DENOUNCE")')
        world.do("closes(7)")
        assert not world.read().reopened_in(10)
        world.do('ACTIVE = true; fire("PlayerTurnActivated", 0, false)')
        state = world.read()
        assert state.reopened_in(10) and not state.reopened_in(11)
        # The request sent again closes the turn: no longer reopened
        world.do('fire("LocalPlayerTurnEnd"); ACTIVE = false')
        assert not world.read().reopened_in(10)

    def test_not_a_reopen_while_a_screen_waits_or_the_turn_is_inactive(self, world):
        world.install()
        world.do('fire("LocalPlayerTurnEnd")')
        world.do('fire("LocalPlayerTurnBegin")')
        assert world.read().reopened_in(10)
        world.do("ACTIVE = false")
        assert not world.read().reopened_in(10)
        world.do('ACTIVE = true; ai_opens(7, 2, "DENOUNCE")')
        assert not world.read().reopened_in(10)

    def test_another_players_turn_events_are_ignored(self, world):
        world.install()
        world.do('fire("LocalPlayerTurnEnd")')
        world.do(
            'fire("PlayerTurnActivated", 2, true); fire("PlayerTurnActivated", 2, false)'
        )
        state = world.read()
        assert state.open_seq == 0 and not state.reopened_in(10)

    def test_a_second_human_taking_over_is_not_a_reopen(self, world):
        # Hotseat: player 0 ends, player 1 becomes the local player.
        world.install()
        world.do('fire("LocalPlayerTurnEnd")')
        world.do('ME = 1; fire("LocalPlayerTurnBegin")')
        state = world.read()
        assert (state.close_player, state.open_player, state.local_player) == (0, 1, 1)
        assert not state.reopened_in(10)


# ---------------------------------------------------------------------------
# The GameCore read
# ---------------------------------------------------------------------------


class TestRead:
    def test_absent_table_still_gives_the_turn(self, world):
        state = world.read()
        assert not state.installed
        assert (state.game_turn, state.local_player, state.turn_active) == (10, 0, True)
        assert not state.waiting and not state.reopened_in(10)

    def test_absent_exposed_members(self, world):
        world.do("ExposedMembers = nil")
        assert not world.read().installed

    def test_another_versions_table_reads_as_absent(self, world):
        world.do("ExposedMembers.CivMcpDiplo = { ver = 0, waiting = true }")
        assert not world.read().installed

    def test_is_turn_active_missing_gives_none(self, world):
        world.install()
        world.do("Players[0].IsTurnActive = nil")
        state = world.read()
        assert state.installed and state.turn_active is None

    def test_one_short_line(self, world):
        world.install()
        world.do('ai_opens(7, 2, "WARNING_STOP_CONVERTING_MY_CITIES_FROM_AI")')
        lines = world.run(lq.build_diplomacy_watch_read())
        assert len(lines) == 1 and len(lines[0]) < 200

    def test_parser_rejects_damaged_lines(self):
        assert lq.parse_diplomacy_watch([]) is None
        assert lq.parse_diplomacy_watch(["DW|1|10|0|1|abc|3"]) is None
        assert lq.parse_diplomacy_watch(["DW|x"]) is None

    def test_player_name(self, world):
        assert lq.parse_player_name(world.run(lq.build_player_name_query(2))) == (
            "Civ2 (Leader2)"
        )
        world.do("Locale = nil")
        assert lq.parse_player_name(world.run(lq.build_player_name_query(2))) == (
            "2 (2)"
        )
        assert lq.parse_player_name(world.run(lq.build_player_name_query(99))) == ""


class TestSignalText:
    def test_waiting(self):
        state = lq.DiplomacyWatchState(
            installed=True, waiting=True, wkind="first-meet", wother=3, wturn=12
        )
        text = nr.narrate_diplomacy_signal(state, "Rome (Trajan)")
        assert text.startswith("Rome (Trajan) wants to talk: a first meeting")
        assert "respond_to_diplomacy" in text

    def test_not_waiting_and_not_installed(self):
        quiet = lq.DiplomacyWatchState(installed=True)
        assert nr.narrate_diplomacy_signal(quiet, "") == "No leader screen is waiting."
        assert "not installed" in nr.narrate_diplomacy_signal(None, "")
        absent = lq.DiplomacyWatchState(installed=False)
        assert "not installed" in nr.narrate_diplomacy_signal(absent, "")


# ---------------------------------------------------------------------------
# The probe recorder
# ---------------------------------------------------------------------------


class TestProbeRecorder:
    def install(self, world):
        return lq.parse_diplomacy_probe_install(
            world.run(lq.build_diplomacy_probe_install("p1"))
        )

    def tail(self, world, since=0, max_entries=120):
        return lq.parse_diplomacy_probe_tail(
            world.run(lq.build_diplomacy_probe_tail(since, max_entries))
        )

    def test_records_every_candidate_with_safe_args(self, world):
        world.do('MISSING["LeaderPopup"] = true')
        world.install()  # the watcher first, as the probe script does
        epoch, clock, hooked, missing = self.install(world)
        assert epoch == "p1" and clock == "os.clock"
        assert "DiplomacyStatement" in hooked and "L.DiploScene_SceneOpened" in hooked
        assert missing == ["LeaderPopup"]

        world.do('ai_opens(7, 2, "FIRST_MEET_NEAR_INITIATOR")')
        world.do('fire("DiplomacyRelationshipChanged", 2, 3, 1234567, true)')
        world.do(
            'fire("NotificationAdded", 0, "a b,c|d;e", { x = 1, y = "z", t = {} }, nil)'
        )
        world.do("closes(7)")
        tail = self.tail(world)
        assert tail.installed and tail.complete and tail.seq == len(tail.entries) == 8
        names = [e.name for e in tail.entries]
        assert names == [
            "DiplomacyStatement",
            "L.DiplomacyActionView_HideIngameUI",
            "ShowLeaderScreen",
            "DiplomacyRelationshipChanged",
            "NotificationAdded",
            "DiplomacySessionClosed",
            "HideLeaderScreen",
            "L.DiplomacyActionView_ShowIngameUI",
        ]
        stmt = tail.entries[0]
        assert stmt.turn == 10 and stmt.clock >= 0
        assert stmt.args == [
            "from=2",
            "to=0",
            "local=1",
            "sid=7",
            "type=FIRST_MEET_NEAR_INITIATOR",
            "sub=NONE",
            "init=2",
            "resp=nil",
            "deal=nil",
        ]
        # The watcher's handler ran first, so its flag is already set
        assert stmt.flags.startswith("w1")
        assert tail.entries[3].args == ["2", "3", "1234567", "T"]
        assert tail.entries[4].args == ["0", "a_b_c_d_e", "{x:1/y:z}", "nil"]
        assert tail.entries[5].args == ["sid=7", "from=2", "to=0", "local=1"]
        assert tail.entries[7].flags.startswith("w0")

    def test_tail_sends_only_what_is_new(self, world):
        self.install(world)
        world.do('for i = 1, 5 do fire("LocalPlayerTurnBegin") end')
        assert [e.seq for e in self.tail(world, since=3).entries] == [4, 5]
        assert self.tail(world, since=5).entries == []

    def test_long_bursts_are_split_over_lines_and_calls(self, world):
        self.install(world)
        world.do(
            'for i = 1, 200 do fire("DiplomacyRelationshipChanged", i, 2, 123456789, true) end'
        )
        lines = world.run(lq.build_diplomacy_probe_tail(0, 120))
        assert all(len(line) <= 1210 for line in lines)
        tail = lq.parse_diplomacy_probe_tail(lines)
        assert tail.complete and (tail.first, tail.last, tail.seq) == (1, 120, 200)
        rest = self.tail(world, since=tail.last)
        assert rest.complete and [e.seq for e in rest.entries] == list(range(121, 201))

    def test_ring_drops_the_oldest(self, world, monkeypatch):
        monkeypatch.setattr(dw, "PROBE_BUFFER_CAP", 10)
        self.install(world)
        world.do('for i = 1, 25 do fire("LocalPlayerTurnEnd") end')
        tail = self.tail(world)
        assert tail.complete and (tail.first, tail.seq) == (16, 25)
        assert [e.seq for e in tail.entries] == list(range(16, 26))

    def test_install_is_idempotent_and_absence_is_reported(self, world):
        assert not self.tail(world).installed
        self.install(world)
        self.install(world)
        assert world.handlers("DiplomacyStatement") == 1
        world.do("ExposedMembers = {}")
        assert not self.tail(world).installed

    def test_a_cut_line_is_not_complete(self, world):
        self.install(world)
        world.do('for i = 1, 3 do fire("LocalPlayerTurnEnd") end')
        lines = world.run(lq.build_diplomacy_probe_tail(0))
        lines[1] = lines[1][: len(lines[1]) // 2]
        assert not lq.parse_diplomacy_probe_tail(lines).complete
        assert not lq.parse_diplomacy_probe_tail(lines[:1]).complete


def _load_probe_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "diplomacy_event_probe.py"
    spec = importlib.util.spec_from_file_location("diplomacy_event_probe", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestProbeSummary:
    """The script's line format and its --summary digest, from recorded Lua."""

    def record(self, world, probe, lines):
        tail = lq.parse_diplomacy_probe_tail(
            world.run(lq.build_diplomacy_probe_tail(self.since))
        )
        for e in tail.entries:
            lines.append(probe.format_event(e))
            self.since = e.seq
        lines.append(probe.format_watch(world.read()))

    def test_sequences_per_kind_and_the_reopened_turn(self, world):
        probe = _load_probe_script()
        self.since = 0
        lines = ["# started"]
        world.install()
        world.run(lq.build_diplomacy_probe_install("p1"))

        world.do('fire("LocalPlayerTurnEnd"); ACTIVE = false')
        for sid, who in ((7, 2), (8, 3)):  # two denouncements, same sequence
            world.do(f'ai_opens({sid}, {who}, "DENOUNCE")')
            world.do(f'fire("NotificationAdded", 0, {sid})')
            self.record(world, probe, lines)
            world.do(f"closes({sid})")
            self.record(world, probe, lines)
        world.do('ai_opens(9, 2, "MAKE_DEAL")')
        world.do('fire("DiplomacyIncomingDeal", 2, 0, 1)')
        world.do('fire("DiplomacyIncomingDeal", 3, 1, 1)')  # between two others
        self.record(world, probe, lines)
        world.do("closes(9)")
        world.do('ACTIVE = true; fire("PlayerTurnActivated", 0, false)')
        self.record(world, probe, lines)
        world.do('fire("LocalPlayerTurnEnd"); TURN = 11; fire("LocalPlayerTurnBegin")')
        world.do('ai_opens(10, 3, "FIRST_MEET_NO_MANS")')  # still open at the end
        self.record(world, probe, lines)

        assert lines[1].startswith("E 000001 T010 +")
        assert " LocalPlayerTurnEnd [W=0 AV=? DV=?] me=0" in lines[1]
        assert any(
            line.startswith("W ") and "waiting=1 kind=statement other=2 sid=7" in line
            for line in lines
        )

        text = probe.summarize(lines)
        assert "4 diplomacy screen(s)" in text
        assert "screens by kind: statement=2, deal=1, first-meet=1, war=0" in text
        assert (
            "first statement types: DENOUNCE x2, FIRST_MEET_NO_MANS x1, MAKE_DEAL x1"
            in text
        )
        assert "== war: NOT OBSERVED ==" in text
        assert "sequence 1, seen 2x." in text  # both denouncements, one sequence
        assert "opened by AI" in text and "watcher flag set, cleared" in text
        assert "NEVER CLOSED in this log" in text
        statement = text[text.index("== statement") : text.index("== deal")]
        steps = [
            ln.split("s  ", 1)[1].split(" [")[0]
            for ln in statement.splitlines()[2:]
            if "s  " in ln
        ]
        assert steps == [
            "DiplomacyStatement",
            "L.DiplomacyActionView_HideIngameUI",
            "ShowLeaderScreen",
            "DiplomacySessionClosed",
            "HideLeaderScreen",
            "L.DiplomacyActionView_ShowIngameUI",
        ]
        assert "them->me type=DENOUNCE sub=NONE" in statement
        deal = text[text.index("== deal") : text.index("== first-meet")]
        assert deal.count("DiplomacyIncomingDeal") == 1
        assert "(normal advance): 1" in text and "(reopened): 1" in text
        assert "REOPENED in T10: LocalPlayerTurnEnd #1 then PlayerTurnActivated" in text
        assert "watcher lines with reopened=1: 1" in text
        assert "DiplomacyMeetMajors" in text[text.index("never fired:") :]

    def test_empty_log(self):
        assert _load_probe_script().summarize(["# nothing"]) == "No events in the log."


# ---------------------------------------------------------------------------
# end_turn
# ---------------------------------------------------------------------------

END_TURN_LUA = lq.build_end_turn()
T = 50


def quiet(**kw) -> lq.DiplomacyWatchState:
    """A watcher state for turn T with the local turn closed (AI moving)."""
    base = dict(
        installed=True,
        game_turn=T,
        local_player=0,
        turn_active=False,
        epoch="e",
        open_seq=1,
        open_turn=T,
        open_player=0,
        close_seq=2,
        close_turn=T,
        close_player=0,
    )
    base.update(kw)
    return lq.DiplomacyWatchState(**base)


def waiting(wseq=5, **kw) -> lq.DiplomacyWatchState:
    base = dict(waiting=True, wkind="statement", wother=2, wsid=7, wseq=wseq)
    base.update(kw)
    return quiet(**base)


def reopened(open_seq=9) -> lq.DiplomacyWatchState:
    return quiet(turn_active=True, open_seq=open_seq)


def advanced_state() -> lq.DiplomacyWatchState:
    return quiet(game_turn=T + 1, turn_active=True, open_seq=20, open_turn=T + 1)


ABSENT = lq.DiplomacyWatchState(installed=False, game_turn=T, local_player=0)
SESSION = DiplomacySession(
    session_id=7,
    other_player_id=2,
    other_civ_name="Rome",
    other_leader_name="Trajan",
    choices=[],
    dialogue_text="You are weak.",
    buttons="GOODBYE",
)


class FakeConn:
    def __init__(self, game):
        self.game = game
        self.writes: list[str] = []

    async def execute_read(self, lua, timeout=5.0):
        if lua.startswith("print(Game.GetCurrentGameTurn())"):
            return [str(self.game.turn)]
        return []

    async def execute_write(self, lua, timeout=5.0, *, replay_on_disconnect=True):
        self.writes.append(lua)
        if "UI.RequestAction(ActionTypes.ACTION_ENDTURN)" in lua:
            assert not replay_on_disconnect
            return ["OK:TURN_ENDED"]
        return ["NONE"] if "EndTurnBlocking" in lua else []


class FakeGame:
    """The parts of GameState that execute_end_turn touches.

    ``watch`` is the list of watcher states the GameCore read returns, one per
    read, the last one repeating. ``sessions`` likewise for the InGame session
    query (the first is the check at the start of end_turn).
    """

    def __init__(self, watch, sessions=((),), advance_after_sleep=None):
        self.conn = FakeConn(self)
        self.turn = T
        self._watch = list(watch)
        self._sessions = [list(s) for s in sessions]
        self.session_queries = 0
        self.watch_reads = 0
        self.installs = 0
        self.advance_after_sleep = advance_after_sleep
        self.slept = 0.0
        self._run_aborted = False
        self._end_turn_lock = asyncio.Lock()
        self._local_player_id = 0
        self._last_reopen = None
        self._uncertain_epoch = None
        self._pending_end_turn = False
        self._pending_end_turn_from = None
        self._last_snapshot = None
        self._last_game_over = None
        self._high_water_turn = 0
        self._advisor_calls_this_turn = 0
        self._save_load_history = []

    # -- watcher ------------------------------------------------------------
    async def install_diplomacy_watch(self):
        self.installs += 1
        return "e"

    async def get_diplomacy_watch(self):
        self.watch_reads += 1
        state = self._watch.pop(0) if len(self._watch) > 1 else self._watch[0]
        if isinstance(state, Exception):
            raise state
        if state is not None and state.game_turn > self.turn:
            self.turn = state.game_turn
        if state is not None and self.turn > state.game_turn:
            return advanced_state()
        return state

    # -- everything else ----------------------------------------------------
    async def get_diplomacy_sessions(self):
        self.session_queries += 1
        s = self._sessions
        return s.pop(0) if len(s) > 1 else s[0]

    async def check_game_over(self):
        return None

    async def get_pending_deals(self):
        return []

    async def dismiss_popup(self):
        return ""

    async def dismiss_advisor_popup(self):
        return False

    async def get_world_congress(self):
        raise RuntimeError("no congress in this fake")

    async def _take_snapshot(self):
        return SimpleNamespace(turn=self.turn, cities={}, stockpiles=None)

    def _diff_snapshots(self, before, after):
        return []

    async def get_victory_progress(self):
        raise RuntimeError("not needed")

    def _build_turn_report(self, turn_before, turn_after, *args, **kwargs):
        return f"REPORT {turn_before}->{turn_after}"

    @property
    def end_turn_requests(self) -> int:
        return sum(
            "UI.RequestAction(ActionTypes.ACTION_ENDTURN)" in cmd
            for cmd in self.conn.writes
        )


@pytest.fixture
def run(monkeypatch):
    """Run execute_end_turn with virtual sleeps; returns (result, game)."""

    def _run(game: FakeGame) -> str:
        async def fake_sleep(seconds):
            game.slept += seconds
            if (
                game.advance_after_sleep is not None
                and game.slept >= game.advance_after_sleep
            ):
                game.turn = T + 1

        monkeypatch.setattr(et.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(
            "civ_mcp.autosave.saves_work_on_this_platform", lambda: False
        )
        return asyncio.run(et.execute_end_turn(game))

    return _run


class TestEndTurnEarlyReturn:
    def test_returns_turn_paused_as_soon_as_the_flag_appears(self, run):
        game = FakeGame(
            watch=[quiet(), quiet(), waiting()],
            sessions=[[], [SESSION]],
        )
        result = run(game)
        assert result == (
            "Turn paused — AI diplomatic proposal from Rome (Trajan) [goodbye].\n"
            'Rome says: "You are weak."\n'
            "Use respond_to_diplomacy to handle it, then end_turn again."
        )
        # Third half-second tick plus the settle delay, not the 45 s probe
        assert game.slept == pytest.approx(1.5 + et._WATCH_SETTLE)
        assert game.installs == 1 and game.end_turn_requests == 1
        assert game.session_queries == 2  # the start-of-call check + this one
        # The request is still in flight, exactly as with the delayed probe
        assert game._pending_end_turn and game._pending_end_turn_from == T

    def test_flag_during_the_slow_phase_returns_on_that_tick(self, run):
        game = FakeGame(
            watch=[quiet()] * 10 + [waiting()],
            sessions=[[], [SESSION]],
        )
        result = run(game)
        assert result.startswith("Turn paused — AI diplomatic proposal from Rome")
        assert game.slept < 15

    def test_a_stale_flag_costs_two_queries_then_the_turn_goes_on(self, run):
        game = FakeGame(watch=[waiting()], advance_after_sleep=30)
        result = run(game)
        assert result == f"REPORT {T}->{T + 1}"
        # start-of-call check + two watcher checks; the 45 s probe never ran
        assert game.session_queries == 3
        assert game.end_turn_requests == 1 and not game._pending_end_turn

    def test_a_second_screen_is_checked_again(self, run):
        game = FakeGame(
            watch=[waiting(5), waiting(5), waiting(5), waiting(9)],
            sessions=[[], [], [], [SESSION]],
        )
        assert run(game).startswith("Turn paused")
        assert game.session_queries == 4

    def test_war_only_session_is_dismissed_and_the_turn_report_follows(self, run):
        war = DiplomacySession(
            session_id=7,
            other_player_id=2,
            other_civ_name="Rome",
            other_leader_name="Trajan",
            choices=[],
            dialogue_text="War!",
            is_at_war=True,
        )
        game = FakeGame(
            watch=[quiet(), waiting(wkind="war")],
            sessions=[[], [war]],
            advance_after_sleep=4,
        )
        assert run(game) == f"REPORT {T}->{T + 1}"
        assert lq.build_diplomacy_respond(2, "EXIT") in game.conn.writes
        assert game.end_turn_requests == 1


class TestEndTurnFallback:
    def test_absent_watcher_keeps_the_delayed_probe(self, run):
        game = FakeGame(watch=[ABSENT], sessions=[[], [SESSION]])
        result = run(game)
        assert result.startswith("Turn paused — AI diplomatic proposal from Rome")
        assert 45 <= game.slept < 60
        assert game.session_queries == 2

    def test_unreadable_watcher_falls_back_to_the_turn_number_read(self, run):
        game = FakeGame(watch=[RuntimeError("no such state")], advance_after_sleep=3)
        assert run(game) == f"REPORT {T}->{T + 1}"
        assert game.session_queries == 1 and game.end_turn_requests == 1

    def test_unparseable_watcher_line_falls_back_too(self, run):
        game = FakeGame(watch=[None], advance_after_sleep=3)
        assert run(game) == f"REPORT {T}->{T + 1}"

    def test_a_failing_install_does_not_stop_the_turn(self, run):
        game = FakeGame(watch=[ABSENT], advance_after_sleep=1)

        async def boom():
            raise RuntimeError("install failed")

        game.install_diplomacy_watch = boom
        assert run(game) == f"REPORT {T}->{T + 1}"

    def test_events_that_never_fire_change_nothing(self, run):
        # Installed, but the flag never appears: the 45 s probe still finds it
        game = FakeGame(watch=[quiet()], sessions=[[], [SESSION]])
        assert run(game).startswith("Turn paused")
        assert 45 <= game.slept < 60

    def test_plain_advance_reads_the_turn_from_the_watcher_line(self, run):
        game = FakeGame(watch=[quiet(), quiet(), advanced_state()])
        assert run(game) == f"REPORT {T}->{T + 1}"
        assert game.slept == pytest.approx(1.5)


class TestEndTurnReentry:
    def pending(self, game: FakeGame) -> FakeGame:
        game._pending_end_turn = True
        game._pending_end_turn_from = T
        game._last_snapshot = SimpleNamespace(turn=T, cities={}, stockpiles=None)
        return game

    def test_reconcile_missed_close_on_active_reentry(self, run):
        stale = waiting(turn_active=True, open_seq=9)
        game = self.pending(
            FakeGame(watch=[stale, reopened(), reopened()], advance_after_sleep=4)
        )
        assert run(game) == f"REPORT {T}->{T + 1}"
        assert game.installs == game.end_turn_requests == 1

    def test_war_dismissal_keeps_a_slow_ai_turn_pending(self, run):
        war = DiplomacySession(
            session_id=7,
            other_player_id=2,
            other_civ_name="Rome",
            other_leader_name="Trajan",
            choices=[],
            dialogue_text="War!",
            is_at_war=True,
        )
        game = FakeGame(
            watch=[waiting(wkind="war"), quiet()],
            sessions=[[], [war], []],
            advance_after_sleep=32,
        )
        assert run(game).startswith("WAR DECLARED")
        assert game._pending_end_turn and game._pending_end_turn_from == T
        assert run(game) == f"REPORT {T}->{T + 1}"
        assert game.end_turn_requests == game.installs == 1

    def test_request_in_flight_is_not_sent_again(self, run):
        game = self.pending(FakeGame(watch=[quiet()], advance_after_sleep=6))
        assert run(game) == f"REPORT {T}->{T + 1}"
        assert game.end_turn_requests == 0
        assert not game._pending_end_turn and game._pending_end_turn_from is None

    def test_reopened_local_turn_gets_a_new_request_at_once(self, run):
        # The engine finished the AI turns and handed the turn back (PR #54)
        game = self.pending(
            FakeGame(
                watch=[reopened(), reopened(), quiet(close_seq=10)],
                advance_after_sleep=3,
            )
        )
        assert run(game) == f"REPORT {T}->{T + 1}"
        assert game.end_turn_requests == 1
        assert game.slept < 10

    def test_the_same_reopen_is_answered_once(self, run):
        # The new request does not take (a blocker, say): no stream of requests
        game = self.pending(FakeGame(watch=[reopened()], advance_after_sleep=40))
        run(game)
        assert game.end_turn_requests == 1

    def test_reopen_seen_while_polling_sends_the_request_again(self, run):
        game = self.pending(
            FakeGame(
                watch=[quiet()] * 4 + [reopened()] * 5 + [quiet(close_seq=10)],
                advance_after_sleep=12,
            )
        )
        assert run(game) == f"REPORT {T}->{T + 1}"
        assert game.end_turn_requests == 1

    def test_a_briefly_reopened_turn_is_not_enough(self, run):
        game = self.pending(
            FakeGame(
                watch=[quiet()] * 3 + [reopened()] * 4 + [quiet()],
                advance_after_sleep=8,
            )
        )
        run(game)
        assert game.end_turn_requests == 0

    def test_reopen_in_a_first_call_also_sends_again(self, run):
        # A human answered the leader screen; the engine then handed back the turn
        game = FakeGame(
            watch=[quiet()] * 2 + [reopened()] * 5 + [quiet(close_seq=10)],
            advance_after_sleep=12,
        )
        assert run(game) == f"REPORT {T}->{T + 1}"
        assert game.end_turn_requests == 2

    def test_a_later_second_reopen_is_answered_too_but_no_more(self, run):
        game = FakeGame(
            watch=[reopened(9)] * 5
            + [quiet(close_seq=10)]
            + [reopened(12)] * 2
            + [quiet(close_seq=13)]
            + [reopened(15)],
            advance_after_sleep=60,
        )
        run(game)
        assert game.end_turn_requests == 1 + et._DiplomacyWatchPoll.MAX_RESENDS

    def test_without_a_watcher_the_pending_request_is_trusted_as_before(self, run):
        game = self.pending(FakeGame(watch=[ABSENT], advance_after_sleep=6))
        assert run(game) == f"REPORT {T}->{T + 1}"
        assert game.end_turn_requests == 0

    def test_paused_then_answered_then_advanced(self, run):
        # The whole exchange: pause, the agent answers, the second call waits
        game = FakeGame(watch=[quiet(), waiting()], sessions=[[], [SESSION], []])
        assert run(game).startswith("Turn paused")
        assert game._pending_end_turn
        game._watch = [quiet()]
        game.advance_after_sleep = game.slept + 2
        assert run(game) == f"REPORT {T}->{T + 1}"
        assert game.end_turn_requests == 1 and game.installs == 1


@pytest.mark.parametrize("replay", [False, True])
def test_disconnect_reconnects_but_only_replays_when_allowed(replay):
    async def attempt():
        conn = GameConnection()
        conn.gamecore_index, conn.ingame_index = 1, 2
        conn.ensure_connected = AsyncMock()

        async def reconnect():
            conn.ingame_index = 7

        conn.reconnect = AsyncMock(side_effect=reconnect)
        conn._locked_execute = AsyncMock(side_effect=[ConnectionResetError(), ["ok"]])
        if replay:
            assert await conn.execute_write("ordinary") == ["ok"]
            assert conn._locked_execute.await_args.args[0] == 7
        else:
            with pytest.raises(ConnectionResetError):
                await conn.execute_write(END_TURN_LUA, replay_on_disconnect=False)
            conn._locked_execute.assert_awaited_once()
        conn.reconnect.assert_awaited_once()

    asyncio.run(attempt())


def test_recovery_is_guarded_even_when_the_reply_was_lost(world):
    world.install()
    world.do('fire("LocalPlayerTurnEnd"); fire("LocalPlayerTurnBegin")')
    world.do(
        "sent=0; ActionTypes={ACTION_ENDTURN=5}; UI={RequestAction=function() sent=sent+1 end}"
    )
    cmd = lq.build_reopened_end_turn(world.read())
    world.do("TURN=11")
    assert world.run(cmd) == ["STALE"]
    world.do("TURN=10")
    assert world.run(cmd) == ["OK:TURN_ENDED"]
    assert world.run(cmd) == ["ALREADY_SENT"]
    assert world.lua.globals().sent == 1


def test_gamecore_fallback_needs_a_pending_request_and_active_local_seat(run):
    active = lq.DiplomacyWatchState(
        installed=False, game_turn=T, local_player=0, turn_active=True
    )
    game = FakeGame(watch=[active], advance_after_sleep=7)
    game._pending_end_turn = True
    game._pending_end_turn_from = T
    run(game)
    assert game.end_turn_requests == 1
    fresh = FakeGame(watch=[active], advance_after_sleep=7)
    run(fresh)
    assert fresh.end_turn_requests == 1


def test_failed_recovery_requires_fresh_matching_observations():
    async def check():
        game = FakeGame(
            watch=[
                reopened(),
                reopened(),
                reopened(),
                None,
                reopened(),
                reopened(10),
                reopened(10),
            ]
        )
        send = game.conn.execute_write = AsyncMock(
            side_effect=[ConnectionResetError(), ["OK:TURN_ENDED"]]
        )
        poll = et._DiplomacyWatchPoll(game, T, pending=True)
        for count in (0, 1, 1, 1, 1, 1, 2):
            await poll.tick(2)
            assert send.await_count == count
        assert all(
            c.kwargs["replay_on_disconnect"] is False for c in send.await_args_list
        )
        second = et._DiplomacyWatchPoll(game, T, pending=True)
        await second.tick(2)
        await second.tick(2)
        assert send.await_count == 2

    asyncio.run(check())


def test_overlapping_end_turn_does_not_queue_another_turn(monkeypatch):
    async def check():
        game = FakeGame(watch=[reopened()])
        game._pending_end_turn = True
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(gs):
            entered.set()
            await release.wait()
            return "done"

        monkeypatch.setattr(et, "_execute_end_turn", hold)
        first = asyncio.create_task(et.execute_end_turn(game))
        await entered.wait()
        assert "Waiting" in await et.execute_end_turn(game)
        release.set()
        assert await first == "done"
        assert not game._end_turn_lock.locked()

    asyncio.run(check())


def test_missing_watcher_rechecks_active_player_and_sends_only_once(world):
    world.do(
        "sent=0; ActionTypes={ACTION_ENDTURN=5}; UI={RequestAction=function() sent=sent+1 end}"
    )
    cmd = lq.build_reopened_end_turn(world.read())
    for change in ("ACTIVE=false", "ACTIVE=true; ME=1", "ME=0; TURN=11"):
        world.do(change)
        assert world.run(cmd) == ["STALE"]
    world.do("TURN=10")
    assert world.run(cmd) == ["OK:TURN_ENDED"]
    assert world.run(cmd) == ["ALREADY_SENT"]
    assert world.lua.globals().sent == 1


def test_malformed_watcher_flag_cannot_trigger_fallback():
    for line in ("DW|x|10|0|1", "DW|0|10|0|1|junk"):
        assert lq.parse_diplomacy_watch([line]) is None


def test_initial_disconnect_preserves_pending_request(run):
    game = FakeGame(watch=[quiet()], advance_after_sleep=5)
    write = game.conn.execute_write

    async def lose_reply(lua, **kwargs):
        result = await write(lua, **kwargs)
        if lua == END_TURN_LUA:
            raise ConnectionResetError()
        return result

    game.conn.execute_write = lose_reply
    with pytest.raises(ConnectionError, match="Lost the end-turn reply"):
        run(game)
    assert game._pending_end_turn and game._pending_end_turn_from == T
    assert run(game) == f"REPORT {T}->{T + 1}"
    assert game.end_turn_requests == 1


def test_closing_selected_session_restores_previous_metadata(world):
    world.install()
    world.do('ai_opens(7, 2, "DENOUNCE")')
    first = world.read()
    world.do('ai_opens(8, 3, "MAKE_DEAL")')
    world.install()  # reconciliation must preserve existing session metadata
    world.do("closes(8)")
    s = world.read()
    assert (s.waiting, s.wsid, s.wother, s.wkind, s.stype, s.wseq, s.wturn) == (
        True,
        7,
        2,
        "statement",
        "DENOUNCE",
        first.wseq,
        first.wturn,
    )


def _world_connection(world):
    return SimpleNamespace(
        execute_read=AsyncMock(side_effect=world.run),
        execute_write=AsyncMock(side_effect=world.run),
    )


@pytest.mark.parametrize("active", [False, None])
def test_no_ui_install_when_inactive_or_unknown(world, active):
    conn = _world_connection(world)
    game = GameState(conn)
    world.do("ACTIVE=false" if active is False else "Players=nil")
    assert "not installed" in asyncio.run(game.get_diplomacy_signal())
    rec = _load_probe_script().Recorder(None, True)
    asyncio.run(rec.poll(conn))
    conn.execute_write.assert_not_called()


def test_signal_repairs_a_stale_table_even_with_same_seed_and_turn(world):
    world.install("old")
    world.do('ai_opens(7, 2, "DENOUNCE")')
    world.do("__civmcp_dw=nil; SESSIONS={}; HANDLERS={}; LHANDLERS={}")
    assert world.read().waiting
    game = GameState(_world_connection(world))
    assert "No leader" in asyncio.run(game.get_diplomacy_signal())
    assert world.read().epoch != "old"


def test_recorder_checks_handlers_and_restarts_at_sequence_one(world):
    conn = _world_connection(world)
    rec = _load_probe_script().Recorder(None, True)
    asyncio.run(rec.poll(conn))
    old = rec.epoch
    world.do("__civmcp_dp=nil; ACTIVE=false")
    conn.execute_write.reset_mock()
    asyncio.run(rec.poll(conn))
    conn.execute_write.assert_not_called()
    world.do("ACTIVE=true")
    asyncio.run(rec.poll(conn))
    assert rec.epoch and rec.epoch != old
    rec.since = 100
    world.do("__civmcp_dp=nil; HANDLERS={}; LHANDLERS={}")
    world.run(lq.build_diplomacy_probe_install("next"))
    world.do('fire("LocalPlayerTurnBegin")')
    asyncio.run(rec.poll(conn))
    assert rec.epoch == "next" and rec.since == 1
    assert any(line.startswith("E 000001") for line in rec.lines)


@pytest.mark.parametrize(
    "boundary", ["# diplomacy event probe started", "# recorder restarted (a -> b)"]
)
def test_summary_splits_reused_ids_and_uses_event_flags(boundary):
    probe = _load_probe_script()
    opened = "E 000001 T010 +1.0 DiplomacyStatement [W=1 AV=? DV=?] local=1 from=2 to=0 sid=7 init=2 type=DENOUNCE"
    closed = "E 000002 T010 +1.2 DiplomacySessionClosed [W=0 AV=? DV=?] sid=7"
    summary = probe.summarize([opened, boundary, opened, closed])
    assert "2 diplomacy screen(s)" in summary
    assert "NEVER CLOSED in this log" in summary
    assert "watcher flag set, cleared" in summary


@pytest.mark.parametrize("delivered", [False, True])
def test_initial_delivery_is_checked_in_the_ui(world, delivered):
    world.install("original")
    world.do(
        "sent=0; ActionTypes={ACTION_ENDTURN=5}; UI={RequestAction=function() sent=sent+1 end}"
    )
    if delivered:
        world.run(END_TURN_LUA)
    state = world.read()
    assert state.open_seq == state.close_seq == 0
    assert world.run(lq.build_reopened_end_turn(state)) == ["STALE"]
    retry = lq.build_reopened_end_turn(state, uncertain=True)
    assert world.run(retry) == ["ALREADY_SENT" if delivered else "OK:TURN_ENDED"]
    assert world.run(retry) == ["ALREADY_SENT"]
    assert world.lua.globals().sent == 1


@pytest.mark.parametrize("failure", [ConnectionResetError, asyncio.CancelledError])
def test_undelivered_initial_command_recovers_without_a_reopen(run, failure):
    game = FakeGame(
        watch=[quiet(turn_active=True, open_seq=0, close_seq=0)], advance_after_sleep=4
    )
    write = game.conn.execute_write

    async def drop_first(lua, **kwargs):
        if lua == END_TURN_LUA:
            raise failure()
        return await write(lua, **kwargs)

    game.conn.execute_write = drop_first
    expected = ConnectionError if failure is ConnectionResetError else failure
    with pytest.raises(expected):
        run(game)
    assert game.end_turn_requests == 0
    assert run(game) == f"REPORT {T}->{T + 1}"
    assert game.end_turn_requests == 1


def test_no_watcher_distinguishes_a_known_pause_from_a_lost_reply(world):
    world.do(
        "sent=0; ActionTypes={ACTION_ENDTURN=5}; UI={RequestAction=function() sent=sent+1 end}"
    )
    world.run(END_TURN_LUA)
    state = world.read()
    assert world.run(lq.build_reopened_end_turn(state, uncertain=True)) == [
        "ALREADY_SENT"
    ]
    assert world.run(lq.build_reopened_end_turn(state)) == ["OK:TURN_ENDED"]
    assert world.run(lq.build_reopened_end_turn(state)) == ["ALREADY_SENT"]
    assert world.lua.globals().sent == 2
