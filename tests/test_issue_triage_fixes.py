"""Obsolete policies (#51), the tutorial advisor popup (#52) and the
set_policies warning when a diplomacy screen is open (#53)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from civ_mcp import end_turn, game_lifecycle
from civ_mcp import lua as lq
from civ_mcp.game_state import GameState


def run(coro):
    return asyncio.run(coro)


class TestObsoletePolicies:
    def test_query_skips_obsolete_policies(self):
        lua = lq.build_policies_query()
        assert "IsPolicyObsolete(policy.Index)" in lua
        assert "IsPolicyUnlocked(policy.Index) and not obsolete" in lua

    def test_query_tolerates_a_missing_api(self):
        assert "pCulture.IsPolicyObsolete ~= nil" in lq.build_policies_query()

    def test_set_policies_refuses_an_obsolete_policy_before_unlocking(self):
        lua = lq.build_set_policies({0: "POLICY_AGOGE"})
        assert "ERR:POLICY_OBSOLETE|POLICY_AGOGE" in lua
        assert lua.index("ERR:POLICY_OBSOLETE") < lua.index("UNLOCK_POLICIES")

    def test_clearing_a_slot_has_no_obsolete_check(self):
        assert "POLICY_OBSOLETE" not in lq.build_set_policies({0: "NONE"})


class FakeConn:
    def __init__(self, states, replies):
        self.lua_states = states
        self.replies = replies
        self.calls = []

    async def execute_in_state(self, idx, code, timeout=5.0):
        self.calls.append((idx, code))
        reply = self.replies.get(idx, [])
        if isinstance(reply, Exception):
            raise reply
        return reply


class TestAdvisorPopup:
    def test_presses_ok_in_the_advisor_state(self):
        conn = FakeConn({3: "InGame", 41: "AdvisorPopup"}, {41: ["DISMISSED"]})
        assert run(game_lifecycle.dismiss_advisor_popup(conn)) is True
        assert [i for i, _ in conn.calls] == [41]
        assert "TutorialContinue" in conn.calls[0][1]

    def test_hidden_popup_is_left_alone(self):
        conn = FakeConn({41: "AdvisorPopup"}, {41: []})
        assert run(game_lifecycle.dismiss_advisor_popup(conn)) is False

    def test_no_advisor_state_sends_nothing(self):
        conn = FakeConn({3: "InGame", 9: "WonderBuiltPopup"}, {})
        assert run(game_lifecycle.dismiss_advisor_popup(conn)) is False
        assert conn.calls == []

    def test_a_failed_call_is_not_an_error(self):
        conn = FakeConn({41: "AdvisorPopup"}, {41: TimeoutError()})
        assert run(game_lifecycle.dismiss_advisor_popup(conn)) is False


def _state(current_policy, sessions):
    gs = GameState.__new__(GameState)
    gs.conn = SimpleNamespace(
        execute_write=AsyncMock(return_value=["OK:POLICIES_SET|Policies updated."])
    )
    slot = SimpleNamespace(slot_index=0, current_policy=current_policy)
    gs.get_policies = AsyncMock(return_value=SimpleNamespace(slots=[slot]))
    gs.get_diplomacy_sessions = AsyncMock(return_value=sessions)
    return gs


class TestSetPoliciesWarning:
    def test_names_the_open_diplomacy_screen(self):
        session = SimpleNamespace(
            other_player_id=4, other_leader_name="Cleopatra", other_civ_name="Egypt"
        )
        result = run(_state(None, [session]).set_policies({0: "POLICY_AGOGE"}))
        assert "WARN:SILENT_FAILURE" in result
        assert "Cleopatra of Egypt (player 4)" in result
        assert "respond_to_diplomacy" in result

    def test_keeps_the_general_advice_when_no_screen_is_open(self):
        result = run(_state(None, []).set_policies({0: "POLICY_AGOGE"}))
        assert "Try a different policy" in result

    def test_no_warning_and_no_session_query_on_success(self):
        gs = _state("POLICY_AGOGE", [])
        result = run(gs.set_policies({0: "POLICY_AGOGE"}))
        assert "WARN" not in result
        gs.get_diplomacy_sessions.assert_not_called()

    def test_a_failed_session_query_does_not_hide_the_warning(self):
        gs = _state(None, [])
        gs.get_diplomacy_sessions = AsyncMock(side_effect=RuntimeError("tuner"))
        assert "Try a different policy" in run(gs.set_policies({0: "POLICY_AGOGE"}))


class TestResendAfterDismissal:
    def test_advisor_alone_does_not_resend_end_turn(self):
        assert not end_turn._dismissal_needs_resend("Dismissed: AdvisorPopup")
        assert not end_turn._dismissal_needs_resend(
            "Dismissed: AdvisorPopup. Also: diplomacy session active — use respond_to_diplomacy."
        )
        assert not end_turn._dismissal_needs_resend(
            "Dismissed: AdvisorPopup (incoming trade deal pending — use get_pending_trades)"
        )

    def test_other_popups_still_resend(self):
        assert end_turn._dismissal_needs_resend("Dismissed: WonderBuiltPopup")
        assert end_turn._dismissal_needs_resend(
            "Dismissed: BoostUnlockedPopup, AdvisorPopup"
        )
