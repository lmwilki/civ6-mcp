"""A small stub world with fog of war, for testing what read queries reveal.

Built on top of ``ruleset_stubs.STUB_LUA`` (same GameInfo, same object
factories), with the map, the players and the visibility object replaced:

    14 x 10 hex map, odd rows shifted right. Columns x <= 8 are revealed,
    x >= 9 has never been seen. A revealed tile is currently visible only
    within 2 tiles of Roma or of one of our units.

    0 Rome    us. Roma (4,4), capital. Knows Mining only.
    1 Egypt   met. Thebes (7,8): revealed, not visible (a met player's city
              in fog). Memphis (12,7): never seen.
    2 Geneva  city-state, no cities here.
    3 Greece  NOT met. Athens (11,2): never seen, 3 tiles from (8,2).
              Founded Catholicism, which is the majority in Greece and Egypt.

    Resources: Iron (5,4), ours, hidden until Bronze Working (not known).
               Iron (6,3), unowned, visible tile, hidden the same way.
               Horses (3,4), ours, no tech needed.
               Wheat (7,3), revealed, not visible.
               Wine (10,2), never seen.
    Terrain:   hills (7,2) revealed and (9,2) never seen, both next to (8,2).
               mountain (6,6) revealed, mountain (9,4) never seen, next to (8,4).
    Units:     ours at (6,2) (id 7) and a builder at (4,5). A second one of
               ours (id 9) stands at (8,2), within 3 tiles of Athens.
               Egyptian warrior (7,7): revealed tile, not visible.
               Greek warrior (10,3): never seen.

``FogWorld(revealed=True)`` is the same world with nothing hidden: every tile
revealed and visible, every player met, every technology known. The fixture
``fixtures/advisor_fog_revealed_golden.json`` holds the output of the builders
for that world from before any fog check was added:

    PYTHONPATH=<old checkout>/src python tests/fog_stubs.py out.json
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass

from lupa import lua51

import civ_mcp.lua as lq
from ruleset_stubs import EXPANSION_METHODS, STUB_LUA

ROMA_ID = 65536
OUR_UNIT = 7

FOG_LUA = r"""
local W, H = 14, 10

local function override(base, methods)
    return setmetatable({}, {__index = function(_, k)
        local v = methods[k]
        if v ~= nil then return v end
        return base[k]
    end})
end

-- GameInfo additions ---------------------------------------------------------
GameInfo.Terrains = gi("Terrains", "TerrainType", {
    {TerrainType = "TERRAIN_GRASS", Name = "Grassland"},
    {TerrainType = "TERRAIN_COAST", Name = "Coast"},
    {TerrainType = "TERRAIN_GRASS_MOUNTAIN", Name = "Mountain"},
})
GameInfo.Features = gi("Features", "FeatureType", {
    {FeatureType = "FEATURE_FOREST", Name = "Woods", MovementChange = 1},
    {FeatureType = "FEATURE_JUNGLE", Name = "Rainforest", MovementChange = 1},
})
GameInfo.Improvements = gi("Improvements", "ImprovementType", {
    {ImprovementType = "IMPROVEMENT_MINE", Name = "Mine", PrereqTech = "TECH_MINING"},
    {ImprovementType = "IMPROVEMENT_FARM", Name = "Farm"},
    {ImprovementType = "IMPROVEMENT_PASTURE", Name = "Pasture"},
    {ImprovementType = "IMPROVEMENT_PLANTATION", Name = "Plantation"},
})
GameInfo.Units["UNIT_WARRIOR"].Combat = 20
GameInfo.Leaders = gi("Leaders", "LeaderType", {
    {LeaderType = "LEADER_MINOR_CIV_SCIENTIFIC", InheritFrom = "LEADER_MINOR_CIV_SCIENTIFIC"},
})

-- Hex geometry: odd rows shifted right ------------------------------------------
local function cube(x, y)
    local q = x - (y - (y % 2)) / 2
    return q, y, -q - y
end
local function distance(x1, y1, x2, y2)
    local q1, r1, s1 = cube(x1, y1)
    local q2, r2, s2 = cube(x2, y2)
    return math.max(math.abs(q1 - q2), math.abs(r1 - r2), math.abs(s1 - s2))
