"""Hotseat hand-off: status, begin turn, and end_turn through the bridge.

Offline. The game is ``hotseat_bridge_fakes.LuaGame``: the mod's real Lua
under lupa, with a stubbed game whose only notion of hotseat is a seat
order, a hand-off screen flag and a turn counter (see ``_STUB_GAME``). The
real ``execute_end_turn`` runs against it; most of the queries it makes on
the way (blockers, popups, World Congress, snapshots) fail in that stub
world and are swallowed exactly as the production code swallows them, so
what these tests show is the hand-off logic, not the rest of end_turn.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("lupa.lua51")

from hotseat_bridge_fakes import install_mod, lua_game_thread  # noqa: E402
from test_auto_recover import REFLECTIONS, harness  # noqa: E402, F401

from civ_mcp import end_turn, hotseat, server  # noqa: E402
from civ_mcp.connection import GameConnection, LuaError  # noqa: E402
from civ_mcp.game_state import GameState  # noqa: E402
from civ_mcp.mod_bridge import ModBridgeConnection, SeatNotLocalError  # noqa: E402


@pytest.fixture
def env(tmp_path):
    mods = tmp_path / "Mods"
    command_file = install_mod(mods)
    log = tmp_path / "Lua.log"
    log.write_bytes(b"")

    def connection(seat=None) -> ModBridgeConnection:
        conn = ModBridgeConnection(mods_dir=mods, lua_log=log, seat=seat)
        conn.poll_interval = 0.005
        return conn

    def game(**options):
        return lua_game_thread(command_file, log, **options)

    return SimpleNamespace(connection=connection, game=game)


def game_state(conn) -> GameState:
    """A real GameState whose non-hotseat pre-checks are answered for it."""
    gs = GameState(conn)
    gs.check_game_over = AsyncMock(return_value=None)
    gs.get_diplomacy_sessions = AsyncMock(return_value=[])
    gs.get_pending_deals = AsyncMock(return_value=[])
    return gs


@pytest.fixture
def fast(monkeypatch):
    """Shrink end_turn's own sleeps and the hand-off settle time."""
    real_sleep = asyncio.sleep
    quick = SimpleNamespace(sleep=lambda seconds: real_sleep(min(seconds, 0.01)))
    monkeypatch.setattr(end_turn, "asyncio", quick)
    monkeypatch.setattr(hotseat.EndTurn, "settle_seconds", 1.0)


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def test_status_and_description(env):
    async def run():
        conn = env.connection(seat=5)
        return await hotseat.get_status(conn)

    with env.game(seat=3, screen="handoff"):
        status = asyncio.run(run())
    assert status == hotseat.HotseatStatus(
        seat=3,
        turn=41,
        turn_active=True,
        screen="handoff",
        has_password=False,
        paused=True,
        human_seats=(3, 5),
        leader="LEADER_SEAT3",
    )
    theirs = hotseat.describe(status, my_seat=5)
    assert "seat 3 (LEADER_SEAT3) is at the keyboard, game turn 41" in theirs
    assert "NOT you" in theirs and "Their Start Turn screen is up" in theirs
    mine = hotseat.describe(status, my_seat=3)
    assert "call begin_hotseat_turn" in mine
    assert "not pinned" in hotseat.describe(status, my_seat=None)


def test_status_parsing_tolerates_unknowns():
    status = hotseat.parse_status(
        ["seat=1|turn=7|active=unknown|screen=???|password=unknown"]
    )
    assert (status.turn_active, status.screen, status.has_password) == (
        None,
        "unknown",
        None,
    )
    assert status.human_seats == () and status.leader == ""
    with pytest.raises(LuaError):
        hotseat.parse_status(["turn=7"])
    with pytest.raises(LuaError):
        hotseat.parse_status([])


def test_bridge_helper_tells_the_transports_apart(env):
    assert hotseat.bridge(GameConnection()) is None
    conn = env.connection()
    assert hotseat.bridge(conn) is conn


# ---------------------------------------------------------------------------
# Begin turn
# ---------------------------------------------------------------------------


def test_begin_turn_presses_start_turn(env):
    async def run():
        gs = game_state(env.connection(seat=3))
        gs._pending_end_turn, gs._pending_end_turn_from = True, 40
        first = await hotseat.begin_turn(gs)
        second = await hotseat.begin_turn(gs)
        return gs, first, second, await hotseat.get_status(gs.conn)

    with env.game(seat=3, screen="handoff"):
        gs, first, second, status = asyncio.run(run())
    assert first.startswith("Turn 41 started for seat 3")
    assert second.startswith(
        "Nothing to start: seat 3 (LEADER_SEAT3)'s turn 41 is already"
    )
    assert (status.screen, status.paused) == ("none", False)
    assert gs._pending_end_turn is False and gs._pending_end_turn_from is None


