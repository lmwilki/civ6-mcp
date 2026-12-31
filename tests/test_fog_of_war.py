"""Read queries must not use what the local player could not know.

The builders run under lupa against the world in ``fog_stubs`` (see its
docstring for the layout). Two things are checked for each:

* with fog, none of the hidden facts appear in the output: the unmet
  player's city, the met player's never-seen city, a unit on a tile that is
  not visible, a resource the player's technology does not show;
* with nothing hidden, the output is what the builder printed before any
  fog check was added (``fixtures/advisor_fog_revealed_golden.json``), apart
  from the fields appended to the end of a line.

The stubs prove the checks are in the generated Lua and behave as written.
They cannot prove what the real game returns from PlayersVisibility.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fog_stubs import BUILDERS, FOGGED, OUR_UNIT, REVEALED, ROMA_ID, run_fog

import civ_mcp.lua as lq
from civ_mcp import narrate as nr

GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / "advisor_fog_revealed_golden.json").read_text(
        encoding="utf-8"
    )
)

# Fields appended to the end of a line by the fog change, per line prefix.
APPENDED_FIELDS = {"SETTLE|": 2, "DPLOT|": 1}


def fog(name: str) -> list[str]:
    return run_fog(BUILDERS[name](), FOGGED)


def strip_appended(line: str) -> str:
    for prefix, count in APPENDED_FIELDS.items():
        if line.startswith(prefix):
            parts = line.split("|")
            # Nothing is unexplored in the revealed world.
            assert parts[-count] == "0", line
            return "|".join(parts[:-count])
    return line


# ---------------------------------------------------------------------------
# Nothing hidden: same output as before the change
# ---------------------------------------------------------------------------


def test_golden_covers_every_builder():
    assert set(GOLDEN) == set(BUILDERS)


@pytest.mark.parametrize("name", list(BUILDERS))
def test_fully_revealed_world_output_is_unchanged(name):
    lines = run_fog(BUILDERS[name](), REVEALED)
    assert [strip_appended(line) for line in lines] == GOLDEN[name]


def test_golden_shows_what_used_to_leak():
    """The pre-change output really did contain the hidden facts."""
    assert any("IRON" in line for line in GOLDEN["wonder_advisor"])
    assert any("|IRON|" in line for line in GOLDEN["builder_tasks"])
    assert any("IRON@5,4" in line for line in GOLDEN["cities"])
    assert any("Greece" in line for line in GOLDEN["city_states"])
    # (8,2) is 3 tiles from Athens: ruled out while Athens was counted.
    assert not any(line.startswith("SETTLE|8,2|") for line in GOLDEN["global_settle"])


# ---------------------------------------------------------------------------
# Fog: hidden facts stay out of every query
# ---------------------------------------------------------------------------

# Athens and Memphis have never been seen, Greece is not met, Iron needs a
# technology we do not have.
HIDDEN_NAMES = ("Athens", "Memphis", "Greece", "IRON", "Iron")
# Any coordinate in the never-seen columns (x >= 9).
UNSEEN_COORD = re.compile(r"(?<![\d.,])(9|1[0-3]),\d(?![\d.,])")
COORD_BUILDERS = (
    "settle_advisor",
    "global_settle",
    "district_advisor",
    "wonder_advisor",
    "builder_tasks",
    "map_area",
    "threat_scan",
    "empire_resources",
    "strategic_map",
    "purchasable_tiles",
    "units",
)


@pytest.mark.parametrize("name", list(BUILDERS))
def test_no_hidden_names_with_fog(name):
    for line in fog(name):
        for hidden in HIDDEN_NAMES:
            assert hidden not in line, f"{name} leaked {hidden!r}: {line}"


@pytest.mark.parametrize("name", COORD_BUILDERS)
def test_no_unseen_coordinates_with_fog(name):
    for line in fog(name):
        assert not UNSEEN_COORD.search(line), f"{name} names an unseen tile: {line}"


def test_stub_world_is_fogged_as_described():
    """Guards the fixture itself: the leak tests mean nothing if nothing is hidden."""
    tiles = {(t.x, t.y): t for t in lq.parse_map_response(fog("map_area"))}
    assert (8, 3) in tiles and (9, 3) not in tiles
    assert tiles[(7, 3)].visibility == "visible"  # 2 tiles from our unit
    assert tiles[(8, 6)].visibility == "revealed"
    assert tiles[(7, 3)].resource == "RESOURCE_WHEAT"
    assert tiles[(6, 3)].resource is None  # Iron, no Bronze Working


# -- settle advisor -----------------------------------------------------------


def settle(name: str) -> dict[tuple[int, int], lq.SettleCandidate]:
    return {(c.x, c.y): c for c in lq.parse_settle_advisor_response(fog(name))}


@pytest.mark.parametrize("name", ["settle_advisor", "global_settle"])
def test_settle_site_is_not_ruled_out_by_an_unseen_city(name):
    # (8,2) is 3 tiles from Athens, which has never been seen.
    assert (8, 2) in settle(name)


def test_settle_site_is_still_ruled_out_by_a_known_city():
    sites = settle("global_settle")
    # Our own city, and Thebes: a met player's city on a revealed tile in fog.
    assert not any(lq_dist(xy, (4, 4)) <= 3 for xy in sites)
    assert not any(lq_dist(xy, (7, 8)) <= 3 for xy in sites)


def lq_dist(a: tuple[int, int], b: tuple[int, int]) -> int:
    def cube(x, y):
        q = x - (y - (y % 2)) // 2
        return q, y, -q - y

    return max(abs(i - j) for i, j in zip(cube(*a), cube(*b)))


def test_settle_score_ignores_unseen_cities_for_loyalty():
    # Athens (population 20, 3 tiles away) would swamp (8,2) with pressure.
    # The only foreign city we know of is Thebes, 6 tiles away.
    site = settle("global_settle")[(8, 2)]
    assert site.loyalty_pressure > 0
    revealed = {
        (c.x, c.y): c
        for c in lq.parse_settle_advisor_response(
            run_fog(BUILDERS["global_settle"](), REVEALED)
        )
    }
    assert revealed[(7, 2)].loyalty_pressure == -20.0  # Athens counted when known
    assert settle("global_settle")[(7, 2)].loyalty_pressure > 0


def test_settle_reports_unexplored_tiles_and_does_not_score_them():
    site = settle("global_settle")[(8, 2)]
    # Wine (10,2) and the hills at (9,2) are in the radius but never seen.
    assert site.resources == ["B:WHEAT"]
    assert site.luxury_count == 0
    assert site.defense_score == 1  # the revealed hills at (7,2) only
    assert site.unexplored_tiles == 12 and site.radius_tiles == 33
    # Every revealed land tile yields 2 food: unseen tiles add nothing.
    assert site.total_food == 2 * (site.radius_tiles - site.unexplored_tiles)
    inland = settle("global_settle")[(3, 8)]
    assert inland.unexplored_tiles == 0 and inland.radius_tiles > 0


def test_settle_narration_says_the_score_is_partial():
    text = nr.narrate_settle_candidates(
        lq.parse_settle_advisor_response(fog("global_settle"))
    )
    assert "12 of 33 tiles unexplored (score is partial)" in text
    line_38 = next(line for line in text.splitlines() if "(3,8)" in line)
    assert "unexplored" not in line_38


def test_settle_parser_accepts_lines_without_the_new_fields():
    old = "SETTLE|8,4|189|70|37|fresh|0|L:WINE,S:IRON|-20.0"
    (c,) = lq.parse_settle_advisor_response([old])
    assert (c.unexplored_tiles, c.radius_tiles) == (0, 0)
    assert "unexplored" not in nr.narrate_settle_candidates([c])


# -- district and wonder advisors ----------------------------------------------


def test_district_advisor_ignores_an_unseen_neighbour():
    placements = {
        (p.x, p.y): p
        for p in lq.parse_district_advisor_response(fog("district_advisor"))
    }
    # (8,4) touches the never-seen mountain at (9,4); (5,5) touches the
    # revealed mountain at (6,6).
    assert placements[(8, 4)].total_adjacency == 0
    assert placements[(8, 4)].unexplored_adjacent == 1
    assert placements[(5, 5)].total_adjacency == 1
    assert placements[(5, 5)].unexplored_adjacent == 0
    text = nr.narrate_district_advisor(list(placements.values()), "DISTRICT_CAMPUS")
    assert (
        "(8,4) Adj: +0 (no adjacency) — Grassland — 1 of 6 neighbours unexplored"
        in text
    )


def test_district_parser_accepts_lines_without_the_new_field():
    (p,) = lq.parse_district_advisor_response(["DPLOT|8,4|1|0|0|0|0|1|Grassland"])
    assert p.unexplored_adjacent == 0


def test_wonder_advisor_does_not_name_or_score_a_hidden_resource():
    placements = {
        (p.x, p.y): p for p in lq.parse_wonder_advisor_response(fog("wonder_advisor"))
    }
    assert placements[(5, 4)].resource == "none"
    assert placements[(5, 4)].displacement_score == 0
    # Horses need no technology: still named, still counted.
    assert placements[(3, 4)].resource == "RESOURCE_HORSES"
    assert placements[(3, 4)].displacement_score == 10


# -- builder tasks, cities, other resource lists ---------------------------------


def test_builder_tasks_treat_a_hidden_resource_tile_as_plain_land():
    tasks, _ = lq.parse_builder_tasks(fog("builder_tasks"))
    by_xy = {(t.x, t.y): t for t in tasks}
    assert by_xy[(5, 4)].resource == ""
    assert by_xy[(5, 4)].priority == "normal"
    assert by_xy[(5, 4)].improvement == "IMPROVEMENT_FARM"
    assert by_xy[(3, 4)].resource == "HORSES"
    assert by_xy[(3, 4)].priority == "urgent"


def test_cities_query_lists_only_visible_unimproved_resources():
    tiles = next(line for line in fog("cities") if line.startswith("CITYTILES|"))
    assert tiles == f"CITYTILES|{ROMA_ID}|HORSES@3,4|"


def test_purchasable_tile_with_a_hidden_resource_shows_none():
    tiles = {
        (t.x, t.y): t
        for t in lq.parse_purchasable_tiles_response(fog("purchasable_tiles"))
    }
    assert tiles[(6, 3)].resource is None
    assert tiles[(7, 3)].resource == "Wheat"


def test_strategic_map_lists_no_hidden_or_unseen_resources():
    # Wine (10,2) has never been seen; Iron (6,3) needs Bronze Working.
    assert not [line for line in fog("strategic_map") if line.startswith("UNCLAIMED|")]


# -- units ----------------------------------------------------------------------


def test_units_out_of_sight_are_not_reported():
    assert fog("threat_scan") == ["NO_THREATS"]
    for tile in lq.parse_map_response(fog("map_area")):
        assert not tile.units


@pytest.mark.parametrize(
    "name", ["attack_fogged", "estimate_fogged", "city_attack_fogged"]
)
def test_attack_on_a_fogged_tile_does_not_reveal_the_unit_there(name):
    # An Egyptian warrior stands on (7,7): revealed, not visible.
    (line,) = fog(name)
    assert line.startswith("ERR:NO_ENEMY|")
    assert "WARRIOR" not in line and "Egypt" not in line


def test_blocked_move_diagnosis_says_nothing_about_an_unexplored_tile():
    lines = fog("move_diag_unexplored")
    assert "DIAG|UNKNOWN|tile is unexplored" in lines
    assert not any("Egypt" in line or "BORDER" in line for line in lines)


def test_move_diagnosis_does_not_name_an_unmet_owner():
    # Athens' tile, if it were revealed: the stub reveals x <= 8 only, so use
    # the generated Lua directly.
    lua = lq.build_unit_position_query(OUR_UNIT, 11, 2)
    assert "HasMet(owner)" in lua
    assert "a player you have not met" in lua


def test_found_city_error_does_not_name_or_locate_an_unseen_city():
    (line,) = fog("found_city_near_unseen")
    assert line.startswith(
        "ERR:CANNOT_FOUND|Too close to a city you have not discovered"
    )
    assert "distance" not in line


# -- other players -----------------------------------------------------------------


def test_city_state_suzerain_is_not_named_when_unmet():
    (cs,) = [line for line in fog("city_states") if line.startswith("CS|")]
    assert cs.split("|")[6] == "Unmet Player"


def test_world_congress_proposal_does_not_name_an_unmet_sender():
    (prop,) = [line for line in fog("world_congress") if line.startswith("WC_PROP|")]
    parts = prop.split("|")
    assert parts[2] == "Unmet Player"  # Greece
    assert parts[4] == "Egypt"  # met


def test_religion_threat_counts_all_majors_but_does_not_name_an_unmet_founder():
    """Matches the game's World Rankings religion tab.

    Base/Assets/UI/PartialScreens/WorldRankings.lua GatherReligionData counts
    converted civilizations over every living major, met or not, and
    GetCivNameAndIcon shows an unmet one as "Unmet Player". So the count
    includes unmet players and only the name is withheld.
    """
    lines = fog("victory_proximity")
    assert "REL_THREAT|Unknown civilization|Catholicism|2|3" in lines


def test_victory_progress_has_no_row_for_an_unmet_player():
    names = [
        line.split("|")[2]
        for line in fog("victory_progress")
        if line.startswith("PLAYER|")
    ]
    assert names == ["Rome", "Egypt"]


# -- resource visibility helper ------------------------------------------------------


def test_res_visible_hides_a_resource_behind_a_civic():
    """Antiquity sites and shipwrecks are revealed by a civic, not a tech."""
    lua = f"""
