"""Tests for World Congress end-turn deadlock and the end_turn in-flight guard.

Two failure modes are covered:

1. World Congress screens left showing. The "hide the congress UI" Lua
   existed in four copies (two in end_turn, one in build_congress_submit, one
   in dismiss_popup's list); all four knew only WorldCongressIntro/Popup, and
   three hid them without dequeuing. They now share one routine that also
   covers WorldCongressBetweenTurns.

2. `_pending_end_turn` latches True when an end_turn call is aborted
   (killed task, client timeout, dropped connection). Every later call then
   refuses to send ACTION_ENDTURN and polls a request the game never
   received. The marker may be overridden only when the game is demonstrably
   waiting for the local player; its age alone is not enough.

A third section covers the guard on `advance_world_congress`: it clears the
session blocker, so it must not do that while the game is still waiting on
the local player's vote, and must still do it when that cannot be told.
"""

import asyncio
from unittest.mock import MagicMock

import pytest

from civ_mcp import end_turn, game_lifecycle
from civ_mcp.end_turn import STALE_PENDING_SECS, should_resend_end_turn
from civ_mcp.game_state import GameState
from civ_mcp.lua.congress import (
    WORLD_CONGRESS_CONTEXTS,
    build_congress_submit,
    build_congress_vote_owed_query,
    build_congress_votes_handled_query,
    build_register_wc_voter,
    build_world_congress_dismiss,
    congress_screens_close_lua,
    parse_congress_vote_owed,
    parse_world_congress_dismiss,
)
from civ_mcp.lua.notifications import BLOCKING_TOOL_MAP, parse_local_turn_state


class _ScriptedConn:
    """Replays queued InGame replies, then empty ones; records Lua sent.

    A queued exception is raised in place of a reply.
    """

    def __init__(self, replies: list[list[str] | Exception]):
        self._replies = list(replies)
        self.sent: list[str] = []
        self.lua_states: dict[int, str] = {}

    async def execute_write(self, lua: str) -> list[str]:
        self.sent.append(lua)
        reply = self._replies.pop(0) if self._replies else []
        if isinstance(reply, Exception):
            raise reply
        return reply


def _screen_block(name: str) -> str:
    """The part of the shared close fragment that handles one context."""
    blocks = [b for b in congress_screens_close_lua().split("do local c = ") if b]
    (block,) = [b for b in blocks if f'"/InGame/{name}"' in b]
    return block


# ---------------------------------------------------------------------------
# All World Congress screens must be hidden, everywhere
# ---------------------------------------------------------------------------


class TestCongressScreenCoverage:
    def test_context_list_matches_the_games_congress_contexts(self):
        """Gathering Storm's InGame.xml declares exactly these three World
        Congress LuaContexts. Results and proposals are stages of
        WorldCongressPopup; a lookup for them under /InGame returns nil."""
        assert set(WORLD_CONGRESS_CONTEXTS) == {
            "WorldCongressPopup",
            "WorldCongressIntro",
            "WorldCongressBetweenTurns",
        }

    def test_dismiss_query_hides_every_context(self):
        lua = build_world_congress_dismiss()
        for name in WORLD_CONGRESS_CONTEXTS:
            assert name in lua, f"{name} not hidden by dismiss query"

    def test_dismiss_query_dequeues_popup(self):
        """SetHide alone leaves the popup queued in UIManager."""
        assert "DequeuePopup" in build_world_congress_dismiss()

    def test_submit_query_hides_every_context(self):
        """build_congress_submit kept its own copy of the hide logic."""
        lua = build_congress_submit()
        for name in WORLD_CONGRESS_CONTEXTS:
            assert name in lua, f"{name} not hidden by submit query"

    def test_scoped_dismiss_filters_to_one_blocker_type(self):
        lua = build_world_congress_dismiss(
            only_type="ENDTURN_BLOCKING_WORLD_CONGRESS_LOOK"
        )
        assert "ENDTURN_BLOCKING_WORLD_CONGRESS_LOOK" in lua

    def test_unscoped_dismiss_matches_any_world_congress_blocker(self):
        lua = build_world_congress_dismiss()
        assert 'k:find("WORLD_CONGRESS")' in lua

    def test_emits_machine_readable_counts(self):
        assert "WC_DISMISSED|" in build_world_congress_dismiss()

    def test_dismiss_popup_covers_every_context(self):
        """dismiss_popup's Phase 1 list named only Popup/Intro."""
        conn = _ScriptedConn([["DISMISSED|WorldCongressBetweenTurns"]])
        result = asyncio.run(game_lifecycle.dismiss_popup(conn))
        phase1 = conn.sent[0]
        for name in WORLD_CONGRESS_CONTEXTS:
            assert phase1.count(f'"/InGame/{name}"') == 1, name
        assert "WorldCongressBetweenTurns" in result


