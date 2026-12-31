"""The co-pilot's Lua, run under lupa against a small fake game.

The fake world is a 6 x 4 map:

    player 0  us (Netherlands), owns a city at (1, 1)
    player 1  Egypt, met, owns a city at (4, 1) on a revealed tile and one
              at (5, 3) on a tile we have never revealed
    player 2  Persia, not met, owns the revealed tile (3, 2) and a city there
    player 5  Geneva, a met city-state, owns (2, 0)

Row 3 and column 5 are unrevealed; (0..2, 0..1) is in view right now.
"""

from __future__ import annotations

import pytest
from lupa import lua51

from civ_mcp.copilot import fog, queries

STUB = r"""
local W, H = 6, 4
OWNERS = { ["1,1"] = 0, ["0,1"] = 0, ["4,1"] = 1, ["5,3"] = 1, ["3,2"] = 2, ["2,0"] = 5 }
TERRAIN = { ["0,0"] = 16, ["1,1"] = 0, ["4,1"] = 4, ["3,2"] = 6 }
local function revealed(x, y) return x <= 4 and y <= 2 end
local function visible(x, y) return x <= 2 and y <= 1 end

Locale = { Lookup = function(s) return s end }
ExposedMembers = {}
Events = setmetatable({}, { __index = function(t, k)
    if k == "CivicChanged" then return nil end  -- an event this ruleset lacks
    local e = { handlers = {} }
    e.Add = function(f) table.insert(e.handlers, f) end
    rawset(t, k, e)
    return e
end })
function fire(name) for _, f in ipairs(Events[name].handlers) do f() end end

TURN = 206
Game = {
    GetLocalPlayer = function() return 0 end,
    GetCurrentGameTurn = function() return TURN end,
    GetEras = function() return { GetCurrentEra = function() return 2 end } end,
}
GameConfiguration = { GetValue = function() return 1793322117 end }

local function rows(list)
    return setmetatable(list, { __call = function()
        local i = 0
        return function() i = i + 1 return list[i] end
    end })
end
GameInfo = {
    Eras = { [2] = { Name = "Atomic Era" } },
    Technologies = { [7] = { Name = "Computers" } },
    Civics = { [3] = { Name = "Cold War" } },
    Units = rows({ { Hash = 11, Name = "Settler" } }),
    Buildings = rows({ { Hash = 22, Name = "Research Lab" } }),
    Districts = rows({ { Hash = 33, Name = "Spaceport" } }),
    Projects = rows({}),
}

local function city(id, name, x, y, pop, hash, turns)
    return {
        GetID = function() return id end,
        GetName = function() return name end,
        GetX = function() return x end,
        GetY = function() return y end,
        GetPopulation = function() return pop end,
        GetBuildQueue = function() return {
            GetSize = function() return hash and 1 or 0 end,
            GetCurrentProductionTypeHash = function() return hash or 0 end,
            GetTurnsLeft = function() return turns or -1 end,
            RemoveAt = function() error("the co-pilot must not edit a queue") end,
        } end,
        GetCulturalIdentity = function() return {
            GetLoyalty = function() return 59.1 end,
            GetLoyaltyPerTurn = function() return -6.5 end,
        } end,
    }
end
local function members(list) return { Members = function() return ipairs(list) end } end

MET = { [1] = true, [5] = true }
WAR = { [63] = true }
local function player(pid, major, cities)
    return {
        IsAlive = function() return true end,
        IsMajor = function() return major end,
        IsTurnActive = function() return true end,
        GetCities = function()
            local list = members(cities)
            list.GetCapitalCity = function() return cities[2] end
            return list
        end,
        GetDiplomacy = function() return {
            HasMet = function(_, other) return MET[other] == true end,
            IsAtWarWith = function(_, other) return WAR[other] == true end,
        } end,
        GetTechs = function() return {
            GetResearchingTech = function() return 7 end,
            GetTurnsToResearch = function() return 2 end,
        } end,
        GetCulture = function() return {
            GetProgressingCivic = function() return -1 end,
            GetTurnsLeftOnCurrentCivic = function() return -1 end,
        } end,
    }
end
Players = {
    [0] = player(0, true, {
        city(65536, "Amsterdam", 1, 1, 26, nil, nil),
        city(131073, "Nij|megen", 0, 1, 17, 33, 2),
    }),
    [1] = player(1, true, { city(1, "Thebes", 4, 1, 9), city(2, "Memphis", 5, 3, 4) }),
    [2] = player(2, true, { city(3, "Pasargadae", 3, 2, 7) }),
    [5] = player(5, false, { city(4, "Geneva", 2, 0, 3) }),
    [63] = player(63, false, {}),
}
local names = { [0] = "Netherlands", [1] = "Egypt", [2] = "Persia", [5] = "Geneva" }
PlayerConfigurations = {}
for pid, name in pairs(names) do
    PlayerConfigurations[pid] = {
        GetCivilizationShortDescription = function() return name end,
        GetLeaderName = function() return "Leader of " .. name end,
        GetCivilizationTypeName = function() return "CIVILIZATION_" .. name:upper() end,
    }
end
PlayersVisibility = { [0] = {
    IsRevealed = function(_, x, y) return revealed(x, y) end,
    IsVisible = function(_, x, y) return visible(x, y) end,
} }
Map = {
    GetGridSize = function() return W, H end,
    GetPlot = function(x, y)
        if x < 0 or y < 0 or x >= W or y >= H then return nil end
        local key = x .. "," .. y
        return {
            GetTerrainType = function() return TERRAIN[key] or 3 end,
            GetOwner = function() return OWNERS[key] or -1 end,
        }
    end,
}
"""


