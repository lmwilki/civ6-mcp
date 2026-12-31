"""Tests for city-state war, peace and levy.

City-states take plain player operations (the ones the game's City-States
screen sends), not diplomacy sessions. These tests cover the Lua builders,
the parsers, the narration and the game_state routing with a scripted
connection. Nothing here talks to a game.
"""

import asyncio

import pytest

from civ_mcp import narrate as nr
from civ_mcp.game_state import GameState
from civ_mcp.lua import SENTINEL
from civ_mcp.lua.governance import (
    build_city_state_op,
    build_city_state_status,
    build_city_states_query,
    parse_city_state_status,
    parse_city_states_response,
)

# ---------------------------------------------------------------------------
# Lua builders
# ---------------------------------------------------------------------------


class TestCityStateOpBuilder:
    @pytest.mark.parametrize("op", ["KIND", "LEVY", "WAR", "PEACE"])
    def test_placeholders_are_filled(self, op):
        lua = build_city_state_op(4, op)
        assert "local target = 4\n" in lua
        assert f'local op = "{op}"\n' in lua
        for leftover in ("{TARGET}", "{OP}", "{SENTINEL}", "{{", "}}"):
            assert leftover not in lua
        assert lua.rstrip().endswith(f'print("{SENTINEL}")')
        assert lua.count(SENTINEL) == 1

    def test_unknown_op_is_rejected(self):
        with pytest.raises(ValueError):
            build_city_state_op(4, "RAZE")

    def test_player_id_is_coerced_to_int(self):
        with pytest.raises(ValueError):
            build_city_state_op("4; os.exit()", "KIND")  # type: ignore[arg-type]

    def test_uses_the_operations_the_game_ui_sends(self):
        lua = build_city_state_op(4, "LEVY")
        # CityStates.lua OnLevyMilitary: PARAM_PLAYER_ONE = the city-state
        assert "params[PlayerOperations.PARAM_PLAYER_ONE] = target" in lua
        assert (
            "UI.RequestPlayerOperation(me, PlayerOperations.LEVY_MILITARY, params)"
            in lua
        )
        # DeclareWarPopup.lua DeclareWar / CityStates.lua OnChangeWarPeaceStatus:
        # PARAM_PLAYER_ONE = us, PARAM_PLAYER_TWO = the city-state
        assert "params[PlayerOperations.PARAM_PLAYER_ONE] = me" in lua
        assert "params[PlayerOperations.PARAM_PLAYER_TWO] = target" in lua
        assert (
            "UI.RequestPlayerOperation(me, PlayerOperations.DIPLOMACY_DECLARE_WAR, params)"
            in lua
        )
        assert (
            "UI.RequestPlayerOperation(me, PlayerOperations.DIPLOMACY_MAKE_PEACE, params)"
            in lua
        )
        assert "local params = {}" in lua
        # No diplomacy session for city-states.
        assert "RequestSession" not in lua

    def test_gates_match_the_game_ui(self):
        lua = build_city_state_op(4, "WAR")
        assert "pInfluence:CanLevyMilitary(target)" in lua
        assert "pDiplo:CanDeclareWarOn(target)" in lua
        assert "pDiplo:CanMakePeaceWith(target)" in lua
        # The request must come after its gate.
        assert lua.index("CanLevyMilitary(target)") < lua.index(
            "PlayerOperations.LEVY_MILITARY"
        )
        assert lua.index("CanDeclareWarOn(target)") < lua.index(
            "PlayerOperations.DIPLOMACY_DECLARE_WAR"
        )
        assert lua.index("CanMakePeaceWith(target)") < lua.index(
            "PlayerOperations.DIPLOMACY_MAKE_PEACE"
        )

    def test_free_cities_and_barbarians_are_not_city_states(self):
        assert "target >= 62" in build_city_state_op(62, "KIND")


class TestCityStateStatusBuilder:
    def test_placeholders_are_filled(self):
        lua = build_city_state_status(7)
        assert "local target = 7\n" in lua
        assert "{TARGET}" not in lua and "{SENTINEL}" not in lua
        assert lua.rstrip().endswith(f'print("{SENTINEL}")')
        assert '"CSSTATE|"' in lua and '"LEVIED|"' in lua


class TestCityStatesQuery:
    def test_query_reads_war_and_levy_state(self):
        lua = build_city_states_query()
        for call in (
            "pDiplo:IsAtWarWith(i)",
            "pDiplo:CanDeclareWarOn(i)",
            "pDiplo:CanMakePeaceWith(i)",
            "pInfluence:CanLevyMilitary(i)",
            "pInfluence:GetLevyMilitaryCost(i)",
            "csInfluence:GetLevyTurnLimit()",
            "csInfluence:GetLevyTurnCounter()",
        ):
            assert call in lua
        assert "{SENTINEL}" not in lua

    def test_free_cities_are_not_listed(self):
        # Player 62 (Free Cities) is a non-major that is not a city-state;
        # the op classifier rejects it, so the listing must not offer it.
        lua = build_city_states_query()
        assert "for i = 0, 61 do" in lua
        assert "for i = 0, 62 do" not in lua


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------