class TestCongressScreenClosePaths:
    """Each screen is closed the way its own Lua closes it.

    WorldCongressPopup.ShowPopup pushes InputContext.Popup and only its own
    ClosePopup pops it; WorldCongressBetweenTurns.OnHide releases an engine
    event reference. Both handlers no-op once the context is hidden, so
    hiding the context from outside leaves that state behind.
    """

    def test_popup_closes_through_its_own_close_handler(self):
        assert "LuaEvents.DiplomacyActionView_HideCongress()" in _screen_block(
            "WorldCongressPopup"
        )

    def test_between_turns_closes_through_its_own_hide_handler(self):
        assert (
            "LuaEvents.WorldCongressPopup_HideWorldCongressBetweenTurns()"
            in _screen_block("WorldCongressBetweenTurns")
        )

    def test_intro_is_dequeued_without_reopening_the_popup(self):
        block = _screen_block("WorldCongressIntro")
        assert "UIManager:DequeuePopup(c)" in block
        assert "WorldCongressIntro_ShowWorldCongress" not in block

    def test_own_close_path_runs_before_the_direct_hide(self):
        for name in WORLD_CONGRESS_CONTEXTS:
            block = _screen_block(name)
            assert block.index("pcall(") < block.index("SetHide(true)"), name
            assert "if not c:IsHidden() then" in block, name

    def test_no_unpaired_input_context_pop(self):
        """Only WorldCongressPopup pushes an input context, and its own
        handler pops it. A PopContext here would unbalance the stack for the
        other two screens."""
        assert "PopContext" not in congress_screens_close_lua()
        conn = _ScriptedConn([[]])
        asyncio.run(game_lifecycle.dismiss_popup(conn))
        for name in WORLD_CONGRESS_CONTEXTS:
            start = conn.sent[0].index(f'"/InGame/{name}"')
            assert "PopContext" not in conn.sent[0][start : start + 200], name

    def test_every_builder_uses_the_shared_close_fragment(self):
        fragment = congress_screens_close_lua()
        assert fragment in build_world_congress_dismiss()
        assert fragment in build_world_congress_dismiss(
            only_type="ENDTURN_BLOCKING_WORLD_CONGRESS_LOOK"
        )
        assert fragment in build_congress_submit()

    def test_submit_closes_screens_before_submitting(self):
        lua = build_congress_submit()
        assert lua.index("WorldCongressPopup") < lua.index("WORLD_CONGRESS_SUBMIT_TURN")
        assert lua.index("WORLD_CONGRESS_SUBMIT_TURN") < lua.index("ACTION_ENDTURN")

    def test_report_mode_names_each_screen(self):
        lua = congress_screens_close_lua(report=True)
        for name in WORLD_CONGRESS_CONTEXTS:
            assert f'print("DISMISSED|{name}")' in lua
        assert "DISMISSED|" not in congress_screens_close_lua()


class TestParseDismiss:
    def test_parses_counts(self):
        assert parse_world_congress_dismiss(["WC_DISMISSED|2|3"]) == (2, 3)

    def test_missing_line_returns_zeros(self):
        assert parse_world_congress_dismiss(["something else"]) == (0, 0)

    def test_malformed_line_returns_zeros(self):
        assert parse_world_congress_dismiss(["WC_DISMISSED|x|y"]) == (0, 0)