@pytest.fixture
def game():
    lua = lua51.LuaRuntime(unpack_returned_tuples=True)
    lines: list[str] = []
    lua.globals().print = lambda *v: lines.append("\t".join(str(x) for x in v))
    lua.execute(STUB)

    def run(code: str) -> list[str]:
        lines.clear()
        lua.execute(code)
        assert lines and lines[-1] == "---END---"
        return lines[:-1]

    run.lua = lua
    return run


def test_tick_without_and_with_hooks(game):
    tick = queries.parse_tick(game(queries.build_tick_query()))
    assert tick == queries.Tick(206, 0, "1793322117", True, -1, -1)

    assert queries.parse_install_hooks(game(queries.build_install_hooks())) == (
        "installed",
        len(queries.HOOK_EVENTS) - 1,  # CivicChanged does not exist here
    )
    tick = queries.parse_tick(game(queries.build_tick_query()))
    assert (tick.hooks_version, tick.events) == (queries.HOOKS_VERSION, 0)

    game.lua.execute('fire("EndTurnBlockingChanged") fire("NotificationAdded")')
    assert queries.parse_tick(game(queries.build_tick_query())).events == 2


def test_installing_hooks_twice_adds_no_second_handler(game):
    game(queries.build_install_hooks())
    again = queries.parse_install_hooks(game(queries.build_install_hooks()))
    assert again == ("present", 0)
    game.lua.execute('fire("NotificationAdded")')
    assert queries.parse_tick(game(queries.build_tick_query())).events == 1


def test_hooks_come_back_after_the_game_drops_them(game):
    game(queries.build_install_hooks())
    game.lua.execute("ExposedMembers = {}")  # a restarted game
    assert queries.parse_tick(game(queries.build_tick_query())).hooks_version == -1
    again = queries.parse_install_hooks(game(queries.build_install_hooks()))
    assert again[0] == "installed"


def test_empire_query(game):
    e = queries.parse_empire(game(queries.build_empire_query()))
    assert (e.civ, e.leader) == ("Netherlands", "Leader of Netherlands")
    assert e.civ_type == "CIVILIZATION_NETHERLANDS"
    assert (e.turn, e.era, e.turn_active) == (206, "Atomic Era", True)
    assert (e.research, e.research_turns) == ("Computers", 2)
    assert (e.civic, e.civic_turns) == ("", -1)
    idle, busy = e.cities
    assert (idle.name, idle.producing, idle.turns_left) == ("Amsterdam", "", -1)
    # A "|" in a name cannot shift the fields.
    assert (busy.name, busy.producing, busy.turns_left) == ("Nij/megen", "Spaceport", 2)
    assert (busy.x, busy.y, busy.population) == (0, 1, 17)
    assert (busy.loyalty, busy.loyalty_per_turn) == (59.1, -6.5)
    assert (idle.capital, busy.capital) == (False, True)
    assert e.at_war_with == [63]