local pTech = Players[0]:GetTechs()
{lq._helpers._LUA_RES_VISIBLE}
print(tostring(resVisible({{ResourceType = "RESOURCE_ANTIQUITY_SITE", PrereqCivic = "CIVIC_NATIONALISM"}})))
print(tostring(resVisible({{ResourceType = "RESOURCE_SHIPWRECK", PrereqCivic = "CIVIC_CODE_OF_LAWS"}})))
print(tostring(resVisible(GameInfo.Resources["RESOURCE_IRON"])))
print(tostring(resVisible(GameInfo.Resources["RESOURCE_HORSES"])))
print(tostring(resVisible(nil)))
print("{lq.SENTINEL}")
"""
    # Code of Laws is complete in the stub; Nationalism is not.
    assert run_fog(lua, FOGGED) == ["false", "true", "false", "true", "false"]


# Put a wartime enemy beside unit 7 and within Roma's wall range. Force
# visibility independently of range so both sides of the filter are tested.
def enemy_in_range(visible: bool) -> str:
    return f"""
local egyptian = Map.GetUnitsAt(7,7)
local unitsAt = Map.GetUnitsAt
Map.GetUnitsAt = function(x,y)
    if x==5 and y==2 then return egyptian end
    return unitsAt(x,y)
end
Players[0]:GetDiplomacy().IsAtWarWith = function(_, pid) return pid == 1 end
PlayersVisibility[0].IsVisible = function(_, x,y)
    return x==5 and y==2 and {str(visible).lower()}