end
local evenDirs = {{0, 1}, {1, 0}, {0, -1}, {-1, -1}, {-1, 0}, {-1, 1}}
local oddDirs = {{1, 1}, {1, 0}, {1, -1}, {0, -1}, {-1, 0}, {0, 1}}

-- Tiles ---------------------------------------------------------------------
local special = {
    ["5,4"] = {res = "RESOURCE_IRON"},
    ["6,3"] = {res = "RESOURCE_IRON"},
    ["3,4"] = {res = "RESOURCE_HORSES"},
    ["7,3"] = {res = "RESOURCE_WHEAT"},
    ["10,2"] = {res = "RESOURCE_WINE"},
    ["7,2"] = {hills = true},
    ["9,2"] = {hills = true},
    ["6,6"] = {mountain = true},
    ["9,4"] = {mountain = true},
    ["6,4"] = {feature = "FEATURE_JUNGLE"},
    ["4,4"] = {city = true, owner = 0},
    ["7,8"] = {city = true, owner = 1},
    ["12,7"] = {city = true, owner = 1},
    ["11,2"] = {city = true, owner = 3},
}

local function plot(index, x, y)
    local s = special[x .. "," .. y] or {}
    local water = (x == 0)
    local owner = s.owner
    if owner == nil then owner = (distance(x, y, 4, 4) <= 1) and 0 or -1 end
    return mk{
        GetIndex = function() return index end,
        GetX = function() return x end,
        GetY = function() return y end,
        IsWater = function() return water end,
        IsMountain = function() return s.mountain == true end,
        IsHills = function() return s.hills == true end,
        IsImpassable = function() return s.mountain == true end,
        IsRiver = function() return false end,
        IsFreshWater = function() return x == 8 end,
        IsCoastalLand = function() return x == 1 end,
        IsCity = function() return s.city == true end,
        GetOwner = function() return owner end,
        GetTerrainType = function()
            if water then return 1 end
            return s.mountain and 2 or 0
        end,
        GetFeatureType = function()
            return s.feature and GameInfo.Features[s.feature].Index or -1
        end,
        GetResourceType = function()
            return s.res and GameInfo.Resources[s.res].Index or -1
        end,
        GetImprovementType = function() return -1 end,
        GetDistrictType = function()
            return s.city and GameInfo.Districts["DISTRICT_CITY_CENTER"].Index or -1
        end,
        GetWonderType = function() return -1 end,
        GetRouteType = function() return -1 end,
        IsImprovementPillaged = function() return false end,
        GetYield = function(_, i)
            if water or s.mountain then return 0 end
            if i == 0 then return 2 end
            if i == 1 then return s.hills and 2 or 1 end
            return 0
        end,
    }
end