class TestParseCityStates:
    def test_war_and_levy_fields(self):
        status = parse_city_states_response(
            [
                "TOKENS|2",
                # at war, peace possible
                "CS|3|Cardiff|Industrial|0|-1|None|0|1|0|1|0|76|30|-1",
                # suzerain, levy available for 45 gold / 30 turns
                "CS|4|Nalanda|Scientific|4|1|Sumeria|1|0|1|1|1|45|30|-1",
                # levy running, 12 turns left; floats as Lua may print them
                "CS|5|Geneva|Scientific|6|1|Sumeria|0|0|1|1|0|45.0|30.0|12.0",
            ]
        )
        assert status.tokens_available == 2
        cardiff, nalanda, geneva = status.city_states
        assert cardiff.at_war and cardiff.can_make_peace
        assert not cardiff.can_levy
        assert not nalanda.at_war and nalanda.can_declare_war
        assert nalanda.can_levy
        assert (nalanda.levy_cost, nalanda.levy_turn_limit) == (45, 30)
        assert nalanda.levy_turns_left == -1
        assert geneva.levy_turns_left == 12 and geneva.levy_cost == 45

    def test_unknown_can_declare_war_makes_no_claim(self):
        status = parse_city_states_response(
            ["TOKENS|0", "CS|3|Cardiff|Industrial|0|-1|None|0|0|?|1|0|76|30|-1"]
        )
        assert status.city_states[0].can_declare_war is True

    def test_line_without_the_new_fields_still_parses(self):
        status = parse_city_states_response(["TOKENS|0", "CS|6|Old|Trade|1|-1|None|0"])
        cs = status.city_states[0]
        assert cs.name == "Old" and not cs.at_war and not cs.can_levy
        assert (cs.levy_cost, cs.levy_turn_limit, cs.levy_turns_left) == (-1, -1, -1)
        assert "Old (Trade) — 1 envoys [player 6]" in nr.narrate_city_states(status)


class TestParseCityStateStatus:
    def test_state_and_levied_units(self):
        status = parse_city_state_status(
            [
                "CSSTATE|0|0|30|124",
                "LEVIED|2293782|UNIT_ARCHER|16|10",
                "LEVIED|bad|UNIT_WARRIOR|1|2",
            ]
        )
        assert status is not None and not status.at_war
        assert (status.levy_turn_counter, status.levy_turn_limit) == (0, 30)
        assert status.gold == 124
        assert status.levied_units == [(2293782, "UNIT_ARCHER", 16, 10)]

    def test_at_war(self):
        status = parse_city_state_status(["CSSTATE|1|-1|30|80"])
        assert status is not None and status.at_war
        assert status.levy_turn_counter == -1

    def test_no_state_line(self):
        assert parse_city_state_status([]) is None
        assert parse_city_state_status(["ERR:CITY_STATE_STATUS_FAILED|boom"]) is None


# ---------------------------------------------------------------------------
# Narration
# ---------------------------------------------------------------------------


class TestNarrateCityStates:
    def test_shows_war_peace_and_levy(self):
        status = parse_city_states_response(
            [
                "TOKENS|0",
                "CS|3|Cardiff|Industrial|0|-1|None|0|1|0|1|0|76|30|-1",
                "CS|4|Nalanda|Scientific|4|1|Sumeria|0|0|1|1|1|45|30|-1",
                "CS|5|Geneva|Scientific|6|1|Sumeria|0|0|1|1|0|45|30|12",
                "CS|6|Kabul|Militaristic|0|-1|None|0|1|0|0|0|60|30|-1",
                "CS|7|Zanzibar|Trade|1|-1|None|0|0|0|1|0|60|30|-1",
            ]
        )
        text = nr.narrate_city_states(status)
        assert (
            "Cardiff (Industrial) — 0 envoys [AT WAR — can make peace] [player 3]"
            in text
        )
        assert "[can levy military: 45 gold for 30 turns] [player 4]" in text
        assert "[military levied, 12 turns left] [player 5]" in text
        assert "[AT WAR — peace not yet possible] [player 6]" in text
        assert "[war cannot be declared now] [player 7]" in text
        assert 'send_diplomatic_action(player_id, "LEVY_MILITARY")' in text
        assert "propose_peace(player_id)" in text

    def test_no_hints_when_nothing_is_possible(self):
        status = parse_city_states_response(
            ["TOKENS|0", "CS|4|Nalanda|Scientific|1|-1|None|0|0|1|1|0|45|30|-1"]
        )
        text = nr.narrate_city_states(status)
        assert "Nalanda (Scientific) — 1 envoys [player 4]" in text
        assert "LEVY_MILITARY" not in text and "propose_peace" not in text