end
"""


@pytest.mark.parametrize("name", ["units", "cities"])
@pytest.mark.parametrize("visible", [False, True])
def test_in_range_attack_targets_require_sight(name, visible):
    lines = run_fog(enemy_in_range(visible) + BUILDERS[name]())
    assert any("UNIT_WARRIOR@5,2(100hp)" in line for line in lines) == visible


@pytest.mark.parametrize("visible", [False, True])
def test_move_only_requests_capture_for_a_visible_enemy(visible):
    setup = (
        enemy_in_range(visible)
        + """
UnitOperationMoveModifiers = {ATTACK = 123}
UnitManager.RequestOperation = function(_, op, params)
    assert(op == UnitOperationTypes.MOVE_TO)
    print("modifier|" .. tostring(params[UnitOperationTypes.PARAM_MODIFIERS]))
end
"""
    )
    lines = run_fog(setup + lq.build_move_unit(OUR_UNIT, 5, 2))
    assert lines == [
        "modifier|123" if visible else "modifier|nil",
        ("OK:CAPTURE_MOVE" if visible else "OK:MOVING_TO") + "|5,2|from:6,2",
    ]


@pytest.mark.parametrize("name", ["settle_advisor", "global_settle"])
def test_known_foreign_border_excludes_unknown_city_site(name):
    lua = """
local original = Map.GetPlot
Map.GetPlot = function(x,y)
    local plot = original(x,y)
    if x==8 and y==2 then plot.GetOwner = function() return 3 end end
    return plot
end
"""
    assert (8, 2) in settle(name)
    assert not any(
        line.startswith("SETTLE|8,2|") for line in run_fog(lua + BUILDERS[name]())
    )


def test_mine_on_unrevealed_iron_hill_needs_mining():
    lua = """
Players[0]:GetTechs().HasTech = function() return false end
local original = Map.GetPlot
Map.GetPlot = function(x,y)
    local plot = original(x,y)
    if x==5 and y==4 then plot.IsHills = function() return true end end
    return plot
end
"""
    lines = run_fog(lua + BUILDERS["builder_tasks"]())
    assert any(
        line.startswith("TASK|normal|5,4|IMPROVEMENT_MINE_LOCKED||none|")
        for line in lines
    )
    assert not any("IRON" in line for line in lines)
