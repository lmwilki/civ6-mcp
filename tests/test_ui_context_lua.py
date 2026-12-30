"""Queries written for GameCore, run where only a UI Lua state exists.

Through the hotseat bridge ``execute_read`` runs in a UI context, which
lacks a few GameCore-only functions. The builders below feature-test those
functions, so the same Lua takes the GameCore path over FireTuner (unchanged)
and a UI path through the bridge. Each test runs the generated Lua under
lupa twice: once in a stub "GameCore" that has the function and once in a
stub "UI context" that does not.

The stubs only say which functions exist. That the UI-side calls do the
right thing in the game is for the live audit (scripts/hotseat_bridge_audit.py).
"""

from __future__ import annotations

import pytest

lua51 = pytest.importorskip("lupa.lua51")

from ruleset_stubs import GATHERING_STORM, Profile, run_lua  # noqa: E402

from civ_mcp import lua as lq  # noqa: E402

_WORLD = """
CALLS = {}
local function note(name) CALLS[#CALLS + 1] = name end
Locale = { Lookup = function(s) return s end }
Game = { GetLocalPlayer = function() return 0 end }
GameInfo = {
    UnitOperations = { UNITOPERATION_SKIP_TURN = { Hash = 777 } },
    UnitPromotions = setmetatable(
        { PROMOTION_BATTLECRY = { Index = 4, Name = "Battlecry", PromotionClass = "MELEE" } },
        { __call = function(t) local done = false return function()
            if done then return nil end done = true return t.PROMOTION_BATTLECRY end end }),
    Units = { [1] = { PromotionClass = "MELEE" } },
    Technologies = setmetatable({}, { __call = function() local done = false return function()
        if done then return nil end done = true return { TechnologyType = "TECH_POTTERY", Index = 2 } end end }),
}
UnitOperationTypes = {}
UnitCommandTypes = { PROMOTE = "PROMOTE", PARAM_PROMOTION_TYPE = "PARAM_PROMOTION_TYPE" }
UnitCommandResults = { PROMOTIONS = "PROMOTIONS" }
local experience = {
    GetExperiencePoints = function() return 30 end,
    GetExperienceForNextLevel = function() return 15 end,
    HasPromotion = function(_, index) return PROMOTED == index end,
    CanPromote = function() return true end,
}
if GAMECORE then
    experience.SetPromotion = function(_, index) PROMOTED = index note("SetPromotion") end
    experience.GetStoredPromotions = function() return 0 end
end
local function unit(id, moves)
    return {
        GetX = function() return 5 end, GetY = function() return 6 end,
        GetMovesRemaining = function() return moves end,
        GetType = function() return 1 end,
        GetExperience = function() return experience end,
        SetDamage = function() end,
        id = id,
    }
end
local units = { unit(1, 2), unit(2, 0), unit(3, 1) }
local techs = {
    HasTech = function() return false end,
    GetResearchingTech = function() return RESEARCHING end,
}
if GAMECORE then
    techs.SetResearchingTech = function(_, index) RESEARCHING = index end
end
Players = { [0] = {
    GetUnits = function() return {
        FindID = function(_, id) return units[id] end,
        Members = function() return ipairs(units) end,
    } end,
    GetTechs = function() return techs end,
} }
UnitManager = {
    CanStartOperation = function(u, hash) return hash == 777 and not REFUSE_SKIP end,
    RequestOperation = function(u, hash) note("RequestOperation:" .. u.id .. ":" .. hash) end,
    CanStartCommand = function(u, command)
        return not REFUSE_PROMOTE, { PROMOTIONS = OFFERED or { 4 } }
    end,
    RequestCommand = function(u, command, params)
        note("RequestCommand:" .. command .. ":" .. tostring(params.PARAM_PROMOTION_TYPE))
    end,
}
if GAMECORE then
    UnitManager.FinishMoves = function(u) note("FinishMoves:" .. u.id) end
end
"""


def run(code: str, gamecore: bool, setup: str = "") -> tuple[list[str], list[str]]:
    lua = lua51.LuaRuntime(unpack_returned_tuples=True)
    g = lua.globals()
    printed: list[str] = []
    g.print = lambda *values: printed.append("\t".join(str(v) for v in values))
    g.GAMECORE = gamecore
    lua.execute(setup)
    lua.execute(_WORLD)
    lua.execute(code)
    return printed, list(g.CALLS.values())


# -- skip -------------------------------------------------------------------


def test_skip_unit_uses_finish_moves_in_gamecore():
    printed, calls = run(lq.build_skip_unit(1), gamecore=True)
    assert printed == ["OK:SKIPPED", "---END---"]
    assert calls == ["FinishMoves:1"]


def test_skip_unit_requests_skip_turn_in_a_ui_context():
    printed, calls = run(lq.build_skip_unit(1), gamecore=False)
    assert printed == ["OK:SKIPPED", "---END---"]
    assert calls == ["RequestOperation:1:777"]


def test_skip_unit_says_so_when_the_game_refuses():
    printed, calls = run(
        lq.build_skip_unit(1), gamecore=False, setup="REFUSE_SKIP = true"
    )
    assert printed[0].startswith("ERR:CANNOT_SKIP|")
    assert calls == []


def test_skip_remaining_units_in_both_contexts():
    printed, calls = run(lq.build_skip_remaining_units(), gamecore=True)
    assert printed == ["OK:SKIPPED|2 units", "---END---"]
    assert calls == ["FinishMoves:1", "FinishMoves:3"]
    printed, calls = run(lq.build_skip_remaining_units(), gamecore=False)
    assert printed == ["OK:SKIPPED|2 units", "---END---"]
    assert calls == ["RequestOperation:1:777", "RequestOperation:3:777"]