# ---------------------------------------------------------------------------
# game_state routing (scripted connection)
# ---------------------------------------------------------------------------


class _Conn:
    """Answers execute_write from a queue of line lists and records the Lua."""

    def __init__(self, *scripts):
        self.scripts = [list(s) for s in scripts]
        self.calls: list[str] = []

    async def execute_write(self, lua, *args, **kwargs):
        self.calls.append(lua)
        return self.scripts.pop(0) if self.scripts else []


@pytest.fixture
def gs_for(monkeypatch):
    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    def _make(conn) -> GameState:
        gs = GameState.__new__(GameState)
        gs.conn = conn
        return gs

    return _make


class TestCityStateWar:
    def test_war_uses_operation_and_confirms(self, gs_for):
        conn = _Conn(
            ["KIND|CITY_STATE|Cardiff"],
            ["OK:WAR_REQUESTED|Cardiff"],
            ["CSSTATE|0|-1|30|124"],  # not landed yet
            ["CSSTATE|1|-1|30|124"],
        )
        result = asyncio.run(
            gs_for(conn).send_diplomatic_action(3, "declare_surprise_war")
        )
        assert result.startswith(
            "WAR_DECLARED|DECLARE_SURPRISE_WAR on the city-state Cardiff"
        )
        assert len(conn.calls) == 4
        assert 'local op = "WAR"' in conn.calls[1]
        assert "RequestSession" not in "".join(conn.calls)

    def test_refusal_is_passed_on_without_polling(self, gs_for):
        conn = _Conn(
            ["KIND|CITY_STATE|Cardiff"],
            [
                "ERR:CANNOT_DECLARE_WAR|The game does not allow declaring war on Cardiff right now."
            ],
        )
        result = asyncio.run(
            gs_for(conn).send_diplomatic_action(3, "DECLARE_SURPRISE_WAR")
        )
        assert result.startswith("Error: CANNOT_DECLARE_WAR|")
        assert len(conn.calls) == 2

    def test_unconfirmed_war_is_an_error(self, gs_for):
        conn = _Conn(["KIND|CITY_STATE|Cardiff"], ["OK:WAR_REQUESTED|Cardiff"])
        result = asyncio.run(
            gs_for(conn).send_diplomatic_action(3, "DECLARE_SURPRISE_WAR")
        )
        assert result.startswith("Error: WAR_NOT_CONFIRMED|")
        assert len(conn.calls) == 2 + 8  # classify, request, 8 polls

    @pytest.mark.parametrize(
        "action",
        ["DECLARE_FORMAL_WAR", "DENOUNCE", "DIPLOMATIC_DELEGATION", "OPEN_BORDERS"],
    )
    def test_other_actions_are_refused_for_city_states(self, gs_for, action):
        conn = _Conn(["KIND|CITY_STATE|Cardiff"])
        result = asyncio.run(gs_for(conn).send_diplomatic_action(3, action))
        assert result.startswith("Error: NOT_FOR_CITY_STATES|")
        assert len(conn.calls) == 1


class TestCityStateLevy:
    def test_levy_reports_units(self, gs_for):
        conn = _Conn(
            ["KIND|CITY_STATE|Nalanda"],
            ["OK:LEVY_REQUESTED|Nalanda|45|30"],
            ["CSSTATE|0|-1|30|169"],  # not landed yet
            ["CSSTATE|0|0|30|124", "LEVIED|2293782|UNIT_ARCHER|16|10"],
        )
        result = asyncio.run(gs_for(conn).send_diplomatic_action(4, "LEVY_MILITARY"))
        assert result.startswith(
            "LEVIED|Nalanda's military is yours for 30 turns, for 45 gold (gold now 124)"
        )
        assert "1 unit(s):" in result
        assert "UNIT_ARCHER [id:2293782] at (16,10)" in result
        assert 'local op = "LEVY"' in conn.calls[1]

    def test_levy_refusal_is_passed_on(self, gs_for):
        conn = _Conn(
            ["KIND|CITY_STATE|Cardiff"],
            [
                "ERR:NOT_SUZERAIN|Only the suzerain can levy Cardiff's military, and you are not its suzerain."
            ],
        )
        result = asyncio.run(gs_for(conn).send_diplomatic_action(3, "LEVY_MILITARY"))
        assert result.startswith("Error: NOT_SUZERAIN|")
        assert len(conn.calls) == 2

    def test_levy_that_never_starts_is_an_error(self, gs_for):
        conn = _Conn(
            ["KIND|CITY_STATE|Nalanda"],
            ["OK:LEVY_REQUESTED|Nalanda|45|30"],
            *([["CSSTATE|0|-1|30|169"]] * 8),
        )
        result = asyncio.run(gs_for(conn).send_diplomatic_action(4, "LEVY_MILITARY"))
        assert result.startswith("Error: LEVY_FAILED|")

    def test_levy_with_no_readback_is_unconfirmed(self, gs_for):
        conn = _Conn(["KIND|CITY_STATE|Nalanda"], ["OK:LEVY_REQUESTED|Nalanda|45|30"])
        result = asyncio.run(gs_for(conn).send_diplomatic_action(4, "LEVY_MILITARY"))
        assert result.startswith("Error: LEVY_UNCONFIRMED|")

    def test_levy_on_a_major_civ_is_refused(self, gs_for):
        conn = _Conn(["KIND|MAJOR"])
        result = asyncio.run(gs_for(conn).send_diplomatic_action(1, "LEVY_MILITARY"))
        assert result.startswith("Error: NOT_A_CITY_STATE|")
        assert len(conn.calls) == 1

    def test_direct_levy_on_a_non_city_state(self, gs_for):
        conn = _Conn(["KIND|MAJOR"])
        result = asyncio.run(gs_for(conn).levy_military(1))
        assert result.startswith("Error: NOT_A_CITY_STATE|")