# ---------------------------------------------------------------------------
# The agent must be told the remedy exists
# ---------------------------------------------------------------------------


class TestBlockerHint:
    def test_session_blocker_mentions_advance_tool(self):
        """The session blocker is deliberately never auto-resolved, so the
        hint is the only way an agent learns advance_world_congress exists.
        Without it the agent just calls end_turn() again and loops."""
        hint = BLOCKING_TOOL_MAP["ENDTURN_BLOCKING_WORLD_CONGRESS_SESSION"]
        assert "queue_wc_votes" in hint
        assert "advance_world_congress" in hint


# ---------------------------------------------------------------------------
# advance_world_congress must not skip a vote the game is waiting for
# ---------------------------------------------------------------------------

_SUBMIT = "PlayerOperations.WORLD_CONGRESS_SUBMIT_TURN"
_MARK_SUBMITTED = "__civmcp_wc_submitted_turn = Game.GetCurrentGameTurn()"
_STATE_CHANGING = (
    "NotificationManager.Dismiss",
    "RequestPlayerOperation",
    "RequestAction",
    "SetHide",
    "DequeuePopup",
    "LuaEvents",
    "Events.",
)


def _advance(replies: list[list[str] | Exception]) -> tuple[str, _ScriptedConn]:
    conn = _ScriptedConn(replies)
    return asyncio.run(game_lifecycle.advance_world_congress(conn)), conn


class TestAdvanceRefusesWhileVoteOwed:
    def test_vote_owed_is_refused_and_nothing_is_dismissed(self):
        result, conn = _advance([["WC_VOTE|OWED|2"], ["WC_DISMISSED|1|1"]])
        assert result.startswith("Cannot advance World Congress")
        assert "2 resolution(s)" in result
        assert "Nothing was dismissed" in result
        assert conn.sent == [build_congress_vote_owed_query()]

    def test_refusal_names_the_tools_that_cast_the_vote(self):
        result, _ = _advance([["WC_VOTE|OWED|1"]])
        assert result.index("get_world_congress()") < result.index("queue_wc_votes(")
        assert result.index("queue_wc_votes(") < result.index("end_turn()")

    def test_probe_changes_no_game_state(self):
        """The refusal path sends this and nothing else."""
        probe = build_congress_vote_owed_query()
        for fragment in _STATE_CHANGING:
            assert fragment not in probe, fragment
        assert "__civmcp_wc_submitted_turn ==" in probe
        assert _MARK_SUBMITTED not in probe

    @pytest.mark.parametrize(
        "detail",
        ["votes submitted", "no resolutions", "turn not active", "not in session"],
    )
    def test_no_vote_owed_proceeds(self, detail):
        result, conn = _advance([[f"WC_VOTE|CLEAR|{detail}"], ["WC_DISMISSED|1|2"]])
        assert result.startswith("World Congress advanced")
        assert conn.sent == [
            build_congress_vote_owed_query(),
            build_world_congress_dismiss(),
        ]

    @pytest.mark.parametrize(
        "probe_reply",
        [
            ["WC_VOTE|UNKNOWN|probe failed"],
            ["WC_VOTE|UNKNOWN|vote cast failed"],
            [],
            ["ERR:something went wrong"],
            ["WC_VOTE"],
            ["WC_VOTE|OWED"],
            ["WC_VOTE|OWED|"],
            ["WC_VOTE|OWED|0"],
            ["WC_VOTE|OWED|two"],
            ["WC_VOTE|MAYBE|2"],
            RuntimeError("timeout"),
        ],
    )
    def test_unreadable_state_proceeds(self, probe_reply):
        """Refusing on an unreadable state would wedge the turn for good:
        the session blocker is never auto-resolved anywhere else."""
        result, conn = _advance([probe_reply, ["WC_DISMISSED|1|0"]])
        assert result.startswith("World Congress advanced")
        assert conn.sent[1] == build_world_congress_dismiss()

    def test_dismissal_query_is_unchanged_by_the_guard(self):
        """end_turn sends the same dismissal for the blockers it resolves
        itself, and must not start refusing."""
        assert "WC_VOTE" not in build_world_congress_dismiss()
        assert "WC_VOTE" not in build_world_congress_dismiss(
            only_type="ENDTURN_BLOCKING_WORLD_CONGRESS_LOOK"
        )