def test_skip_helper_is_one_line():
    # It is prepended to chunks whose error line numbers must not move much.
    assert "\n" not in lq.LUA_SKIP_UNIT


# -- promote ----------------------------------------------------------------


def test_promote_unit_sets_the_promotion_in_gamecore():
    printed, calls = run(lq.build_promote_unit(1, "PROMOTION_BATTLECRY"), gamecore=True)
    assert printed[0].startswith("OK:PROMOTED|Battlecry")
    assert calls == ["SetPromotion"]


def test_promote_unit_requests_the_command_in_a_ui_context():
    printed, calls = run(
        lq.build_promote_unit(1, "PROMOTION_BATTLECRY"), gamecore=False
    )
    assert printed[0].startswith("OK:PROMOTE_REQUESTED|Battlecry|")
    assert "get_unit_promotions" in printed[0]
    assert printed[-1] == "---END---"
    assert calls == ["RequestCommand:PROMOTE:4"]


@pytest.mark.parametrize("setup", ["REFUSE_PROMOTE = true", "OFFERED = { 9 }"])
def test_promote_unit_in_a_ui_context_refuses_what_the_game_does_not_offer(setup):
    printed, calls = run(
        lq.build_promote_unit(1, "PROMOTION_BATTLECRY"), gamecore=False, setup=setup
    )
    assert printed[0].startswith("ERR:CANNOT_PROMOTE|")
    assert calls == []


# -- research fallback ------------------------------------------------------


def test_gamecore_research_fallback_still_sets_it_in_gamecore():
    printed, _ = run(lq.build_set_research_gamecore("TECH_POTTERY"), gamecore=True)
    assert printed == ["OK:RESEARCHING_GAMECORE|TECH_POTTERY", "---END---"]


def test_gamecore_research_fallback_names_the_limitation_in_a_ui_context():
    printed, _ = run(lq.build_set_research_gamecore("TECH_POTTERY"), gamecore=False)
    assert printed[0].startswith("ERR:UNSUPPORTED|The game did not accept TECH_POTTERY")
    assert "UI Lua context" in printed[0]
    assert printed[-1] == "---END---"


# -- tech / civics ----------------------------------------------------------


def test_tech_civics_query_runs_without_the_gamecore_only_civic_method():
    ui = Profile(
        "ui_context", missing_methods=frozenset({"GetTurnsLeftOnCurrentCivic"})
    )
    with_method, _ = run_lua(lq.build_tech_civics_query(), GATHERING_STORM)
    without, calls = run_lua(lq.build_tech_civics_query(), ui)
    assert with_method[0].startswith("CURRENT|") and without[0].startswith("CURRENT|")
    assert with_method[0].split("|")[4] == "6"  # GameCore: GetTurnsLeftOnCurrentCivic
    assert without[0].split("|")[4] != "6"  # UI: asked another way
    assert without[1:] == with_method[1:]  # nothing else in the answer changes


# -- production readback ----------------------------------------------------

_CITY_WORLD = """
Game = { GetLocalPlayer = function() return 0 end }
GameInfo = { Units = { UNIT_BUILDER = { Hash = 4242 } }, Buildings = {}, Districts = {} }
local queue = { GetTurnsLeft = function() return 7 end }
if GAMECORE then
    queue.CurrentlyBuilding = function() return BUILDING end
else
    queue.GetCurrentProductionTypeHash = function() return BUILDING_HASH end
end
Players = { [0] = { GetCities = function() return {
    FindID = function() return { GetBuildQueue = function() return queue end } end,
} end } }
"""


def _verify_production(gamecore: bool, setup: str) -> list[str]:
    lua = lua51.LuaRuntime(unpack_returned_tuples=True)
    g = lua.globals()
    printed: list[str] = []
    g.print = lambda *values: printed.append("\t".join(str(v) for v in values))
    g.GAMECORE = gamecore
    lua.execute(setup)
    lua.execute(_CITY_WORLD)
    lua.execute(lq.build_verify_production(65536, "UNIT_BUILDER"))
    return printed


def test_verify_production_in_gamecore():
    assert _verify_production(True, 'BUILDING = "UNIT_BUILDER"') == [
        "CONFIRMED|7 turns",
        "---END---",
    ]
    assert _verify_production(True, 'BUILDING = "UNIT_SCOUT"')[0] == (
        "NOT_SET|current=UNIT_SCOUT|expected=UNIT_BUILDER"
    )


def test_verify_production_in_a_ui_context_compares_hashes():
    assert _verify_production(False, "BUILDING_HASH = 4242") == [
        "CONFIRMED|7 turns",
        "---END---",
    ]
    assert _verify_production(False, "BUILDING_HASH = 99")[0] == (
        "NOT_SET|current=hash:99|expected=UNIT_BUILDER"
    )
    assert _verify_production(False, "BUILDING_HASH = 0")[0] == (
        "NOT_SET|current=nil|expected=UNIT_BUILDER"
    )


# -- game over --------------------------------------------------------------


@pytest.mark.parametrize(
    "builder", ["build_gameover_check", "build_gameover_check_gamecore"]
)
def test_game_over_check_survives_a_nil_winner(builder):
    # In a UI context Game.GetWinningTeam() is nil until somebody has won.
    from civ_mcp.lua import overview

    code = (
        "Game.GetWinningTeam = function() return nil end\n"
        + getattr(overview, builder)()
    )
    printed, _ = run_lua(code, GATHERING_STORM)
    assert printed[-1] == "---END---"
    assert not any(line.startswith("GAMEOVER") for line in printed)