class TestCityStatePeace:
    def test_peace_with_city_state(self, gs_for):
        conn = _Conn(
            ["KIND|CITY_STATE|Cardiff"],
            ["OK:PEACE_REQUESTED|Cardiff"],
            ["CSSTATE|0|-1|30|124"],
        )
        result = asyncio.run(gs_for(conn).propose_peace(3))
        assert result == "ACCEPTED|Peace established with the city-state Cardiff"
        assert 'local op = "PEACE"' in conn.calls[1]
        assert "RequestSession" not in "".join(conn.calls)

    def test_peace_refusal_is_passed_on(self, gs_for):
        conn = _Conn(
            ["KIND|CITY_STATE|Cardiff"],
            ["ERR:CANNOT_MAKE_PEACE|Cardiff cannot be offered peace yet."],
        )
        result = asyncio.run(gs_for(conn).propose_peace(3))
        assert result.startswith("Error: CANNOT_MAKE_PEACE|")
        assert len(conn.calls) == 2

    def test_unconfirmed_peace_is_an_error(self, gs_for):
        conn = _Conn(
            ["KIND|CITY_STATE|Cardiff"],
            ["OK:PEACE_REQUESTED|Cardiff"],
            *([["CSSTATE|1|-1|30|124"]] * 8),
        )
        result = asyncio.run(gs_for(conn).propose_peace(3))
        assert result.startswith("Error: PEACE_NOT_CONFIRMED|")


class TestMajorCivPathIsUnchanged:
    """Only a CITY_STATE classification diverts; everything else must reach
    the existing diplomacy-session code."""

    def test_major_civ_action_still_uses_a_session(self, gs_for):
        conn = _Conn(["KIND|MAJOR"], ["OK:SENT|Denounced Rome"])
        result = asyncio.run(gs_for(conn).send_diplomatic_action(1, "DENOUNCE"))
        assert result == "SENT|Denounced Rome"
        assert len(conn.calls) == 2
        assert (
            'DiplomacyManager.RequestSession(me, target, "DENOUNCE")' in conn.calls[1]
        )

    def test_major_civ_peace_still_uses_a_session(self, gs_for):
        conn = _Conn(["KIND|MAJOR"], ["OK:PROPOSED|Rome"], ["AT_PEACE"])
        result = asyncio.run(gs_for(conn).propose_peace(1))
        assert result == "ACCEPTED|Peace established with Rome"
        assert 'RequestSession(me, target, "MAKE_PEACE")' in conn.calls[1]

    @pytest.mark.parametrize(
        "kind_lines",
        [
            ["KIND|OTHER|you have not met player 9"],
            ["ERR:CITY_STATE_OP_FAILED|attempt to index a nil value"],
            [],
        ],
    )
    def test_unclassified_player_falls_through(self, gs_for, kind_lines):
        conn = _Conn(kind_lines, ["ERR:INVALID|unknown"])
        result = asyncio.run(gs_for(conn).send_diplomatic_action(9, "DENOUNCE"))
        assert result == "Error: INVALID|unknown"
        assert "RequestSession" in conn.calls[1]

    def test_failed_classification_falls_through(self, gs_for):
        class _FlakyConn(_Conn):
            async def execute_write(self, lua, *args, **kwargs):
                if not self.calls:
                    self.calls.append(lua)
                    raise RuntimeError("classification blew up")
                return await super().execute_write(lua, *args, **kwargs)

        conn = _FlakyConn(["OK:SENT|Denounced Rome"])
        result = asyncio.run(gs_for(conn).send_diplomatic_action(1, "DENOUNCE"))
        assert result == "SENT|Denounced Rome"