class TestVoteOwedProbe:
    """The probe reads what WorldCongressPopup.lua itself goes by."""

    def test_refuses_only_in_the_regular_sessions_voting_stage(self):
        """CheckShouldOpen() opens the vote on TURNSEG_WORLDCONGRESS_1. A
        special session (stage 2) carries only discussion proposals, which
        no tool can vote on, so a refusal there could never be satisfied."""
        probe = build_congress_vote_owed_query()
        assert 'DB.MakeHash("TURNSEG_WORLDCONGRESS_1")' in probe
        assert "TURNSEG_WORLDCONGRESS_2" not in probe

    def test_requires_the_game_to_be_waiting_on_the_local_player(self):
        probe = build_congress_vote_owed_query()
        assert "wc:IsInSession()" in probe
        assert "Players[me]:IsTurnActive()" in probe
        assert "EndTurnBlockingTypes.ENDTURN_BLOCKING_WORLD_CONGRESS_SESSION" in probe
        assert "IsDismissed()" in probe

    def test_counts_resolutions_the_way_the_popup_does(self):
        """PopulateResolutions() skips the non-numeric "Stage" key; with no
        resolution left the popup submits by itself."""
        probe = build_congress_vote_owed_query()
        assert "wc:GetResolutions(me)" in probe
        assert 'type(i) == "number"' in probe

    def test_every_check_precedes_the_owed_verdict(self):
        probe = build_congress_vote_owed_query()
        owed = probe.index('"OWED|"')
        for check in (
            "TURNSEG_WORLDCONGRESS_1",
            "IsInSession()",
            "IsTurnActive()",
            "__civmcp_wc_submitted_turn ==",
            "__civmcp_wc_cast_failed_turn ==",
            "GetEndTurnBlocking()",
            "GetResolutions(me)",
        ):
            assert probe.index(check) < owed, check

    def test_a_failing_api_call_reports_unknown(self):
        probe = build_congress_vote_owed_query()
        assert "pcall(probe)" in probe
        assert '"UNKNOWN|probe failed"' in probe


class TestParseVoteOwed:
    def test_owed(self):
        assert parse_congress_vote_owed(["WC_VOTE|OWED|3"]) == ("OWED", "3")

    def test_clear(self):
        assert parse_congress_vote_owed(["noise", "WC_VOTE|CLEAR|no resolutions"]) == (
            "CLEAR",
            "no resolutions",
        )

    def test_unknown(self):
        assert parse_congress_vote_owed(["WC_VOTE|UNKNOWN|probe failed"]) == (
            "UNKNOWN",
            "probe failed",
        )

    @pytest.mark.parametrize(
        "lines",
        [[], ["WC_VOTE"], ["WC_VOTE|OWED"], ["WC_VOTE|OWED|0"], ["WC_VOTE|OWED|-1"]],
    )
    def test_anything_else_is_unknown_never_owed(self, lines):
        assert parse_congress_vote_owed(lines)[0] == "UNKNOWN"