def test_begin_turn_stops_at_a_password(env):
    async def run():
        gs = game_state(env.connection(seat=3))
        return await hotseat.begin_turn(gs), await hotseat.get_status(gs.conn)

    with env.game(seat=3, screen="handoff", passwords={3: "pw"}):
        text, status = asyncio.run(run())
    assert "has a hotseat password" in text and "will not" in text
    assert status.screen == "handoff" and status.paused is True


def test_begin_turn_refuses_another_seats_screen(env):
    async def run():
        gs = game_state(env.connection(seat=5))
        with pytest.raises(SeatNotLocalError):
            await hotseat.begin_turn(gs)
        return await hotseat.get_status(gs.conn)

    with env.game(seat=3, screen="handoff"):
        assert asyncio.run(run()).screen == "handoff"


def test_begin_turn_on_fire_tuner_is_a_no_op():
    gs = SimpleNamespace(conn=GameConnection())
    assert asyncio.run(hotseat.begin_turn(gs)).startswith("Not a hotseat session")


# ---------------------------------------------------------------------------
# End turn
# ---------------------------------------------------------------------------


def _end_turn(env, pin, **game_options):
    async def run():
        gs = game_state(env.connection(seat=pin))
        gs._advisor_calls_this_turn = 4
        started = time.monotonic()
        try:
            result = await gs.end_turn()
        except SeatNotLocalError as e:
            result = e
        return gs, result, time.monotonic() - started

    with env.game(**game_options) as thread:
        gs, result, seconds = asyncio.run(run())
    return gs, result, seconds, thread.box["game"]


def test_end_turn_returns_at_the_handoff_to_the_next_seat(env, fast):
    gs, result, seconds, game = _end_turn(env, 3, seat=3)
    assert result == (
        "HOTSEAT: turn 41 ended for seat 3. Seat 5 (LEADER_SEAT5) is now at the "
        "keyboard; the game turn is still 41 until every human seat has played. "
        "Your tools are locked until your seat comes round: check with "
        "hotseat_status, then call begin_hotseat_turn."
    )
    assert gs._advisor_calls_this_turn == 0
    assert "->" not in result and "Error" not in result  # not a single-player advance
    assert seconds < 5
    assert game.stub.end_requests == 1
    assert gs._pending_end_turn is False and gs._pending_end_turn_from is None
    assert (game.stub.seat, game.stub.screen) == (5, "handoff")  # left for the human


def test_end_turn_by_the_last_human_waits_out_the_ai(env, fast):
    gs, result, seconds, game = _end_turn(env, 5, seat=5, ai_ticks=40)
    assert result.startswith("HOTSEAT: turn 41 ended for seat 5. The other players")
    assert "game turn 42 has begun with seat 3 (LEADER_SEAT3) at the keyboard" in result
    assert "->" not in result
    assert game.stub.end_requests == 1


def test_end_turn_when_the_seat_comes_straight_back(env, fast):
    gs, result, _, game = _end_turn(env, 3, seat=3, humans=(3,), ai_ticks=3)
    assert result == (
        "HOTSEAT: turn 41 ended for seat 3. Turn 42 has begun and it is your seat "
        "again: the Start Turn screen is up. Call begin_hotseat_turn."
    )
    assert gs._pending_end_turn is False


def test_end_turn_that_does_not_take_reports_a_blocker_not_a_hang(env, fast):
    async def run():
        gs = game_state(env.connection(seat=3))
        return gs, await gs.end_turn()

    with env.game(seat=3) as thread:
        # Make the request a no-op, as an unresolved blocker would.
        while "game" not in thread.box:
            time.sleep(0.01)
        thread.box["game"].stub.block_end = True
        gs, result = asyncio.run(run())
    assert result.startswith("End turn requested (turn is still 41) but seat 3's turn")
    assert not result.startswith("HANG:") and "HOTSEAT" not in result
    assert gs._pending_end_turn is False  # the next call sends the request again
    assert thread.box["game"].stub.seat == 3


def test_end_turn_while_another_seat_is_local_sends_nothing(env, fast):
    gs, result, _, game = _end_turn(env, 5, seat=3)
    assert isinstance(result, SeatNotLocalError)
    assert "it is seat 3's turn" in str(result)
    assert game.stub.end_requests is None
    gs.check_game_over.assert_not_called()