def test_map_respects_fog(game):
    m = queries.parse_map(game(queries.build_map_query()))
    assert (m.width, m.height) == (6, 4)
    assert len(m.terrain) == len(m.owners) == 4
    assert all(len(r) == 6 for r in m.terrain + m.owners)

    # Never revealed: no terrain, no owner.
    assert m.terrain[3] == "??????"
    assert all(row[5] == "?" for row in m.terrain)
    assert m.owners[3] == "......"
    assert m.revealed == 15

    # In view is upper case, revealed but out of sight lower case.
    assert m.terrain[0][0] == "Q"  # ocean, visible
    assert m.terrain[1][1] == "A"  # grass, visible
    assert m.terrain[1][4] == "e"  # plains hills, fogged
    assert m.terrain[2][3] == "g"  # desert, fogged

    slots = {p.name: p for p in m.players}
    assert set(slots) == {"Netherlands", "Egypt", "Geneva"}  # Persia is unmet
    assert slots["Netherlands"].kind == "me"
    assert slots["Egypt"].kind == "major"
    assert slots["Geneva"].kind == "minor"
    assert m.owners[1][1] == slots["Netherlands"].slot
    assert m.owners[1][4] == slots["Egypt"].slot
    assert m.owners[0][2] == slots["Geneva"].slot
    # Land of a player we have not met is owned by "someone".
    assert m.owners[2][3] == queries.UNKNOWN_OWNER

    # Ours, and met players' cities on revealed tiles: Thebes is out of sight
    # at (4, 1), and is listed because the game's own banner refresh shows a
    # city on any revealed plot. Not Memphis (never revealed) and not
    # Pasargadae (owner not met, which is stricter than the game).
    assert m.terrain[1][4].islower()
    assert {c.name for c in m.cities} == {"Amsterdam", "Nij/megen", "Thebes", "Geneva"}


def test_map_full_knowledge_switch(game):
    """The gloves-off branch works, and is not what the daemon asks for."""
    m = queries.parse_map(game(queries.build_map_query(full_knowledge=True)))
    assert "?" not in "".join(m.terrain)
    assert {c.name for c in m.cities} >= {"Memphis", "Pasargadae"}
    assert queries.UNKNOWN_OWNER not in "".join(m.owners)

    assert fog.full_knowledge() is False
    assert "local FULL = false" in queries.build_map_query(fog.full_knowledge())


def test_map_lines_fit_the_tuner(game):
    """A huge map still prints lines the game will not cut."""
    game.lua.execute(
        "Map.GetGridSize = function() return 106, 66 end "
        "local plot = { GetTerrainType = function() return 3 end, "
        "GetOwner = function() return -1 end } "
        "Map.GetPlot = function() return plot end "
        "PlayersVisibility[0].IsRevealed = function() return true end"
    )
    lines = game(queries.build_map_query())
    assert max(len(line) for line in lines) <= queries.MAX_LINE + 20
    m = queries.parse_map(lines)
    assert (m.width, m.height, len(m.terrain)) == (106, 66, 66)


def test_parse_map_rejects_a_short_reply():
    assert queries.parse_map(["MAPDIM|4|2", "MAPT|0|aaaa", "MAPO|0|...."]) is None
    assert queries.parse_map([]) is None


def test_no_query_acts_on_the_game():
    forbidden = (
        "RequestOperation",
        "RequestCommand",
        "RequestAction",
        "LookAtPlot",
        "SelectUnit",
        "Dismiss(",
        "RemoveAt",
        "SetHide",
        "UI.",
        "Network.",
    )
    for lua in (
        queries.build_tick_query(),
        queries.build_install_hooks(),
        queries.build_empire_query(),
        queries.build_map_query(),
    ):
        assert not [word for word in forbidden if word in lua]