class TestSubmittedVotesAreRemembered:
    """The game's own "already submitted" flag is file-local to
    WorldCongressPopup.lua and only its Accept button sets it, so a submit
    sent from here is recorded here."""

    def test_vote_handler_marks_every_submit(self):
        lua = build_register_wc_voter([{"hash": 1, "option": 1, "target": 0}])
        assert lua.count(_SUBMIT) == 2
        for chunk in lua.split(_SUBMIT)[1:]:
            assert chunk.split("\n")[1].strip() == _MARK_SUBMITTED

    def test_submit_query_marks_the_submit(self):
        lua = build_congress_submit()
        assert lua.index(_SUBMIT) < lua.index(_MARK_SUBMITTED)
        assert lua.index(_MARK_SUBMITTED) < lua.index("ACTION_ENDTURN")

    def test_submit_query_marks_only_a_submit_sent_in_the_voting_stage(self):
        """end_turn's loop breaker can send this before the session opens.
        Recording that would report the coming session as already voted."""
        lua = build_congress_submit()
        guarded = lua[lua.index(_SUBMIT) : lua.index(_MARK_SUBMITTED)]
        assert "wc:IsInSession()" in guarded
        assert 'DB.MakeHash("TURNSEG_WORLDCONGRESS_1")' in guarded
        assert lua.count(_MARK_SUBMITTED) == 1

    def test_end_turn_gate_accepts_submitted_votes(self):
        """A session voted on directly leaves no handler registered; without
        this the gate would ask for votes that are already in."""
        lua = build_congress_votes_handled_query()
        assert "__civmcp_wc_handler" in lua
        assert "__civmcp_wc_submitted_turn == Game.GetCurrentGameTurn()" in lua
        assert '"HANDLER_SET"' in lua and '"NO_HANDLER"' in lua


class TestQueueVotesDuringSession:
    """Events.WorldCongressStage1 has already fired once the session is in
    its voting stage. A handler registered then would never run, the vote
    would stay owed, and the refusal above could not be cleared."""

    def _tail(self) -> str:
        lua = build_register_wc_voter([{"hash": 1, "option": 1, "target": 0}])
        return lua[lua.index("local voting, submitted") :]

    def test_detects_the_voting_stage(self):
        tail = self._tail()
        assert 'DB.MakeHash("TURNSEG_WORLDCONGRESS_1")' in tail
        assert "wc:IsInSession()" in tail
        assert "IsTurnActive()" in tail

    def test_casts_immediately_instead_of_registering(self):
        tail = self._tail()
        cast = tail.index("pcall(handler)")
        register = tail.index("Events.WorldCongressStage1.Add(handler)")
        assert tail.index("elseif voting then") < cast < tail.index("\nelse\n")
        assert tail.index("\nelse\n") < register
        assert tail.count("Events.WorldCongressStage1.Add(handler)") == 1
        assert "OK:WC_VOTES_CAST" in tail

    def test_does_not_vote_twice_in_one_session(self):
        tail = self._tail()
        again = tail.index("if voting and submitted then")
        assert (
            again
            < tail.index("ERR:WC_ALREADY_SUBMITTED")
            < tail.index("elseif voting then")
        )

    def test_failed_cast_leaves_the_state_unknown(self):
        """A vote the tools could not cast must not turn into a refusal that
        can never be cleared."""
        tail = self._tail()
        failed = tail.index("__civmcp_wc_cast_failed_turn = Game.GetCurrentGameTurn()")
        assert tail.index("pcall(handler)") < failed < tail.index("ERR:WC_VOTE_FAILED")
        assert '"UNKNOWN|vote cast failed"' in build_congress_vote_owed_query()

    def test_registers_as_before_outside_a_session(self):
        assert 'print("OK:WC_VOTER_REGISTERED")' in self._tail()


# ---------------------------------------------------------------------------
# end_turn in-flight guard
# ---------------------------------------------------------------------------


def _decide(**overrides) -> tuple[bool, str]:
    """should_resend_end_turn for a request sent on turn 100 at t=1000."""
    args = {
        "pending": True,
        "pending_from": 100,
        "pending_at": 1000.0,
        "current_turn": 100,
        "local_turn_active": True,
        "now": 1000.0 + STALE_PENDING_SECS + 1,
        **overrides,
    }
    return should_resend_end_turn(**args)