def test_end_turn_before_start_turn_was_pressed(env, fast):
    gs, result, _, game = _end_turn(env, 3, seat=3, screen="handoff")
    assert "Call begin_hotseat_turn first" in result
    assert game.stub.end_requests is None
    gs, result, _, game = _end_turn(
        env, 3, seat=3, screen="handoff", passwords={3: "pw"}
    )
    assert "hotseat password" in result and game.stub.end_requests is None


def test_unpinned_end_turn_takes_the_local_seat_as_its_own(env, fast):
    gs, result, _, game = _end_turn(env, None, seat=3)
    assert result.startswith("HOTSEAT: turn 41 ended for seat 3. Seat 5")


def test_stale_pending_request_from_an_earlier_turn_is_dropped(env, fast):
    async def run():
        gs = game_state(env.connection(seat=3))
        gs._pending_end_turn, gs._pending_end_turn_from = True, 37
        return await gs.end_turn()

    with env.game(seat=3) as thread:
        result = asyncio.run(run())
    assert result.startswith("HOTSEAT: turn 41 ended for seat 3")
    assert thread.box["game"].stub.end_requests == 1  # it was sent, not skipped


def test_tuner_end_turn_never_touches_the_hotseat_path():
    gs = SimpleNamespace(conn=GameConnection())
    assert asyncio.run(hotseat.end_turn_guard(gs)) == (None, None)


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


def test_seat_refusal_is_a_plain_tool_result_not_a_connection_failure(harness):  # noqa: F811
    async def refused():
        raise SeatNotLocalError(0, 1)

    async def run():
        return [
            await server._logged(harness.ctx, "get_units", {}, refused)
            for _ in range(5)
        ]

    results = asyncio.run(run())
    assert all(r.startswith("Waiting: it is seat 1's turn") for r in results)
    assert not any(r.startswith("Error") for r in results)
    assert server._logged._conn_errors == 0  # never counts towards "game crashed"
    assert harness.calls == []
    harness.ctx.request_context.lifespan_context.logger.log_error.assert_not_called()


def test_server_end_turn_at_a_handoff_skips_turn_advance_bookkeeping(harness):  # noqa: F811
    handoff = (
        "HOTSEAT: turn 41 ended for seat 0. Seat 1 is now at the keyboard; the game "
        "turn is still 41 until every human seat has played."
    )
    harness.game.end_turn = AsyncMock(return_value=handoff)
    harness.game._end_turn_blocked = True
    app = harness.ctx.request_context.lifespan_context
    app.map_capture.capture = AsyncMock()

    result = asyncio.run(server.end_turn(harness.ctx, **REFLECTIONS))

    assert result == handoff
    assert harness.game._end_turn_blocked is False
    app.camera.clear.assert_called_once()
    # Nothing is read from the game once another seat is at the keyboard.
    harness.replay.capture.assert_not_called()
    app.map_capture.capture.assert_not_called()
    app.logger.set_turn.assert_not_called()
    assert harness.calls == []


def test_diplomacy_signal_does_not_install_ui_handlers_in_hotseat(harness, env):  # noqa: F811
    harness.game.conn = env.connection(3)
    result = asyncio.run(server.get_diplomacy_signal(harness.ctx))
    assert "get_pending_diplomacy" in result
    harness.game.get_diplomacy_signal.assert_not_called()


def test_hotseat_tools_are_not_registered_on_the_default_transport():
    names = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    assert "hotseat_status" not in names and "begin_hotseat_turn" not in names
    assert callable(server._register_hotseat_tools)


def test_hotseat_tools_through_the_server(harness, env):  # noqa: F811
    async def run():
        gs = game_state(env.connection(seat=3))
        gs._end_turn_blocked = True
        harness.ctx.request_context.lifespan_context.game = gs
        before = await server.hotseat_status(harness.ctx)
        begun = await server.begin_hotseat_turn(harness.ctx)
        after = await server.hotseat_status(harness.ctx)
        return gs, before, begun, after

    with env.game(seat=3, screen="handoff"):
        gs, before, begun, after = asyncio.run(run())
    app = harness.ctx.request_context.lifespan_context
    assert "Your Start Turn screen is up: call begin_hotseat_turn." in before
    assert begun.startswith("Turn 41 started for seat 3")
    assert "Your turn is in progress." in after
    assert gs._end_turn_blocked is False
    app.logger.set_turn.assert_called_with(41)
    harness.replay.capture.assert_awaited_once()

    harness.ctx.request_context.lifespan_context.game = MagicMock(conn=GameConnection())
    assert asyncio.run(server.hotseat_status(harness.ctx)).startswith("Not a hotseat")


# ---------------------------------------------------------------------------
# The live audit script, run against the stub game
# ---------------------------------------------------------------------------


