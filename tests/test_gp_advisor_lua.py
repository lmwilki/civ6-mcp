"""Execute the get_gp_advisor Lua against a minimal fake game.

In current game versions the rows of ``GameInfo.Units`` have no
``GreatPersonClass`` column; a great person's class is only in
``GameInfo.GreatPersonClasses``, keyed by ``UnitType``. The stub below
models that, so these tests fail if the advisor reads the class from the
Units row alone.
"""

import pytest

lua51 = pytest.importorskip("lupa.lua51")

from civ_mcp.lua._helpers import SENTINEL
from civ_mcp.lua.great_people import (
    build_gp_advisor_query,
    parse_gp_advisor_response,
)

UNIT_ID = 7

GAME_STUB = """
local function rows(list, key)
    local byKey = {}
    for i, r in ipairs(list) do
        r.Index = i - 1
        byKey[r[key]] = r
    end
    return setmetatable({}, {
        __call = function()
            local i = 0
            return function() i = i + 1; return list[i] end
        end,
        __index = function(_, k)
            if type(k) == "number" then return list[k + 1] end
            return byKey[k]
        end,
    })
end

GameInfo = {
    Units = rows({
        -- No GreatPersonClass column, as in current game versions.
        {UnitType = "UNIT_GREAT_SCIENTIST"},
        {UnitType = "UNIT_WARRIOR"},
        -- A row that does carry the column (older data or a mod).
        {UnitType = "UNIT_LEGACY_ENGINEER", GreatPersonClass = "GREAT_PERSON_CLASS_ENGINEER"},
    }, "UnitType"),
    GreatPersonClasses = rows({
        {GreatPersonClassType = "GREAT_PERSON_CLASS_SCIENTIST", UnitType = "UNIT_GREAT_SCIENTIST"},
    }, "GreatPersonClassType"),
    Districts = rows({
        {DistrictType = "DISTRICT_CAMPUS"},
        {DistrictType = "DISTRICT_INDUSTRIAL_ZONE"},
    }, "DistrictType"),
    Yields = rows({
        {YieldType = "YIELD_FOOD"},
        {YieldType = "YIELD_PRODUCTION"},
        {YieldType = "YIELD_SCIENCE"},
    }, "YieldType"),
    Buildings = rows({}, "BuildingType"),
}

Locale = {Lookup = function(s) return s end}
Game = {GetLocalPlayer = function() return 0 end}

local gp = {
    GetActionCharges = function() return 1 end,
    GetActivationHighlightPlots = function() return {42} end,
}
local unit = {
    GetType = function() return UNIT_TYPE_INDEX end,
    GetName = function() return "Test Great Person" end,
    GetX = function() return 5 end,
    GetY = function() return 6 end,
    GetGreatPerson = function() return gp end,
}
UnitManager = {
    GetUnit = function(_, id) if id == UNIT_ID then return unit end return nil end,
}

-- One city, with a campus and an industrial zone on plot 42.
local district = {GetX = function() return 8 end, GetY = function() return 6 end}
local city = {
    GetName = function() return "Roma" end,
    GetID = function() return 65536 end,
    GetYield = function(_, idx) return 10 + idx end,
    GetDistricts = function() return {
        HasDistrict = function() return true end,
        GetDistrict = function() return district end,
    } end,
}
Players = {[0] = {
    GetCities = function() return {Members = function() return ipairs({city}) end} end,
}}
Map = {
    GetPlot = function() return {GetIndex = function() return 42 end} end,
    GetPlotDistance = function() return 3 end,
}
"""


def run_advisor(unit_type: str) -> list[str]:
    lua = lua51.LuaRuntime(unpack_returned_tuples=True)
    g = lua.globals()
    lines: list[str] = []
    g.print = lambda *values: lines.append("\t".join(str(v) for v in values))
    g.UNIT_ID = UNIT_ID
    lua.execute(GAME_STUB)
    g.UNIT_TYPE_INDEX = g.GameInfo.Units[unit_type].Index
    lua.execute(build_gp_advisor_query(UNIT_ID))
    assert lines and lines[-1] == SENTINEL, lines
    return lines[:-1]


def test_class_is_looked_up_in_great_person_classes() -> None:
    result = parse_gp_advisor_response(run_advisor("UNIT_GREAT_SCIENTIST"))

    assert result is not None
    assert result.gp_class == "GREAT_PERSON_CLASS_SCIENTIST"
    assert result.target_district == "DISTRICT_CAMPUS"
    assert result.charges == 1
    [city] = result.cities
    assert (city.city_name, city.can_activate, city.distance) == ("Roma", True, 3)
    assert city.city_yield == 12  # YIELD_SCIENCE has index 2


def test_class_column_on_the_unit_row_is_still_used() -> None:
    result = parse_gp_advisor_response(run_advisor("UNIT_LEGACY_ENGINEER"))

    assert result is not None
    assert result.gp_class == "GREAT_PERSON_CLASS_ENGINEER"
    assert result.target_district == "DISTRICT_INDUSTRIAL_ZONE"


def test_unit_that_is_not_a_great_person_is_rejected() -> None:
    assert run_advisor("UNIT_WARRIOR") == ["ERR:NOT_A_GREAT_PERSON"]