class TestShouldResendEndTurn:
    def test_sends_when_nothing_pending(self):
        resend, _ = _decide(pending=False, pending_from=None, pending_at=0.0)
        assert resend is True

    def test_suppresses_genuine_in_flight_request(self):
        """Double-sending ACTION_ENDTURN makes turns skip (412 -> 415)."""
        resend, reason = _decide(now=1002.0)
        assert resend is False
        assert "flight" in reason.lower()

    def test_fresh_request_is_not_resent_while_turn_still_reads_active(self):
        """ACTION_ENDTURN is asynchronous: just after the send the local
        player's turn can still read as active."""
        resend, _ = _decide(local_turn_active=True, now=1000.5)
        assert resend is False

    def test_resends_when_stale_and_game_is_waiting_for_the_player(self):
        """The aborted-call case: marker stuck, turn never moved, and the
        game is sitting on the local player's turn."""
        resend, reason = _decide()
        assert resend is True
        assert "stale" in reason.lower()

    def test_stale_marker_is_not_resent_while_ai_is_still_processing(self):
        """Age alone is not evidence the request was lost: late-game AI turns
        run for minutes with the turn number unchanged."""
        for elapsed in (STALE_PENDING_SECS + 1, 90.0, 300.0, 550.0):
            resend, reason = _decide(local_turn_active=False, now=1000.0 + elapsed)
            assert resend is False, f"re-sent after {elapsed}s of AI processing"
            assert "not active" in reason

    def test_mid_turn_diplomacy_reentry_does_not_resend(self):
        """end_turn returns "Turn paused" no earlier than 45s after the send
        and leaves the marker set on purpose. The follow-up call must poll
        the original request, not send a second one."""
        resend, _ = _decide(local_turn_active=False, now=1000.0 + 45.0 + 30.0)
        assert resend is False

    def test_unknown_turn_state_does_not_resend(self):
        """A failed probe means the game is busy or unreachable."""
        resend, reason = _decide(local_turn_active=None)
        assert resend is False
        assert "unknown" in reason

    def test_does_not_resend_once_turn_has_advanced(self):
        """The request completed. Sending another would end the new turn
        before the agent has played it -- the turn-skip the marker prevents.
        The caller reports the advance instead."""
        for active in (True, False, None):
            resend, reason = _decide(current_turn=101, local_turn_active=active)
            assert resend is False
            assert "completed" in reason.lower()

    def test_advanced_turn_is_not_resent_however_old_the_marker(self):
        resend, _ = _decide(current_turn=103, now=1000.0 + 3600.0)
        assert resend is False

    def test_unknown_baseline_does_not_wedge_forever(self):
        resend, _ = _decide(pending_from=None, pending_at=0.0, current_turn=None)
        assert resend is True

    def test_turn_behind_baseline_recovers_when_game_is_waiting(self):
        """An earlier save was loaded under a stale marker."""
        resend, _ = _decide(current_turn=97)
        assert resend is True


class TestParseLocalTurnState:
    def test_active(self):
        assert parse_local_turn_state(["TURN_STATE|137|1"]) == (137, True)

    def test_not_active(self):
        assert parse_local_turn_state(["TURN_STATE|137|0"]) == (137, False)

    def test_unknown_activity(self):
        assert parse_local_turn_state(["TURN_STATE|137|?"]) == (137, None)

    def test_missing_line(self):
        assert parse_local_turn_state(["ERR:something"]) == (None, None)

    def test_malformed_line(self):
        assert parse_local_turn_state(["TURN_STATE|nil|1"]) == (None, True)
        assert parse_local_turn_state(["TURN_STATE|137"]) == (None, None)


