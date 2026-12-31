"""Every expansion-dependent Lua builder must run on every ruleset.

The builders are executed under lupa against the fake game in
``ruleset_stubs`` with three profiles (base game, Rise and Fall only,
Gathering Storm). See that module for what the stubs can and cannot prove.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ruleset_stubs import (
    CASES,
    CASES_BY_NAME,
    GATHERING_STORM,
    PROFILES,
    RISE_AND_FALL,
    STANDARD,
    run_case,
)

import civ_mcp.lua as lq
from civ_mcp import narrate as nr
from civ_mcp.game_state import _action_result

GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / "ruleset_gs_golden.json").read_text(
        encoding="utf-8"
    )
)

CASE_NAMES = [c.name for c in CASES]
PROFILE_NAMES = list(PROFILES)

RF_MESSAGE = "(requires Rise and Fall or Gathering Storm)"
GS_MESSAGE = "(requires Gathering Storm)"

# Case -> (profiles in which the whole system is absent, expected reason).
UNSUPPORTED = {
    "governors": ([STANDARD], "Governors are not available"),
    "appoint_governor": ([STANDARD], "Governors are not available"),
    "assign_governor": ([STANDARD], "Governors are not available"),
    "promote_governor": ([STANDARD], "Governors are not available"),
    "dedications": ([STANDARD], "Era score, ages and dedications are not available"),
    "choose_dedication": (
        [STANDARD],
        "Era score, ages and dedications are not available",
    ),
    "form_alliance": ([STANDARD], "Alliance types are not available"),
    "city_capture_reject": ([STANDARD], "City capture option 'reject'"),
    "world_congress": ([STANDARD, RISE_AND_FALL], "The World Congress is not"),
    "congress_vote": ([STANDARD, RISE_AND_FALL], "The World Congress is not"),
    "congress_submit": ([STANDARD, RISE_AND_FALL], "The World Congress is not"),
    "register_wc_voter": ([STANDARD, RISE_AND_FALL], "The World Congress is not"),
    "propose_trade_favor": ([STANDARD, RISE_AND_FALL], "Diplomatic Favor is not"),
    "test_trade_favor": ([STANDARD, RISE_AND_FALL], "Diplomatic Favor is not"),
}
UNSUPPORTED_PARAMS = [
    (name, profile.name, reason)
    for name, (profiles, reason) in UNSUPPORTED.items()
    for profile in profiles
]

# Read queries whose parser must turn the bail line into a tool error.
READ_PARSERS = {
    "governors": lq.parse_governors_response,
    "dedications": lq.parse_dedications_response,
    "world_congress": lq.parse_world_congress_response,
    "test_trade_favor": lq.parse_test_trade_response,
}

# Queries that still return data on every ruleset.
DATA_PARSERS = {
    "overview": lq.parse_overview_response,
    "rival_snapshot": lq.parse_rival_snapshot_response,
    "diary_full": lq.parse_diary_full_response,
    "tech_civics": lq.parse_tech_civics_response,
    "cities": lq.parse_cities_response,
    "diplomacy": lq.parse_diplomacy_response,
    "empire_resources": lq.parse_empire_resources_response,
    "stockpile": lq.parse_stockpile_response,
    "victory_progress": lq.parse_victory_progress_response,
}


def _is_unsupported(name: str, profile_name: str) -> bool:
    profiles, _ = UNSUPPORTED.get(name, ([], ""))
    return any(p.name == profile_name for p in profiles)


# ---------------------------------------------------------------------------
# No ruleset may produce a Lua runtime error
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("profile_name", PROFILE_NAMES)
@pytest.mark.parametrize("name", CASE_NAMES)
def test_builder_runs_on_every_ruleset(name: str, profile_name: str) -> None:
    # run_case raises on a Lua error and asserts the sentinel was printed.
    lines, _ = run_case(name, PROFILES[profile_name])
    if not _is_unsupported(name, profile_name):
        assert not any(line.startswith(lq.UNSUPPORTED_PREFIX) for line in lines)


# ---------------------------------------------------------------------------
# Gathering Storm behaviour is unchanged
# ---------------------------------------------------------------------------


def test_golden_covers_every_case() -> None:
    assert sorted(GOLDEN) == sorted(CASE_NAMES)


@pytest.mark.parametrize("name", CASE_NAMES)
def test_gathering_storm_output_unchanged(name: str) -> None:
    """Byte-for-byte equal to what the pre-guard builders printed.

    The fixture was produced by running ``ruleset_stubs.py`` against the
    builders as they were before any ruleset guard was added.
    """
    lines, _ = run_case(name, GATHERING_STORM)
    assert lines == GOLDEN[name]


def test_amenities_match_between_city_report_and_diary() -> None:
    # The stub provides one amenity and needs two.
    cities, _ = lq.parse_cities_response(run_case("cities", GATHERING_STORM)[0])
    diary = lq.parse_diary_full_response(run_case("diary_full", GATHERING_STORM)[0])
    for city in (*cities, *diary.cities):
        assert (city.amenities, city.amenities_needed) == (1, 2)
    assert "Amenities 1/2 (net -1)" in nr.narrate_cities(cities)


@pytest.mark.parametrize("name", CASE_NAMES)
def test_gathering_storm_reaches_the_guarded_calls(name: str) -> None:
    """The stub world must exercise the expansion APIs, not skip past them."""
    _, calls = run_case(name, GATHERING_STORM)
    unreached = sorted(api for api in CASES_BY_NAME[name].reaches if not calls.get(api))
    assert not unreached


# ---------------------------------------------------------------------------
# Absent systems report "not available in this ruleset"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("name", "profile_name", "reason"), UNSUPPORTED_PARAMS)
def test_absent_system_bails_before_touching_the_game(
    name: str, profile_name: str, reason: str
) -> None:
    lines, calls = run_case(name, PROFILES[profile_name])
    assert len(lines) == 1
    assert lines[0].startswith(lq.UNSUPPORTED_PREFIX + reason)
    assert "not available in this ruleset" in lines[0]
    assert not calls.get("REQUEST")


@pytest.mark.parametrize(("name", "profile_name", "reason"), UNSUPPORTED_PARAMS)
def test_absent_system_is_reported_to_the_agent(
    name: str, profile_name: str, reason: str
) -> None:
    lines, _ = run_case(name, PROFILES[profile_name])
    if name in READ_PARSERS:
        # server._logged turns ValueError into "Error: <message>".
        with pytest.raises(ValueError, match="not available in this ruleset") as exc:
            READ_PARSERS[name](lines)
        message = str(exc.value)
    else:
        result = _action_result(lines)
        assert result.startswith("Error: ")
        message = result[len("Error: ") :]
    assert message.startswith(reason)
    assert "UNSUPPORTED" not in message


def test_reason_names_the_expansion_that_adds_the_system() -> None:
    def message(name: str) -> str:
        return run_case(name, STANDARD)[0][0]

    assert message("governors").endswith(RF_MESSAGE)
    assert message("dedications").endswith(RF_MESSAGE)
    assert message("form_alliance").endswith(RF_MESSAGE)
    assert message("world_congress").endswith(GS_MESSAGE)
    assert message("propose_trade_favor").endswith(GS_MESSAGE)


@pytest.mark.parametrize(
    "name",
    [
        "appoint_governor",
        "assign_governor",
        "promote_governor",
        "choose_dedication",
        "form_alliance",
        "city_capture_reject",
        "congress_vote",
        "congress_submit",
        "propose_trade_favor",
    ],
)
def test_actions_still_act_under_gathering_storm(name: str) -> None:
    lines, calls = run_case(name, GATHERING_STORM)
    assert calls.get("REQUEST")
    assert not _action_result(lines).startswith("Error")


@pytest.mark.parametrize("profile_name", PROFILE_NAMES)
def test_trade_without_favor_is_never_gated(profile_name: str) -> None:
    lines, calls = run_case("propose_trade_gold", PROFILES[profile_name])
    assert lines == ["OK:PROPOSED|Trade proposed with Egypt"]
    assert calls.get("REQUEST")


def test_other_error_lines_are_left_to_the_parser() -> None:
    lq.raise_if_unsupported(["ERR:NO_WORLD_CONGRESS", "STATUS|1|2|3"])
    status = lq.parse_world_congress_response(["ERR:NO_WORLD_CONGRESS"])
    assert status.resolutions == []


# ---------------------------------------------------------------------------
# Queries that keep working return neutral values for what is missing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("profile_name", PROFILE_NAMES)
@pytest.mark.parametrize("name", list(DATA_PARSERS))
def test_data_queries_parse_on_every_ruleset(name: str, profile_name: str) -> None:
    lines, _ = run_case(name, PROFILES[profile_name])
    assert DATA_PARSERS[name](lines)


def test_overview_omits_era_and_favor_without_the_expansions() -> None:
    standard = lq.parse_overview_response(run_case("overview", STANDARD)[0])
    assert (standard.era_name, standard.era_score) == ("", 0)
    assert (standard.diplomatic_favor, standard.favor_per_turn) == (0, 0)
    assert "VICTORY_DIPLOMATIC" not in standard.enabled_victories

    rise_and_fall = lq.parse_overview_response(run_case("overview", RISE_AND_FALL)[0])
    assert (rise_and_fall.era_name, rise_and_fall.era_score) == ("Medieval Era", 12)
    assert rise_and_fall.diplomatic_favor == 0

    nr.narrate_overview(standard)
    nr.narrate_overview(rise_and_fall)


def test_tech_civics_uses_the_player_era_without_an_era_manager() -> None:
    def civics(profile) -> set[str]:
        tc = lq.parse_tech_civics_response(run_case("tech_civics", profile)[0])
        return {c.civic_type for c in tc.locked_civics}

    # Game era 2 (era manager) shows Industrial civics; player era 1 does not.
    assert "CIVIC_NATIONALISM" in civics(GATHERING_STORM)
    assert "CIVIC_NATIONALISM" in civics(RISE_AND_FALL)
    assert civics(STANDARD) == {"CIVIC_STATE_WORKFORCE"}


def test_cities_report_full_loyalty_without_rise_and_fall() -> None:
    cities, _ = lq.parse_cities_response(run_case("cities", STANDARD)[0])
    assert [(c.loyalty, c.loyalty_per_turn, c.turns_to_loyalty_flip) for c in cities]
    for c in cities:
        assert (c.loyalty, c.loyalty_max, c.loyalty_per_turn) == (100.0, 100.0, 0.0)
        assert c.turns_to_loyalty_flip == 0
    assert "loyalty" not in nr.narrate_cities(cities).lower()

    with_loyalty, _ = lq.parse_cities_response(run_case("cities", RISE_AND_FALL)[0])
    assert with_loyalty[0].loyalty == 77.5
    assert with_loyalty[0].loyalty_per_turn == -3.5


def test_city_capture_falls_back_to_captured_cities() -> None:
    # No loyalty flips in the base game, and the stub has no captured city.
    lines, calls = run_case("city_capture_keep", STANDARD)
    assert lines == [
        "ERR:NO_PENDING_CITY|No rebelled or captured city pending decision"
    ]
    assert not calls.get("REQUEST")

    lines, _ = run_case("city_capture_keep", RISE_AND_FALL)
    assert lines[0].startswith("OK:KEEP|Ostia")


def test_diplomacy_degrades_per_ruleset() -> None:
    def egypt(profile):
        civs = lq.parse_diplomacy_response(run_case("diplomacy", profile)[0])
        nr.narrate_diplomacy(civs)
        return next(c for c in civs if c.civ_name == "Egypt")

    standard = egypt(STANDARD)
    assert standard.grievances == 0
    assert standard.alliance_type is None
    assert standard.visible_cities[0].loyalty == 100.0

    rise_and_fall = egypt(RISE_AND_FALL)
    assert rise_and_fall.grievances == 0
    assert (rise_and_fall.alliance_type, rise_and_fall.alliance_level) == (
        "RESEARCH",
        2,
    )
    assert rise_and_fall.visible_cities[0].loyalty == 62.0

    assert egypt(GATHERING_STORM).grievances == 14


@pytest.mark.parametrize("profile_name", ["standard", "rise_and_fall"])
def test_resources_have_no_stockpile_economy_before_gathering_storm(
    profile_name: str,
) -> None:
    profile = PROFILES[profile_name]
    stockpiles = lq.parse_stockpile_response(run_case("stockpile", profile)[0])
    assert {s.name: s.amount for s in stockpiles} == {"IRON": 2, "HORSES": 3}
    assert all(
        (s.cap, s.per_turn, s.demand, s.imported) == (0, 0, 0, 0) for s in stockpiles
    )

    parsed = lq.parse_empire_resources_response(
        run_case("empire_resources", profile)[0]
    )
    text = nr.narrate_empire_resources(*parsed)
    assert "  IRON: 2\n" in text + "\n"
    assert "2/0" not in text


def test_resource_narration_unchanged_with_stockpiles() -> None:
    parsed = lq.parse_empire_resources_response(
        run_case("empire_resources", GATHERING_STORM)[0]
    )
    assert "  IRON: 2/50 (+3/turn)" in nr.narrate_empire_resources(*parsed)


@pytest.mark.parametrize("profile_name", ["standard", "rise_and_fall"])
def test_victory_points_are_zero_before_gathering_storm(profile_name: str) -> None:
    profile = PROFILES[profile_name]
    vp = lq.parse_victory_progress_response(run_case("victory_progress", profile)[0])
    assert vp.players
    for p in vp.players:
        assert (p.science_vp, p.science_vp_needed, p.diplomatic_vp) == (0, 0, 0)
    assert "VICTORY_DIPLOMATIC" not in vp.enabled_victories
    nr.narrate_victory_progress(vp)

    rivals = lq.parse_rival_snapshot_response(run_case("rival_snapshot", profile)[0])
    assert rivals and all((r.sci_vp, r.diplo_vp) == (0, 0) for r in rivals)


def test_diary_snapshot_degrades_per_ruleset() -> None:
    def agent(profile):
        lines, _ = run_case("diary_full", profile)
        has_governors = any(line.startswith("AGOV|") for line in lines)
        return lq.parse_diary_full_response(lines).players[0], has_governors

    me, has_governors = agent(STANDARD)
    assert (me.era, me.era_score, me.age) == ("ERA_CLASSICAL", 0, "NORMAL")
    assert (me.favor, me.favor_per_turn) == (0, 0)
    assert not has_governors

    me, has_governors = agent(RISE_AND_FALL)
    assert (me.era, me.era_score, me.age) == ("ERA_MEDIEVAL", 12, "GOLDEN")
    assert (me.favor, me.favor_per_turn) == (0, 0)
    assert has_governors

    me, has_governors = agent(GATHERING_STORM)
    assert (me.favor, me.favor_per_turn) == (45, 5)
    assert has_governors