def _load_audit_script():
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parent.parent / "scripts" / "hotseat_bridge_audit.py"
    )
    spec = importlib.util.spec_from_file_location("hotseat_bridge_audit", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_audit_script_is_read_only_and_reports_every_query(env):
    audit_script = _load_audit_script()
    lines: list[str] = []

    with env.game(seat=3, screen="handoff") as thread:
        audit = asyncio.run(audit_script.run(env.connection(seat=3), out=lines.append))
    game = thread.box["game"]
    text = "\n".join(lines)
    # Nothing game-changing: no end turn, and Start Turn was not pressed.
    assert game.stub.end_requests is None
    assert game.stub.screen == "handoff" and game.stub.closed_for is None
    assert "the Start Turn screen is up and was left alone" in text
    assert lines[0].startswith("bridge: civ6-mcp hotseat bridge")
    assert (
        "pinned to seat 3" in lines[0]
        and "seat 3 (LEADER_SEAT3) local, turn 41" in lines[1]
    )
    # Every read-only GameState query is accounted for, one way or another.
    import inspect

    reads = [
        name
        for name, _ in inspect.getmembers(GameState, inspect.iscoroutinefunction)
        if name.startswith(("get_", "list_", "check_")) or name == "_take_snapshot"
    ]
    assert len(reads) > 40
    for name in reads:
        assert any(
            line[:4] in ("OK  ", "PART", "FAIL", "SKIP") and line[6:].startswith(name)
            for line in lines
        ), name
    # The stub game has none of the game's API, so queries fail here, and a
    # failure names the Lua line the error points at.
    assert audit.counts["FAIL"] > 0
    assert any(line.strip().startswith("lua:") for line in lines)
    assert lines[-2].startswith("--- ") and "Lua chunks sent ---" in lines[-2]
    assert lines[-1].startswith("not clean: ")


def test_audit_script_stops_when_another_seat_is_local(env):
    audit_script = _load_audit_script()
    lines: list[str] = []
    with env.game(seat=3) as thread:
        audit = asyncio.run(audit_script.run(env.connection(seat=5), out=lines.append))
    text = "\n".join(lines)
    assert "Seat 3 is at the keyboard, not seat 5" in text
    assert sum(line.startswith("WAIT") for line in lines) == 1
    assert audit.counts == {"OK": 0, "PART": 0, "FAIL": 0, "SKIP": 0}
    assert thread.box["game"].lua.globals().RAN is None


def test_audit_lua_line_lookup():
    audit_script = _load_audit_script()
    code = "local a = 1\nlocal b = nil\nprint(b.x)"
    assert audit_script.lua_line("ERR:runtime: c6hb:3: attempt to index", code) == (
        "lua:3  print(b.x)"
    )
    assert audit_script.lua_line("ERR:runtime: c6hb:9: x", code).startswith(
        "lua:9  (the Lua"
    )
    assert audit_script.lua_line("ERR:something else", code) is None


def test_connection_failures_do_not_restart_a_shared_game(harness, env):
    from test_auto_recover import failing_read

    harness.game.conn = env.connection()
    harness.enable()
    result = failing_read(harness, 6)
    assert "hotseat_status" in result[-1]
    assert harness.calls == []


@pytest.mark.parametrize("trade", [True, False])
def test_inactive_seat_reports_proposal_without_resending(env, fast, trade):
    from civ_mcp.lua.models import DiplomacySession, PendingDeal

    async def run():
        gs = game_state(env.connection(seat=5))
        gs._advisor_calls_this_turn = 3
        if trade:
            gs.get_pending_deals.side_effect = [[], [PendingDeal(2, "Rome", "Trajan")]]
        else:
            gs.get_diplomacy_sessions.side_effect = [
                [],
                [DiplomacySession(1, 2, "Rome", "Trajan", [])],
            ]
        return gs, await asyncio.wait_for(gs.end_turn(), timeout=6)

    with env.game(seat=5, ai_ticks=10000) as thread:
        gs, result = asyncio.run(run())
        assert thread.box["game"].stub.end_requests == 1
    assert "Turn paused" in result and "Rome" in result
    assert ("respond_to_trade" if trade else "respond_to_diplomacy") in result
    assert gs._pending_end_turn and gs._advisor_calls_this_turn == 3


def test_game_over_fallback_when_ui_is_unavailable():
    conn = MagicMock()
    conn.execute_write = AsyncMock(side_effect=LuaError("no UI"))
    conn.execute_read = AsyncMock(
        return_value=["GAME_OVER|DEFEAT|Unknown|Elimination|dead|Unknown|-1"]
    )
    assert asyncio.run(GameState(conn).check_game_over()).is_defeat
    conn.execute_read.assert_awaited_once()