class _TurnStateConn:
    """Answers the local-turn-state query; records every Lua chunk sent."""

    def __init__(self, reply: list[str] | Exception):
        self.reply = reply
        self.sent: list[str] = []

    async def execute_write(self, lua: str) -> list[str]:
        self.sent.append(lua)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class TestResolveEndTurnSend:
    """The guard as wired into end_turn: probe the game, then decide."""

    NOW = 5000.0

    def _run(self, monkeypatch, reply, *, age: float | None, turn_before=100):
        monkeypatch.setattr(end_turn.time, "monotonic", lambda: self.NOW)
        conn = _TurnStateConn(reply)
        gs = GameState(conn)
        if age is not None:
            gs.mark_pending_end_turn(100, self.NOW - age)
        result = asyncio.run(end_turn._resolve_end_turn_send(gs, turn_before))
        return result, gs, conn

    def test_no_marker_sends_without_probing(self, monkeypatch):
        result, _, conn = self._run(monkeypatch, ["TURN_STATE|100|1"], age=None)
        assert result == (True, 100)
        assert conn.sent == []

    def test_ai_still_processing_keeps_marker_and_polls(self, monkeypatch):
        result, gs, _ = self._run(monkeypatch, ["TURN_STATE|100|0"], age=180.0)
        assert result == (False, 100)
        assert gs._pending_end_turn is True
        assert gs._pending_end_turn_at == self.NOW - 180.0

    def test_stale_and_waiting_clears_marker_and_sends(self, monkeypatch):
        result, gs, _ = self._run(monkeypatch, ["TURN_STATE|100|1"], age=180.0)
        assert result == (True, 100)
        assert gs._pending_end_turn is False

    def test_advanced_turn_polls_from_the_original_baseline(self, monkeypatch):
        """turn_before here is the cached snapshot's turn; the game's own
        turn number decides."""
        result, gs, _ = self._run(monkeypatch, ["TURN_STATE|101|1"], age=180.0)
        assert result == (False, 100)
        assert gs._pending_end_turn is True

    def test_failed_probe_does_not_send(self, monkeypatch):
        result, gs, _ = self._run(monkeypatch, RuntimeError("timeout"), age=180.0)
        assert result == (False, 100)
        assert gs._pending_end_turn is True

    def test_resend_uses_the_live_turn_as_baseline(self, monkeypatch):
        result, _, _ = self._run(
            monkeypatch, ["TURN_STATE|97|1"], age=180.0, turn_before=100
        )
        assert result == (True, 97)

    def test_post_timeout_resend_is_skipped_only_when_turn_is_known_inactive(self):
        """After the poll times out, a dismissed popup triggers a re-send.
        dismiss_popup now also closes the between-turns screen, which is up
        while the AI processes; that must not turn into a second request."""
        for reply, expected in (
            (["TURN_STATE|100|0"], True),
            (["TURN_STATE|100|1"], False),
            (["TURN_STATE|100|?"], False),
            (RuntimeError("timeout"), False),
        ):
            gs = GameState(_TurnStateConn(reply))
            assert asyncio.run(end_turn._local_turn_inactive(gs)) is expected

    def test_probe_asks_the_game_for_turn_activity(self, monkeypatch):
        _, _, conn = self._run(monkeypatch, ["TURN_STATE|100|0"], age=180.0)
        assert len(conn.sent) == 1
        assert "IsTurnActive" in conn.sent[0]
        assert "ACTION_ENDTURN" not in conn.sent[0]


# ---------------------------------------------------------------------------
# GameState pending-flag invariant
# ---------------------------------------------------------------------------


class TestPendingFlagInvariant:
    def _gs(self) -> GameState:
        return GameState(MagicMock())

    def test_declared_wc_blocker_fields(self):
        """server.py reads these; they were only ever set dynamically."""
        gs = self._gs()
        assert gs._wc_blocker_turn == -1
        assert gs._wc_blocker_count == 0

    def test_mark_sets_all_three_fields_together(self):
        gs = self._gs()
        gs.mark_pending_end_turn(turn=137, now=1234.0)
        assert gs._pending_end_turn is True
        assert gs._pending_end_turn_from == 137
        assert gs._pending_end_turn_at == 1234.0

    def test_clear_resets_all_three_fields_together(self):
        """The timestamp used to be left behind on every clear path. Harmless
        today only because one call site sets it; a second would inherit a
        stale timestamp and mis-classify a fresh request as stale."""
        gs = self._gs()
        gs.mark_pending_end_turn(turn=137, now=1234.0)
        gs.clear_pending_end_turn()
        assert gs._pending_end_turn is False
        assert gs._pending_end_turn_from is None
        assert gs._pending_end_turn_at == 0.0