local plots = {}
for y = 0, H - 1 do for x = 0, W - 1 do plots[#plots + 1] = plot(#plots, x, y) end end
local function getPlot(x, y)
    if x < 0 or x >= W or y < 0 or y >= H then return nil end
    return plots[y * W + x + 1]
end

Map = mk{
    GetGridSize = function() return W, H end,
    GetPlotCount = function() return #plots end,
    GetPlotByIndex = function(i) return plots[i + 1] end,
    GetPlot = getPlot,
    GetPlotDistance = distance,
    GetAdjacentPlot = function(x, y, d)
        local dirs = (y % 2 == 0) and evenDirs or oddDirs
        local v = dirs[d + 1]
        return getPlot(x + v[1], y + v[2])
    end,
    GetUnitsAt = function(x, y) return unitsAt(x, y) end,
    GetCityPlots = function() return mk{GetPurchasedPlots = function() return {0} end} end,
}

-- Units ---------------------------------------------------------------------
local function unit(owner, id, typeIndex, x, y, charges)
    return mk{
        GetID = function() return id end,
        GetOwner = function() return owner end,
        GetType = function() return typeIndex end,
        GetX = function() return x end,
        GetY = function() return y end,
        GetBuildCharges = function() return charges or 0 end,
        GetMovesRemaining = function() return 2 end,
        GetMaxDamage = function() return 100 end,
        GetDamage = function() return 0 end,
    }
end
local playerUnits = {
    [0] = {unit(0, 7, 0, 6, 2), unit(0, 8, 1, 4, 5, 3), unit(0, 9, 0, 8, 2)},
    [1] = {unit(1, 131080, 0, 7, 7)},
    [2] = {},
    [3] = {unit(3, 262150, 0, 10, 3)},
}
function unitsAt(x, y)
    local found = {}
    for owner = 0, 3 do
        for _, u in ipairs(playerUnits[owner]) do
            if u:GetX() == x and u:GetY() == y then found[#found + 1] = u end
        end
    end
    if #found == 0 then return nil end
    return mk{Units = function()
        local i = 0
        return function() i = i + 1; return found[i] end
    end}
end
local function findUnit(owner, id)
    for _, u in ipairs(playerUnits[owner] or {}) do
        if u:GetID() == id then return u end
    end
    return nil
end
UnitManager = mk{
    GetUnit = findUnit,
    CanStartOperation = function() return true end,
    RequestOperation = function() end,
}

-- Visibility ------------------------------------------------------------------
-- Both call forms the game accepts: (plotIndex) and (x, y).
local function xy(a, b)
    if b ~= nil then return a, b end
    local p = plots[a + 1]
    if p == nil then return nil end
    return p:GetX(), p:GetY()
end
local function revealed(a, b)
    if CFG.revealed then return true end
    local x, y = xy(a, b)
    return x ~= nil and getPlot(x, y) ~= nil and x <= 8
end
local function visible(a, b)
    if CFG.revealed then return true end
    local x, y = xy(a, b)
    if not revealed(x, y) then return false end
    if distance(x, y, 4, 4) <= 2 then return true end
    for _, u in ipairs(playerUnits[0]) do
        if distance(x, y, u:GetX(), u:GetY()) <= 2 then return true end
    end
    return false
end
PlayersVisibility = {
    [0] = mk{
        IsRevealed = function(_, a, b) return revealed(a, b) end,
        IsVisible = function(_, a, b) return visible(a, b) end,
    },
}

-- Cities and players ----------------------------------------------------------
local function fcity(owner, id, name, x, y, pop)
    local base = city(owner, id, name, x, y, pop, 100)
    local queue = override(base:GetBuildQueue(), {CanProduce = function() return true end})
    return override(base, {
        GetBuildQueue = function() return queue end,
        GetGold = function() return mk{GetPlotPurchaseCost = function() return 50 end} end,
    })
end
playerCities[0] = {fcity(0, 65536, "Roma", 4, 4, 5)}
playerCities[1] = {fcity(1, 131072, "Thebes", 7, 8, 5), fcity(1, 131073, "Memphis", 12, 7, 8)}
playerCities[2] = {}
playerCities[3] = {fcity(3, 262144, "Athens", 11, 2, 20)}

local met = {[1] = true, [2] = true}
-- Catholicism (index 0): founded by Greece, majority in Greece and Egypt.
local majority = {[1] = 0, [3] = 0}

local function fplayer(id, isMajor)
    local base = player(id, isMajor)
    local diplo = override(base:GetDiplomacy(), {
        HasMet = function(_, other) return CFG.revealed or met[other] == true end,
    })
    local techs = override(base:GetTechs(), {
        HasTech = function(_, idx) return CFG.revealed or idx == 1 end,
    })
    -- The game's own check; accepts a row index or a hash.
    local resources = override(base:GetResources(), {
        IsResourceVisible = function(_, key)
            if CFG.revealed then return true end
            for row in GameInfo.Resources() do
                if row.Index == key or row.Hash == key then
                    if not row.PrereqTech then return true end
                    return techs:HasTech(GameInfo.Technologies[row.PrereqTech].Index)
                end
            end
            return false
        end,
    })
    local religion = override(base:GetReligion(), {
        GetReligionTypeCreated = function() return id == 3 and 0 or -1 end,
        GetReligionInMajorityOfCities = function() return majority[id] or -1 end,
    })
    return override(base, {
        GetDiplomacy = function() return diplo end,
        GetTechs = function() return techs end,
        GetReligion = function() return religion end,
        GetResources = function() return resources end,
        GetUnits = function() return mk{
            Members = members(playerUnits[id]),
            FindID = function(_, unitID) return findUnit(id, unitID) end,
        } end,
        -- Geneva's suzerain is Greece, whom we have not met.
        GetInfluence = function() return override(base:GetInfluence(), {
            GetSuzerain = function() return 3 end,
        }) end,
    })
end
Players = {[0] = fplayer(0, true), [1] = fplayer(1, true), [2] = fplayer(2, false), [3] = fplayer(3, true)}

-- A World Congress proposal sent by Greece (not met) about Egypt (met).
local congress = override(Game:GetWorldCongress(), {
    GetProposals = function() return {{SenderID = 3, TargetID = 1, Type = 2, Description = "Aid request"}} end,
})
Game = override(Game, {GetWorldCongress = function() return congress end})

-- District and wonder placement targets: plot indices, as the game returns them.
local function idx(x, y) return y * W + x end
CityManager = override(CityManager, {
    GetOperationTargets = function(_, _, params)
        if params[CityOperationTypes.PARAM_BUILDING_TYPE] ~= nil then
            return {[1] = {idx(5, 4), idx(3, 4), idx(4, 5)}}
        end
        return {[1] = {idx(8, 4), idx(5, 5), idx(3, 3)}}
    end,
    -- Purchasable tiles: one hides Iron, one has Wheat.
    GetCommandTargets = function() return {[1] = {idx(6, 3), idx(7, 3)}} end,
})
"""


@dataclass(frozen=True)
class FogWorld:
    revealed: bool = False


FOGGED = FogWorld()
REVEALED = FogWorld(revealed=True)


def run_fog(code: str, world: FogWorld = FOGGED) -> list[str]:
    """Run ``code`` in the fog world. The sentinel must be last; it is stripped."""
    lua = lua51.LuaRuntime(unpack_returned_tuples=True)
    g = lua.globals()
    lines: list[str] = []
    g.print = lambda *values: lines.append("\t".join(str(v) for v in values))
    empty = lua.table_from({})
    g.MISSING = empty
    g.MISSING_TABLES = lua.table_from({})
    g.MISSING_ROWS = lua.table_from({})
    g.MISSING_ENUMS = lua.table_from({})
    g.TRACKED = lua.table_from({name: True for name in EXPANSION_METHODS})
    g.CFG = lua.table_from({"revealed": world.revealed})
    # One chunk, so the fog world can use the base world's local factories.
    lua.execute(STUB_LUA + "\n" + FOG_LUA)
    lua.execute(code)
    assert lines and lines[-1] == lq.SENTINEL, f"no sentinel, got {lines[-3:]}"
    return lines[:-1]


# Builders checked for fog leaks. Each must give its pre-change output when
# nothing is hidden (see the module docstring for how the fixture was made).
BUILDERS: dict[str, Callable[[], str]] = {
    "settle_advisor": lambda: lq.build_settle_advisor_query(OUR_UNIT),
    "global_settle": lq.build_global_settle_scan,
    "district_advisor": lambda: lq.build_district_advisor_query(
        ROMA_ID, "DISTRICT_CAMPUS"
    ),
    "wonder_advisor": lambda: lq.build_wonder_advisor_query(
        ROMA_ID, "BUILDING_PYRAMIDS"
    ),
    "builder_tasks": lq.build_builder_tasks_query,
    "cities": lq.build_cities_query,
    "map_area": lambda: lq.build_map_area_query(8, 3, 3),
    "threat_scan": lq.build_threat_scan_query,
    "victory_proximity": lq.build_victory_proximity_query,
    "victory_progress": lq.build_victory_progress_query,
    "empire_resources": lq.build_empire_resources_query,
    "strategic_map": lq.build_strategic_map_query,
    "purchasable_tiles": lambda: lq.build_purchasable_tiles_query(ROMA_ID),
    "units": lq.build_units_query,
    "city_states": lq.build_city_states_query,
    "world_congress": lq.build_world_congress_query,
    "attack_fogged": lambda: lq.build_attack_unit(OUR_UNIT, 7, 7),
    "estimate_fogged": lambda: lq.build_combat_estimate_query(OUR_UNIT, 7, 7),
    "city_attack_fogged": lambda: lq.build_city_attack(ROMA_ID, 7, 7),
    "move_diag_unexplored": lambda: lq.build_unit_position_query(OUR_UNIT, 12, 7),
    "found_city_near_unseen": lambda: lq.build_found_city(9),
}


def main() -> None:
    out = {name: run_fog(build(), REVEALED) for name, build in BUILDERS.items()}
    with open(sys.argv[1], "w", encoding="ascii", newline="\n") as f:
        json.dump(out, f, indent=1, ensure_ascii=True)
        f.write("\n")


if __name__ == "__main__":
    main()
