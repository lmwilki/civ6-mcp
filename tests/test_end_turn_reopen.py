"""end_turn re-sends ACTION_ENDTURN when the engine reopens the local turn.

After an AI diplomacy session interrupts end_turn, the agent answers it and
calls end_turn again. The pending flag makes that call skip the request and
poll. The engine can, however, finish the AI turns and reopen the local turn
in the same game turn. The original request is then used up, and the poll
waited ~9 minutes for the timeout. These tests cover the detection and the
one-shot re-send.
"""

from __future__ import annotations

import asyncio

from ruleset_stubs import GATHERING_STORM, run_lua

import civ_mcp.lua as lq
from civ_mcp.connection import LuaError
from civ_mcp.end_turn import _local_turn_reopened, _ReopenWatcher
from civ_mcp.game_state import GameState

END_TURN_LUA = lq.build_end_turn()
ACTIVE = ["TURN_STATE|121|true"]
INACTIVE = ["TURN_STATE|121|false"]


class _StubConnection:
    """Answers execute_read from a queue and records execute_write calls."""

    def __init__(self, *read_replies, write_errors=()):
        self._reads = list(read_replies)
        self._write_errors = list(write_errors)
        self.reads = 0
        self.writes: list[str] = []
        self.replay_flags: list[bool] = []

    async def execute_read(self, lua):
        self.reads += 1
        reply = self._reads.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return list(reply)

    async def execute_write(self, lua, timeout=5.0, *, replay_on_disconnect=True):
        self.writes.append(lua)
        self.replay_flags.append(replay_on_disconnect)
        if self._write_errors:
            raise self._write_errors.pop(0)
        return ["OK:TURN_ENDED"]


def _gs(conn: _StubConnection) -> GameState:
    gs = GameState.__new__(GameState)
    gs.conn = conn
    return gs


def _reopened(reply) -> bool:
    return asyncio.run(_local_turn_reopened(_gs(_StubConnection(reply)), 121))


def _poll_all(watcher: _ReopenWatcher, conn: _StubConnection, turn=121) -> list[bool]:
    """Poll once per queued read reply; return what each poll reported.

    A disarmed watcher stops reading, so the poll count is fixed up front.
    """
    gs = _gs(conn)
    polls = len(conn._reads)

    async def run() -> list[bool]:
        return [await watcher.poll(gs, END_TURN_LUA, turn) for _ in range(polls)]

    return asyncio.run(run())


# --- the Lua query ----------------------------------------------------------


def test_query_reports_turn_and_active_local_player() -> None:
    lines, _ = run_lua(lq.build_local_turn_state_query(), GATHERING_STORM)
    assert lines[0] == "TURN_STATE|42|true"


def test_query_reports_inactive_when_local_player_is_missing() -> None:
    code = "Players[0] = nil\n" + lq.build_local_turn_state_query()
    lines, _ = run_lua(code, GATHERING_STORM)
    assert lines[0] == "TURN_STATE|42|false"


def test_query_reports_inactive_when_is_turn_active_fails() -> None:
    code = (
        "Players[0].IsTurnActive = function() error('no such method') end\n"
        + lq.build_local_turn_state_query()
    )
    lines, _ = run_lua(code, GATHERING_STORM)
    assert lines[0] == "TURN_STATE|42|false"


# --- _local_turn_reopened ---------------------------------------------------


def test_reopened_when_local_turn_active_in_same_turn() -> None:
    assert _reopened(ACTIVE) is True


def test_not_reopened_while_ai_still_takes_its_turn() -> None:
    assert _reopened(INACTIVE) is False


def test_not_reopened_once_the_turn_advanced() -> None:
    assert _reopened(["TURN_STATE|122|true"]) is False


def test_not_reopened_on_unexpected_output() -> None:
    assert _reopened([]) is False
    assert _reopened(["garbage"]) is False
    assert _reopened(["TURN_STATE|abc|true"]) is False


def test_not_reopened_when_the_query_fails() -> None:
    assert _reopened(LuaError("boom")) is False
    assert _reopened(ConnectionResetError("tuner gone")) is False


# --- _ReopenWatcher ---------------------------------------------------------


def test_unarmed_watcher_never_queries_or_sends() -> None:
    """A fresh end_turn call (no pending request) must never re-send."""
    conn = _StubConnection(ACTIVE, ACTIVE, ACTIVE)
    watcher = _ReopenWatcher(armed=False)
    gs = _gs(conn)
    for _ in range(3):
        assert asyncio.run(watcher.poll(gs, END_TURN_LUA, 121)) is False
    assert conn.reads == 0
    assert conn.writes == []


def test_resends_after_two_reopened_polls_in_a_row() -> None:
    conn = _StubConnection(ACTIVE, ACTIVE)
    assert _poll_all(_ReopenWatcher(armed=True), conn) == [False, True]
    assert conn.writes == [END_TURN_LUA]


def test_single_reopened_poll_does_not_resend() -> None:
    conn = _StubConnection(ACTIVE, INACTIVE, ACTIVE, INACTIVE)
    assert _poll_all(_ReopenWatcher(armed=True), conn) == [False] * 4
    assert conn.writes == []


def test_no_resend_while_original_request_in_flight() -> None:
    conn = _StubConnection(INACTIVE, INACTIVE, INACTIVE)
    assert _poll_all(_ReopenWatcher(armed=True), conn) == [False] * 3
    assert conn.writes == []


def test_resends_only_once() -> None:
    conn = _StubConnection(ACTIVE, ACTIVE, ACTIVE, ACTIVE, ACTIVE)
    watcher = _ReopenWatcher(armed=True)
    assert _poll_all(watcher, conn) == [False, True, False, False, False]
    assert conn.writes == [END_TURN_LUA]
    assert watcher.armed is False


def test_failed_resend_stays_armed_and_retries() -> None:
    conn = _StubConnection(
        ACTIVE, ACTIVE, ACTIVE, ACTIVE, write_errors=[LuaError("boom")]
    )
    assert _poll_all(_ReopenWatcher(armed=True), conn) == [False, False, False, True]
    assert conn.writes == [END_TURN_LUA, END_TURN_LUA]


def test_resend_does_not_replay_after_a_lost_connection() -> None:
    """The socket can fail after the game received the request (PR #54 review)."""
    conn = _StubConnection(ACTIVE, ACTIVE)
    _poll_all(_ReopenWatcher(armed=True), conn)
    assert conn.replay_flags == [False]


def test_request_that_reached_the_game_before_a_socket_error_is_not_resent() -> None:
    # The send raises, but the game got the request: the turn is no longer active.
    conn = _StubConnection(
        ACTIVE, ACTIVE, INACTIVE, INACTIVE, write_errors=[ConnectionResetError("gone")]
    )
    watcher = _ReopenWatcher(armed=True)
    assert _poll_all(watcher, conn) == [False] * 4
    assert conn.writes == [END_TURN_LUA]
    assert watcher.armed is True


def test_no_baseline_turn_means_no_resend() -> None:
    conn = _StubConnection(ACTIVE, ACTIVE)
    gs = _gs(conn)
    watcher = _ReopenWatcher(armed=True)
    for _ in range(2):
        assert asyncio.run(watcher.poll(gs, END_TURN_LUA, None)) is False
    assert conn.writes == []
