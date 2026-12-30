"""Replay capture: generated Lua, wire parsing, capture class and reader.

The Lua runs under ``lupa`` (Lua 5.1) against a small fake world defined in
this file, so the delta logic is exercised end to end without a game. The
fake proves the script is valid Lua and that its change detection and output
format agree with the parser; it cannot prove the real game exposes every API
the script calls (each optional one is wrapped in pcall for that reason).
"""

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

from civ_mcp import lua as lq
from civ_mcp import replay
from civ_mcp.lua.replay import EVENT_BUFFER_CAP
from civ_mcp.replay_capture import ReplayCapture, snapshot_to_record

lua51 = pytest.importorskip("lupa.lua51")

# ---------------------------------------------------------------------------
# Fake world
# ---------------------------------------------------------------------------

_WORLD = r"""
OUT = {}
function print(s) OUT[#OUT + 1] = tostring(s) end

local W, H = 4, 3
TURN = 10
Game = {
    GetLocalPlayer = function() return 0 end,
    GetCurrentGameTurn = function() return TURN end,
}

local function gtable(rows, col)
    local t = {}
    for i, name in ipairs(rows) do
        local row = { Index = i - 1, IsWonder = (name == "BUILDING_PYRAMIDS"),
            MakeTradeRoute = (name == "UNIT_TRADER") }
        row[col] = name
        t[i - 1] = row
        t[name] = row
    end
    return setmetatable(t, { __call = function()
        local i = -1
        return function()
            i = i + 1
            return t[i]
        end
    end })
end
GameInfo = {
    Terrains = gtable({ "TERRAIN_GRASS", "TERRAIN_OCEAN" }, "TerrainType"),
    Features = gtable({ "FEATURE_FOREST" }, "FeatureType"),
    Resources = gtable({ "RESOURCE_IRON" }, "ResourceType"),
    Improvements = gtable({ "IMPROVEMENT_FARM", "IMPROVEMENT_MINE" }, "ImprovementType"),
    Districts = gtable({ "DISTRICT_CITY_CENTER", "DISTRICT_CAMPUS" }, "DistrictType"),
    Buildings = gtable({ "BUILDING_MONUMENT", "BUILDING_PYRAMIDS" }, "BuildingType"),
    Routes = gtable({ "ROUTE_ANCIENT_ROAD" }, "RouteType"),
    Units = gtable({ "UNIT_SETTLER", "UNIT_WARRIOR", "UNIT_TRADER" }, "UnitType"),
    Religions = gtable({ "RELIGION_PANTHEON" }, "ReligionType"),
    GreatPersonIndividuals = gtable({ "GREAT_PERSON_HYPATIA" }, "GreatPersonIndividualType"),
    Continents = gtable({ "CONTINENT_AFRICA" }, "ContinentType"),
    Leaders = { LEADER_KABUL = { InheritFrom = "LEADER_MINOR_CIV_MILITARISTIC" } },
}
DefenseTypes = { DISTRICT_GARRISON = 0, DISTRICT_OUTER = 1 }

-- Plots: plain data, read through method wrappers
PLOTS = {}
for y = 0, H - 1 do
    for x = 0, W - 1 do
        local d = { terrain = (x == 3) and 1 or 0, feature = -1, resource = -1, improvement = -1,
            pillaged = false, district = -1, wonder = -1, owner = -1, route = -1, hills = false }
        PLOTS[y * W + x] = d
    end
end
local function plotObj(d)
    return {
        IsHills = function() return d.hills end,
        IsMountain = function() return false end,
        IsWater = function() return d.terrain == 1 end,
        IsLake = function() return false end,
        IsCoastalLand = function() return false end,
        IsRiver = function() return false end,
        -- IsWOfRiver / IsNWOfRiver / IsNEOfRiver deliberately absent: must be tolerated
        GetContinentType = function() return 0 end,
        GetTerrainType = function() return d.terrain end,
        GetFeatureType = function() return d.feature end,
        GetResourceType = function() return d.resource end,
        GetImprovementType = function() return d.improvement end,
        IsImprovementPillaged = function() return d.pillaged end,
        GetDistrictType = function() return d.district end,
        GetWonderType = function() return d.wonder end,
        GetOwner = function() return d.owner end,
        GetRouteType = function() return d.route end,
    }
end
Map = {
    GetGridSize = function() return W, H end,
    GetPlot = function(x, y) return plotObj(PLOTS[y * W + x]) end,
}

VISIBLE, REVEALED = {}, {}
PlayersVisibility = { [0] = {
    IsVisible = function(_, idx) return VISIBLE[idx] == true end,
    IsRevealed = function(_, idx) return REVEALED[idx] == true end,
} }

local function members(list)
    return { Members = function()
        local i = 0
        return function()
            i = i + 1
            if list[i] then return i, list[i] end
        end
    end }
end
local function unitObj(u)
    return {
        GetID = function() return u.id end, GetType = function() return u.type end,
        GetX = function() return u.x end, GetY = function() return u.y end,
        GetDamage = function() return u.damage or 0 end, GetMaxDamage = function() return 100 end,
        GetMilitaryFormation = function() return 0 end,
        GetExperience = function() return { GetLevel = function() return u.level or 1 end } end,
        GetReligionType = function() return -1 end,
        -- GetGreatPerson absent: must fall back to -1
    }
end
local function cityObj(c)
    return {
        GetID = function() return c.id end, GetX = function() return c.x end,
        GetY = function() return c.y end, GetPopulation = function() return c.pop end,
        GetName = function() return c.name end, IsCapital = function() return true end,
        GetOriginalOwner = function() return c.orig end, IsOccupied = function() return false end,
        GetReligion = function() return { GetMajorityReligion = function() return -1 end } end,
        GetCulturalIdentity = function() return { GetLoyalty = function() return 99.6 end } end,
        GetDistricts = function() return members({ {
            GetX = function() return c.x end, GetY = function() return c.y end,
            GetType = function() return 0 end, IsComplete = function() return true end,
            IsPillaged = function() return false end,
            GetMaxDamage = function(_, t) return t == 0 and 200 or 100 end,
            GetDamage = function(_, t) return t == 0 and 50 or 0 end,
        } }) end,
        GetTrade = function() return { GetOutgoingRoutes = function() return c.routes or {} end } end,
    }
end

WORLD = {}   -- pid -> { alive, major, barb, civ, leader, units = {}, cities = {}, wars = {} }
Players, PlayerConfigurations = {}, {}
function addPlayer(pid, civ, leader, major)
    local p = { alive = true, major = major, civ = civ, leader = leader, units = {}, cities = {}, wars = {} }
    WORLD[pid] = p
    Players[pid] = {
        IsAlive = function() return p.alive end, WasEverAlive = function() return true end,
        IsMajor = function() return p.major end, IsBarbarian = function() return false end,
        GetUnits = function()
            local objs = {}
            for _, u in ipairs(p.units) do objs[#objs + 1] = unitObj(u) end
            return members(objs)
        end,
        GetCities = function()
            local objs = {}
            for _, c in ipairs(p.cities) do objs[#objs + 1] = cityObj(c) end
            return members(objs)
        end,
        GetDiplomacy = function() return { IsAtWarWith = function(_, o) return p.wars[o] == true end } end,
    }
    PlayerConfigurations[pid] = {
        GetCivilizationTypeName = function() return p.civ end,
        GetLeaderTypeName = function() return p.leader end,
    }
end
UI = { GetPlayerColors = function(pid) return 1000 + pid, 2000 + pid end }

-- Events: record handlers so tests can fire them
HANDLERS = {}
Events = setmetatable({}, { __index = function(_, name)
    if name == "NuclearWeaponDetonated" then return nil end  -- an event this build lacks
    return {
        Add = function(fn) HANDLERS[name] = HANDLERS[name] or {}; table.insert(HANDLERS[name], fn) end,
        Remove = function(fn)
            for i, f in ipairs(HANDLERS[name] or {}) do
                if f == fn then table.remove(HANDLERS[name], i); return end
            end
        end,
    }
end })
function fire(name, ...)
    for _, fn in ipairs(HANDLERS[name] or {}) do fn(...) end
end
CombatResultParameters = { ID = 1, DAMAGE_TO = 2, FINAL_DAMAGE_TO = 3, MAX_HIT_POINTS = 4,
    LOCATION = 5, ATTACKER = 6, DEFENDER = 7, COMBAT_TYPE = 8 }

addPlayer(0, "CIVILIZATION_BABYLON_STK", "LEADER_HAMMURABI", true)
addPlayer(1, "CIVILIZATION_ROME", "LEADER_TRAJAN", true)
addPlayer(2, "CIVILIZATION_KABUL", "LEADER_KABUL", false)
WORLD[0].units = { { id = 65536, type = 1, x = 0, y = 0 }, { id = 131073, type = 0, x = 1, y = 0 } }
WORLD[1].units = { { id = 65536, type = 1, x = 2, y = 2 } }
WORLD[0].cities = { { id = 65536, x = 1, y = 1, pop = 3, name = "LOC_CITY_NAME_BABYLON", orig = 0 } }
PLOTS[5].owner = 0; PLOTS[5].district = 0
PLOTS[4].owner = 0; PLOTS[4].improvement = 0; PLOTS[4].feature = 0
VISIBLE[5] = true; REVEALED[5] = true; REVEALED[4] = true
"""


class World:
    def __init__(self):
        self.lua = lua51.LuaRuntime(unpack_returned_tuples=True)
        self.lua.execute(_WORLD)

    def run(self, code: str) -> list[str]:
        self.lua.execute("OUT = {}")
        self.lua.execute(code)
        out = list(self.lua.globals().OUT.values())
        assert out[-1] == lq.SENTINEL
        return out[:-1]

    def do(self, code: str) -> None:
        self.lua.execute(code)

    def snapshot(self, reset: bool = False) -> lq.ReplaySnapshot:
        snap = lq.parse_replay_snapshot(self.run(lq.build_replay_snapshot(reset)))
        assert snap is not None
        return snap

    def drain(self, ack: int = 0, epoch: str = "") -> lq.ReplayEvents:
        return lq.parse_replay_events_drain(
            self.run(lq.build_replay_events_drain(ack=ack, epoch=epoch))
        )

    def reload(self) -> None:
        """What loading a save does: the game's Lua state starts empty."""
        self.lua.execute("__civmcp_rp = nil; __civmcp_ev = nil; HANDLERS = {}")


@pytest.fixture
def world():
    return World()


# ---------------------------------------------------------------------------
# Snapshot Lua
# ---------------------------------------------------------------------------


class TestSnapshotLua:
    def test_first_call_is_a_full_keyframe(self, world):
        snap = world.snapshot()
        assert snap.is_key
        assert (snap.turn, snap.grid_w, snap.grid_h, snap.local_player) == (10, 4, 3, 0)
        assert snap.defs["units"] == {
            "0": "UNIT_SETTLER",
            "1": "UNIT_WARRIOR",
            "2": "UNIT_TRADER",
        }
        # Only wonders are listed from the buildings table
        assert snap.defs["wonders"] == {"1": "BUILDING_PYRAMIDS"}
        # 4x3 grid, stride 4; column 3 is ocean (terrain 1, water flag 4)
        assert len(snap.static) == 4 * 3 * len(replay.STATIC_FIELDS)
        assert snap.static[3 * 4 : 3 * 4 + 4] == [1, 4, 0, 0]
        assert snap.static[0:4] == [0, 0, 0, 0]

    def test_keyframe_entities(self, world):
        snap = world.snapshot()
        assert snap.set["units"] == {
            "0:65536": [1, 0, 0, 100, 100, 0, 1, -1, -1],
            "0:131073": [0, 1, 0, 100, 100, 0, 1, -1, -1],
            "1:65536": [1, 2, 2, 100, 100, 0, 1, -1, -1],
        }
        city = dict(zip(replay.FIELDS["cities"], snap.set["cities"]["0:65536"]))
        assert city["name"] == "LOC_CITY_NAME_BABYLON"
        assert (city["x"], city["y"], city["pop"]) == (1, 1, 3)
        assert city["loyalty"] == 100  # 99.6 rounded
        assert (city["garrison_hp"], city["garrison_max"]) == (150, 200)
        assert (city["wall_hp"], city["wall_max"]) == (100, 100)
        players = snap.set["players"]
        assert players["0"] == [
            "CIVILIZATION_BABYLON_STK",
            "LEADER_HAMMURABI",
            1,
            0,
            1,
            "",
            1000,
            2000,
        ]
        assert players["2"][5] == "Militaristic"

    def test_only_non_empty_tiles_are_sent(self, world):
        tiles = world.snapshot().set["tiles"]
        assert set(tiles) == {"4", "5"}
        t5 = dict(zip(replay.FIELDS["tiles"], tiles["5"]))
        assert (t5["owner"], t5["district"], t5["district_flags"]) == (0, 0, 1)
        assert t5["visibility"] == 2
        t4 = dict(zip(replay.FIELDS["tiles"], tiles["4"]))
        assert (t4["feature"], t4["improvement"], t4["visibility"]) == (0, 0, 1)

    def test_unchanged_world_gives_an_empty_delta(self, world):
        world.snapshot()
        snap = world.snapshot()
        assert not snap.is_key
        assert snap.set == {} and snap.delete == {}
        assert snap.defs == {} and snap.static == []

    def test_delta_carries_only_changes(self, world):
        world.snapshot()
        world.do(
            """
            TURN = 11
            WORLD[0].units[1].x = 1; WORLD[0].units[1].damage = 30   -- warrior moves, hurt
            table.remove(WORLD[1].units, 1)                           -- Roman warrior dies
            table.remove(WORLD[0].units, 2)                           -- settler founds a city
            table.insert(WORLD[0].cities, { id = 131072, x = 2, y = 0, pop = 1, name = "LOC_X", orig = 0,
                routes = { { TraderUnitID = 7, DestinationCityPlayer = 1, DestinationCityID = 65536 } } })
            table.insert(WORLD[0].units, { id = 7, type = 2, x = 2, y = 0 })   -- the trader on that route
            PLOTS[4].feature = -1                                     -- forest chopped
            PLOTS[4].pillaged = true
            PLOTS[5].owner = -1; PLOTS[5].district = -1; VISIBLE[5] = nil; REVEALED[5] = nil
            WORLD[0].wars[1] = true
            WORLD[2].alive = false
            """
        )
        snap = world.snapshot()
        assert snap.turn == 11 and not snap.is_key
        assert snap.set["units"] == {
            "0:65536": [1, 1, 0, 70, 100, 0, 1, -1, -1],
            "0:7": [2, 2, 0, 100, 100, 0, 1, -1, -1],
        }
        assert sorted(snap.delete["units"]) == ["0:131073", "1:65536"]
        assert list(snap.set["cities"]) == ["0:131072"]
        assert snap.set["routes"] == {"0:7": [131072, 1, 65536]}
        assert snap.set["wars"] == {"0:1": [1]}
        assert snap.set["players"]["2"][4] == 0  # eliminated, still listed
        assert snap.set["tiles"] == {"4": [-1, -1, 0, 1, -1, 0, -1, 0, -1, 1]}
        assert snap.delete["tiles"] == ["5"]  # back to the empty default

    def test_reset_forces_a_keyframe(self, world):
        world.snapshot()
        snap = world.snapshot(reset=True)
        assert snap.is_key
        assert len(snap.set["units"]) == 3 and snap.defs

    def test_large_sets_are_chunked_and_reassembled(self, world):
        world.do(
            "for i = 1, 130 do table.insert(WORLD[1].units,"
            " { id = 200000 + i, type = 1, x = i % 4, y = i % 3 }) end"
        )
        lines = world.run(lq.build_replay_snapshot())
        unit_lines = [ln for ln in lines if ln.startswith("U|")]
        # Lines are packed by length: the game cuts a line near 2,000 chars.
        assert len(unit_lines) > 1
        assert max(len(ln) for ln in lines) <= 1300
        snap = lq.parse_replay_snapshot(lines)
        assert len(snap.set["units"]) == 133

    def test_same_request_run_twice_gives_a_keyframe(self, world):
        # The connection resends a command once after a dead socket. If the
        # first run did execute, its changes must not vanish into a delta
        # against state nobody received.
        world.run(lq.build_replay_snapshot(request_id="a1"))
        world.do("TURN = 11; WORLD[0].units[1].x = 3")
        code = lq.build_replay_snapshot(request_id="a2")
        world.run(code)  # ran, response lost
        snap = lq.parse_replay_snapshot(world.run(code))  # the resend
        assert snap.is_key and snap.defs
        assert snap.set["units"]["0:65536"][1] == 3
        assert len(snap.set["units"]) == 3
        # A new request after that is an ordinary delta again
        nxt = lq.parse_replay_snapshot(
            world.run(lq.build_replay_snapshot(request_id="a3"))
        )
        assert not nxt.is_key and nxt.set == {}

    def test_calls_without_a_request_id_are_plain_deltas(self, world):
        world.snapshot()
        assert not world.snapshot().is_key

    def test_request_id_cannot_break_out_of_the_lua_string(self):
        code = lq.build_replay_snapshot(request_id='a"] os.exit() --')
        assert 'local REQ = "aosexit"' in code

    def test_a_route_ends_when_its_trader_is_gone(self, world):
        # The game keeps the route record after the trader dies or is captured.
        world.do(
            """
            WORLD[0].cities[1].routes = { { TraderUnitID = 7, DestinationCityPlayer = 1, DestinationCityID = 65536 } }
            table.insert(WORLD[0].units, { id = 7, type = 2, x = 0, y = 0 })
            """
        )
        assert list(world.snapshot().set["routes"]) == ["0:7"]
        world.do("table.remove(WORLD[0].units)   -- trader killed; route record stays")
        snap = world.snapshot()
        assert snap.delete["routes"] == ["0:7"]
        assert "routes" not in snap.set

    def test_a_route_without_a_live_trader_is_never_recorded(self, world):
        world.do(
            "WORLD[0].cities[1].routes = { { TraderUnitID = 99, DestinationCityPlayer = 1, DestinationCityID = 65536 } }"
        )
        assert "routes" not in world.snapshot().set


class TestSnapshotParser:
    def test_truncated_output_is_rejected(self, world):
        lines = world.run(lq.build_replay_snapshot())
        assert lines[-1].startswith("DONE|")
        assert lq.parse_replay_snapshot(lines) is not None
        assert lq.parse_replay_snapshot(lines[:-1]) is None
        assert lq.parse_replay_snapshot([]) is None
        assert lq.parse_replay_snapshot(["U|0:1=1,2,3"]) is None

    def _lines(self, world):
        lines = world.run(lq.build_replay_snapshot())
        at = next(i for i, ln in enumerate(lines) if ln.startswith("U|"))
        return lines, at

    def test_entity_cut_short_is_rejected_even_with_done(self, world):
        # The game cuts a long printed line; the DONE line after it survives.
        lines, at = self._lines(world)
        lines[at] = lines[at][:-6]
        assert lines[-1].startswith("DONE|")
        assert lq.parse_replay_snapshot(lines) is None

    def test_wrong_field_count_is_rejected(self, world):
        lines, at = self._lines(world)
        lines[at] += ",7"
        assert lq.parse_replay_snapshot(lines) is None

    def test_damaged_number_is_rejected(self, world):
        lines, at = self._lines(world)
        head, _, tail = lines[at].partition("=")
        lines[at] = head + "=x" + tail[1:]
        assert lq.parse_replay_snapshot(lines) is None

    def test_text_fields_are_not_required_to_be_numbers(self, world):
        snap = world.snapshot()
        assert snap.set["cities"]["0:65536"][3] == "LOC_CITY_NAME_BABYLON"
        assert snap.set["players"]["0"][5] == ""

    def test_missing_line_is_rejected(self, world):
        lines, at = self._lines(world)
        del lines[at]
        assert lq.parse_replay_snapshot(lines) is None

    def test_missing_terrain_row_is_rejected(self, world):
        lines = world.run(lq.build_replay_snapshot())
        lines = [ln for ln in lines if not ln.startswith("ST|1|")]
        assert lq.parse_replay_snapshot(lines) is None

    def test_damaged_removal_and_def_entries_are_rejected(self, world):
        world.snapshot()
        world.do("table.remove(WORLD[1].units, 1)")
        lines = world.run(lq.build_replay_snapshot())
        assert "U-|1:65536" in lines
        assert lq.parse_replay_snapshot(lines).delete["units"] == ["1:65536"]
        bad = [ln + ";" if ln.startswith("U-|") else ln for ln in lines]
        assert lq.parse_replay_snapshot(bad) is None
        key = world.run(lq.build_replay_snapshot(reset=True))
        at = next(i for i, ln in enumerate(key) if ln.startswith("DEF|units|"))
        key[at] = key[at][:-4].rsplit("=", 1)[0]
        assert lq.parse_replay_snapshot(key) is None


# ---------------------------------------------------------------------------
# Event Lua
# ---------------------------------------------------------------------------


class TestEventLua:
    def test_drain_before_install_reports_not_installed(self, world):
        drained = lq.parse_replay_events_drain(
            world.run(lq.build_replay_events_drain())
        )
        assert drained.installed is False and drained.events == []

    def test_install_skips_events_the_game_lacks(self, world):
        hooked = lq.parse_replay_events_install(
            world.run(lq.build_replay_events_install())
        )
        assert "UnitMoved" in hooked and "Combat" in hooked
        assert "NuclearWeaponDetonated" not in hooked

    def test_install_twice_does_not_double_hook(self, world):
        world.run(lq.build_replay_events_install())
        world.run(lq.build_replay_events_install())
        world.do('fire("UnitMoved", 0, 65536, 3, 4, true, 1)')
        drained = lq.parse_replay_events_drain(
            world.run(lq.build_replay_events_drain())
        )
        assert len(drained.events) == 1

    def test_events_round_trip_with_raw_args(self, world):
        world.run(lq.build_replay_events_install())
        world.do(
            """
            fire("UnitMoved", 0, 65536, 3, 4, true, 1)
            TURN = 11
            fire("CityAddedToMap", 1, 131072, 7, 8)
            fire("WonderCompleted", 5, 6, 1, 0, nil, 100.5, "a,b|c;d")
            fire("Combat", { [8] = 2, [5] = { x = 3, y = 4 },
                [6] = { [1] = { player = 0, id = 65536, type = 1 }, [2] = 10, [3] = 40, [4] = 100 },
                [7] = { [1] = { player = 63, id = 9, type = 1 }, [2] = 35, [3] = 100, [4] = 100 } })
            fire("Combat", nil)   -- malformed: recorded with empty args, never throws
            """
        )
        drained = lq.parse_replay_events_drain(
            world.run(lq.build_replay_events_drain())
        )
        assert drained.installed and drained.complete and drained.dropped == 0
        assert drained.events[0] == [1, 10, "UnitMoved", 0, 65536, 3, 4, True, 1]
        assert drained.events[1] == [2, 11, "CityAddedToMap", 1, 131072, 7, 8]
        assert drained.events[2] == [
            3,
            11,
            "WonderCompleted",
            5,
            6,
            1,
            0,
            None,
            100.5,
            "a_b_c_d",
        ]
        assert drained.events[3][2:] == [
            "Combat",
            2,
            3,
            4,
            0,
            65536,
            1,
            10,
            40,
            100,
            63,
            9,
            1,
            35,
            100,
            100,
        ]
        assert drained.events[4][2] == "Combat"
        assert all(v is None for v in drained.events[4][3:])
        # Acknowledged events are discarded, sequence keeps counting
        world.do('fire("UnitMoved", 0, 1, 1, 1)')
        again = world.drain(ack=drained.seq, epoch=drained.epoch)
        assert [e[0] for e in again.events] == [6]

    def _hooked(self, world, n=3):
        world.run(lq.build_replay_events_install())
        world.do(f'for i = 1, {n} do fire("UnitMoved", 0, i, 1, 1) end')

    def test_drain_does_not_clear_until_acknowledged(self, world):
        # "The Lua ran but the response was lost, then the same request ran
        # again": both runs must send the same events.
        self._hooked(world)
        code = lq.build_replay_events_drain()
        lost = world.run(code)
        resent = world.run(code)
        assert lost == resent
        first = lq.parse_replay_events_drain(resent)
        assert [e[0] for e in first.events] == [1, 2, 3] and first.seq == 3
        # The next drain acknowledges; a lost response there is harmless too
        world.do('fire("UnitMoved", 0, 9, 1, 1)')
        code = lq.build_replay_events_drain(ack=first.seq, epoch=first.epoch)
        world.run(code)
        second = lq.parse_replay_events_drain(world.run(code))
        assert [e[0] for e in second.events] == [4]
        assert world.drain(ack=second.seq, epoch=second.epoch).events == []

    def test_acknowledgement_for_another_install_is_ignored(self, world):
        self._hooked(world)
        assert len(world.drain(ack=3, epoch="someoneelse").events) == 3
        # ...as is one beyond anything this install ever sent
        epoch = world.drain().epoch
        assert len(world.drain(ack=99, epoch=epoch).events) == 3
        # ...and an older one than what is already acknowledged
        assert len(world.drain(ack=2, epoch=epoch).events) == 1
        assert len(world.drain(ack=1, epoch=epoch).events) == 1

    def test_reinstall_after_a_reload_starts_a_new_epoch(self, world):
        self._hooked(world)
        old = world.drain()
        world.reload()
        assert world.drain(ack=old.seq, epoch=old.epoch).installed is False
        self._hooked(world, n=5)
        new = world.drain(ack=old.seq, epoch=old.epoch)  # stale acknowledgement
        assert new.epoch != old.epoch
        assert [e[0] for e in new.events] == [1, 2, 3, 4, 5]

    def test_announced_count_must_match(self, world):
        # A cut EV line with the DONE line intact is not a complete drain.
        self._hooked(world, n=200)
        lines = world.run(lq.build_replay_events_drain())
        assert lines[0].startswith("EVSTATE|1|200|0|200|")
        assert lines[-1] == "DONE"
        ev = [i for i, ln in enumerate(lines) if ln.startswith("EV|")]
        assert len(ev) > 1 and max(len(ln) for ln in lines) <= 1300
        assert lq.parse_replay_events_drain(lines).complete is True
        cut = list(lines)
        cut[ev[0]] = cut[ev[0]][:400].rsplit(";", 1)[0]  # whole entries missing
        assert lq.parse_replay_events_drain(cut).complete is False
        torn = list(lines)
        torn[ev[0]] = torn[ev[0]].rsplit(",", 3)[0]  # last entry lost its tail
        torn[ev[0]] = torn[ev[0]].rsplit(";", 1)[0] + ";x"
        assert lq.parse_replay_events_drain(torn).complete is False
        assert lq.parse_replay_events_drain(lines[:-1]).complete is False
        del cut[ev[1]]
        assert lq.parse_replay_events_drain(cut).complete is False

    def test_one_event_cannot_exceed_a_printed_line(self, world):
        world.run(lq.build_replay_events_install())
        world.do('fire("UnitMoved", string.rep("x", 5000), 1)')
        lines = world.run(lq.build_replay_events_drain())
        assert max(len(ln) for ln in lines) <= 1100
        assert lq.parse_replay_events_drain(lines).complete is True

    def test_dropped_events_are_reported_once(self, world):
        world.run(lq.build_replay_events_install())
        world.do(
            f'for i = 1, {EVENT_BUFFER_CAP + 25} do fire("UnitMoved", 0, i, 1, 1) end'
        )
        first = world.drain()
        assert (len(first.events), first.dropped) == (EVENT_BUFFER_CAP, 25)
        # Unacknowledged, the buffer is still full: these 5 are dropped too
        world.do('for i = 1, 5 do fire("UnitMoved", 0, i, 1, 1) end')
        second = world.drain(ack=first.seq, epoch=first.epoch)
        assert (second.events, second.dropped) == ([], 5)
        world.do('fire("UnitMoved", 0, 1, 1, 1)')
        third = world.drain(ack=second.seq, epoch=second.epoch)
        assert (len(third.events), third.dropped) == (1, 0)
        assert third.events[0][0] == EVENT_BUFFER_CAP + 31

    def test_buffer_cap_counts_dropped(self, world):
        world.run(lq.build_replay_events_install())
        world.do(
            f'for i = 1, {EVENT_BUFFER_CAP + 25} do fire("UnitMoved", 0, i, 1, 1) end'
        )
        drained = lq.parse_replay_events_drain(
            world.run(lq.build_replay_events_drain())
        )
        assert len(drained.events) == EVENT_BUFFER_CAP
        assert drained.dropped == 25


# ---------------------------------------------------------------------------
# Capture class
# ---------------------------------------------------------------------------


class FakeEmitter:
    def __init__(self):
        self.records = []
        self.reject_next = False

    async def emit(self, event_type, data):
        assert event_type == "replay"
        if self.reject_next:  # what TelemetryEmitter returns on a failed write
            self.reject_next = False
            return False
        # Records must survive a JSON round trip unchanged
        self.records.append(json.loads(json.dumps(data)))
        return True


class WorldConn:
    """GameConnection stand-in that runs the Lua in the fake world."""

    def __init__(self, world):
        self.world = world
        self.fail_next = False
        self.truncate_next = False
        # Text that marks a command whose first response is lost: it runs,
        # the socket dies, and the connection sends it again (connection.py).
        self.lose_response = None
        # (line prefix, function) applied to the next matching output line
        self.damage_next = None
        self.calls = []

    async def execute_write(self, code, timeout=5.0):
        self.calls.append(code)
        if self.fail_next:
            self.fail_next = False
            raise ConnectionError("gone")
        if self.lose_response and self.lose_response in code:
            self.lose_response = None
            self.world.run(code)
        lines = self.world.run(code)
        if self.truncate_next:
            self.truncate_next = False
            return lines[: len(lines) // 2]
        if self.damage_next:
            prefix, fn = self.damage_next
            for i, ln in enumerate(lines):
                if ln.startswith(prefix):
                    lines[i] = fn(ln)
                    self.damage_next = None
                    break
        return lines


def _run(coro):
    return asyncio.run(coro)


class TestReplayCapture:
    def test_disabled_does_nothing(self, world):
        emitter, conn = FakeEmitter(), WorldConn(world)
        cap = ReplayCapture(emitter)
        assert _run(cap.capture(conn)) is False
        assert conn.calls == [] and emitter.records == []

    def test_keyframe_then_delta(self, world):
        emitter, conn = FakeEmitter(), WorldConn(world)
        cap = ReplayCapture(emitter, enabled=True)
        assert _run(cap.capture(conn)) is True
        world.do("TURN = 11; WORLD[0].units[1].x = 2")
        assert _run(cap.capture(conn)) is True
        key, delta = emitter.records
        assert key["key"] is True and key["v"] == replay.SCHEMA_VERSION
        assert key["grid"] == [4, 3]
        assert key["fields"]["units"] == list(replay.FIELDS["units"])
        assert delta["key"] is False and "defs" not in delta and "static" not in delta
        assert delta["units"] == {"set": {"0:65536": [1, 2, 0, 100, 100, 0, 1, -1, -1]}}
        assert "tiles" not in delta and "cities" not in delta

    def test_failure_makes_the_next_capture_a_keyframe(self, world):
        emitter, conn = FakeEmitter(), WorldConn(world)
        cap = ReplayCapture(emitter, enabled=True)
        _run(cap.capture(conn))
        conn.fail_next = True
        assert _run(cap.capture(conn)) is False
        _run(cap.capture(conn))
        assert [r["key"] for r in emitter.records] == [True, True]

    def test_truncated_output_makes_the_next_capture_a_keyframe(self, world):
        emitter, conn = FakeEmitter(), WorldConn(world)
        cap = ReplayCapture(emitter, enabled=True)
        _run(cap.capture(conn))
        world.do("WORLD[0].units[1].x = 3")
        conn.truncate_next = True
        assert _run(cap.capture(conn)) is False
        _run(cap.capture(conn))
        assert [r["key"] for r in emitter.records] == [True, True]
        # The change the lost delta carried is in the recovery keyframe
        assert emitter.records[1]["units"]["set"]["0:65536"][1] == 3

    def test_events_install_then_attach(self, world):
        emitter, conn = FakeEmitter(), WorldConn(world)
        cap = ReplayCapture(emitter, enabled=True, events=True)
        _run(cap.capture(conn))
        assert "UnitMoved" in emitter.records[0]["events_hooked"]
        world.do('fire("UnitMoved", 0, 65536, 1, 0)')
        _run(cap.capture(conn))
        assert emitter.records[1]["events"] == [[1, 10, "UnitMoved", 0, 65536, 1, 0]]
        _run(cap.capture(conn))
        assert "events" not in emitter.records[2]

    def test_damaged_entity_makes_the_next_capture_a_keyframe(self, world):
        emitter, conn = FakeEmitter(), WorldConn(world)
        cap = ReplayCapture(emitter, enabled=True)
        _run(cap.capture(conn))
        world.do("WORLD[0].units[1].x = 3")
        conn.damage_next = ("U|", lambda ln: ln[:-4])  # DONE line survives
        assert _run(cap.capture(conn)) is False
        assert len(emitter.records) == 1
        assert _run(cap.capture(conn)) is True
        assert emitter.records[1]["key"] is True
        assert emitter.records[1]["units"]["set"]["0:65536"][1] == 3

    def test_snapshot_sent_twice_is_recorded_as_a_keyframe(self, world):
        emitter, conn = FakeEmitter(), WorldConn(world)
        cap = ReplayCapture(emitter, enabled=True)
        _run(cap.capture(conn))
        world.do("TURN = 11; WORLD[0].units[1].x = 3")
        conn.lose_response = "META|"
        assert _run(cap.capture(conn)) is True
        rec = emitter.records[1]
        assert rec["key"] is True and rec["units"]["set"]["0:65536"][1] == 3
        state = list(replay.states(emitter.records))[-1]
        assert state.get("units", "0:65536")["x"] == 3
        # Each capture carries its own request id
        ids = [c.split('local REQ = "')[1].split('"')[0] for c in conn.calls]
        assert len(set(ids)) == len(ids) and all(ids)

    def test_event_drain_sent_twice_loses_nothing(self, world):
        emitter, conn = FakeEmitter(), WorldConn(world)
        cap = ReplayCapture(emitter, enabled=True, events=True)
        _run(cap.capture(conn))
        world.do('fire("UnitMoved", 0, 65536, 1, 0)')
        conn.lose_response = "EVSTATE|"
        _run(cap.capture(conn))
        assert [e[0] for e in emitter.records[1]["events"]] == [1]
        world.do('fire("UnitMoved", 0, 65536, 2, 0)')
        conn.lose_response = "EVSTATE|"
        _run(cap.capture(conn))
        assert [e[0] for e in emitter.records[2]["events"]] == [2]

    def test_incomplete_event_drain_is_sent_again(self, world):
        emitter, conn = FakeEmitter(), WorldConn(world)
        cap = ReplayCapture(emitter, enabled=True, events=True)
        _run(cap.capture(conn))
        world.do('for i = 1, 3 do fire("UnitMoved", 0, i, 1, 0) end')
        conn.damage_next = ("EV|", lambda ln: ln.rsplit(";", 1)[0])
        assert _run(cap.capture(conn)) is True
        assert "events" not in emitter.records[1]
        assert emitter.records[1]["events_truncated"] is True
        _run(cap.capture(conn))
        assert [e[0] for e in emitter.records[2]["events"]] == [1, 2, 3]
        assert "events_truncated" not in emitter.records[2]

    def test_unwritten_record_keeps_keyframe_and_events_pending(self, world):
        emitter, conn = FakeEmitter(), WorldConn(world)
        cap = ReplayCapture(emitter, enabled=True, events=True)
        _run(cap.capture(conn))
        world.do(
            'TURN = 11; WORLD[0].units[1].x = 3; fire("UnitMoved", 0, 65536, 3, 0)'
        )
        emitter.reject_next = True
        assert _run(cap.capture(conn)) is False
        assert cap.captures == 1 and len(emitter.records) == 1
        world.do('TURN = 12; fire("UnitMoved", 0, 131073, 1, 1)')
        assert _run(cap.capture(conn)) is True
        rec = emitter.records[1]
        # Not a delta against the record that never reached the file
        assert rec["key"] is True and rec["units"]["set"]["0:65536"][1] == 3
        # and the events that record carried were not discarded
        assert [e[0] for e in rec["events"]] == [1, 2]

    def test_first_unwritten_record_is_retried_as_a_keyframe(self, world):
        emitter, conn = FakeEmitter(), WorldConn(world)
        cap = ReplayCapture(emitter, enabled=True)
        emitter.reject_next = True
        assert _run(cap.capture(conn)) is False
        assert cap.due and cap.captures == 0
        assert _run(cap.capture(conn)) is True
        assert emitter.records[0]["key"] is True

    def test_due_at_start_and_after_a_reload(self, world):
        emitter, conn = FakeEmitter(), WorldConn(world)
        cap = ReplayCapture(emitter, enabled=True, events=True)
        assert cap.due
        _run(cap.capture(conn))
        assert not cap.due
        world.do('TURN = 11; fire("UnitMoved", 0, 65536, 1, 0)')
        _run(cap.capture(conn))
        # restart_and_load / load_game_save in the same server process
        world.do("TURN = 9")
        world.reload()
        cap.mark_reloaded()
        assert cap.due
        assert _run(cap.capture(conn)) is True
        assert not cap.due
        loaded = emitter.records[2]
        assert loaded["key"] is True and loaded["turn"] == 9
        assert "UnitMoved" in loaded["events_hooked"]
        # Events of the first resumed turn are recorded, from sequence 1
        world.do('fire("UnitMoved", 0, 65536, 2, 0); TURN = 10')
        _run(cap.capture(conn))
        assert emitter.records[3]["events"] == [[1, 9, "UnitMoved", 0, 65536, 2, 0]]
        assert [r["turn"] for r in replay.canonical(emitter.records)] == [9, 10]

    def test_mark_reloaded_forces_a_keyframe_even_if_lua_state_survived(self, world):
        emitter, conn = FakeEmitter(), WorldConn(world)
        cap = ReplayCapture(emitter, enabled=True)
        _run(cap.capture(conn))
        cap.mark_reloaded()
        _run(cap.capture(conn))
        assert emitter.records[1]["key"] is True

    def test_disabled_capture_is_never_due(self, world):
        cap = ReplayCapture(FakeEmitter())
        cap.mark_reloaded()
        assert not cap.due


class TestEmitterAcknowledgement:
    """TelemetryEmitter.emit reports whether the local file took the event."""

    def _emitter(self, tmp_path, *extra):
        from civ_mcp.telemetry import LocalSink, TelemetryEmitter

        emitter = TelemetryEmitter()
        local = LocalSink(tmp_path)
        emitter.add_sink(local)
        for sink in extra:
            emitter.add_sink(sink)
        emitter.start(run_id="r1", metadata={})
        emitter.bind_game("CIV", 7)
        return emitter, local

    def test_written_record_is_accepted(self, tmp_path):
        emitter, _ = self._emitter(tmp_path)
        assert _run(emitter.emit("replay", {"turn": 1, "key": True})) is True
        assert len(replay.load(tmp_path / "replay_CIV_7_r1.jsonl")) == 1

    def test_failed_local_write_is_reported(self, tmp_path, monkeypatch):
        emitter, local = self._emitter(tmp_path)

        def full(event_type, data):
            raise OSError("disk full")

        monkeypatch.setattr(local, "_write_sync", full)
        assert _run(emitter.emit("replay", {"turn": 1, "key": True})) is False

    def test_failure_of_another_sink_is_not(self, tmp_path):
        class Broken:
            def start(self, run_id, metadata): ...
            def bind_game(self, civ, seed): ...
            async def close(self): ...
            async def emit(self, event_type, data):
                raise OSError("upload failed")

        emitter, _ = self._emitter(tmp_path, Broken())
        assert _run(emitter.emit("replay", {"turn": 1, "key": True})) is True

    def test_capture_through_the_real_emitter(self, tmp_path, monkeypatch, world):
        emitter, local = self._emitter(tmp_path)
        conn = WorldConn(world)
        cap = ReplayCapture(emitter, enabled=True)
        write = local._write_sync
        monkeypatch.setattr(local, "_write_sync", lambda *a: 1 / 0)
        assert _run(cap.capture(conn)) is False
        monkeypatch.setattr(local, "_write_sync", write)
        world.do("TURN = 11")
        assert _run(cap.capture(conn)) is True
        world.do("TURN = 12")
        assert _run(cap.capture(conn)) is True
        recs = replay.load(tmp_path / "replay_CIV_7_r1.jsonl", raw=True)
        assert [(r["turn"], r["key"]) for r in recs] == [(11, True), (12, False)]


# ---------------------------------------------------------------------------
# Probe script
# ---------------------------------------------------------------------------


def _probe():
    path = Path(__file__).resolve().parents[1] / "scripts" / "replay_event_probe.py"
    spec = importlib.util.spec_from_file_location("replay_event_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProbeConn(WorldConn):
    """Records line lengths; answers the visibility query the world lacks."""

    def __init__(self, world):
        super().__init__(world)
        self.longest = 0

    async def execute_write(self, code, timeout=5.0):
        if "VIS|" in code:
            return ["GRID|4|3", "VIS|0000", "VIS|0200", "VIS|0000"]
        lines = await super().execute_write(code, timeout)
        self.longest = max([self.longest, *map(len, lines)])
        return lines


class TestProbeScript:
    COMBAT = (
        'fire("Combat", { [8] = 2, [5] = { x = 1, y = 1 },'
        " [6] = { [1] = { player = 0, id = 6553600 + i, type = 100 },"
        " [2] = 100, [3] = 100, [4] = 100 },"
        " [7] = { [1] = { player = 63, id = 6553600 + i, type = 100 },"
        " [2] = 100, [3] = 100, [4] = 100 } })"
    )

    def test_report_lines_stay_under_the_print_limit(self, world, capsys):
        probe = _probe()
        assert not hasattr(probe, "_PEEK_LUA")
        world.run(lq.build_replay_events_install())
        world.do(f"for i = 1, 120 do {self.COMBAT} end")
        conn = ProbeConn(world)
        _run(probe._report(conn, keep=True))
        out = capsys.readouterr().out
        assert "120 events" in out and "TRUNCATED" not in out
        # 40 of these events on one line would be about 2,700 characters
        assert 0 < conn.longest <= 1300
        # --keep left the buffer alone; a plain report then clears it
        assert len(world.drain().events) == 120
        _run(probe._report(conn, keep=False))
        assert "120 events" in capsys.readouterr().out
        epoch = world.drain().epoch
        assert world.drain(ack=0, epoch=epoch).events == []


# ---------------------------------------------------------------------------
# Reader
# ---------------------------------------------------------------------------


def _game(world) -> list[dict]:
    """Three captured turns from the fake world, as records."""
    recs = [snapshot_to_record(world.snapshot())]
    world.do("TURN = 11; WORLD[0].units[1].x = 1; PLOTS[4].improvement = 1")
    recs.append(snapshot_to_record(world.snapshot()))
    world.do("TURN = 12; table.remove(WORLD[1].units, 1); PLOTS[6].owner = 0")
    recs.append(snapshot_to_record(world.snapshot()))
    return json.loads(json.dumps(recs))


class TestReader:
    def test_fields_match_what_the_lua_emits(self, world):
        snap = world.snapshot()
        for kind, entities in snap.set.items():
            for values in entities.values():
                assert len(values) == len(replay.FIELDS[kind]), kind
        assert set(lq.replay.KIND_TAGS.values()) == set(replay.FIELDS)
        assert list(replay.EMPTY_TILE) == [-1, -1, -1, 0, -1, 0, -1, -1, -1, 0]

    def test_playback_and_seek(self, world):
        recs = _game(world)
        turns = [(s.turn, len(s.entities["units"])) for s in replay.states(recs)]
        assert turns == [(10, 3), (11, 3), (12, 2)]
        at11 = replay.state_at(recs, 11)
        assert at11.get("units", "0:65536")["x"] == 1
        assert at11.get("tiles", 4)["improvement"] == 1
        assert at11.name("tiles", "improvement", 1) == "IMPROVEMENT_MINE"
        assert at11.name("units", "type", 1) == "UNIT_WARRIOR"
        assert at11.tile_xy(6) == (2, 1) and at11.tile_index(2, 1) == 6
        assert at11.terrain(3, 0)["terrain"] == 1
        # A tile never mentioned reads as the empty default, not None
        assert at11.get("tiles", 0)["owner"] == -1
        assert replay.state_at(recs, 9) is None
        assert replay.state_at(recs, 99).turn == 12
        # state_at returns a copy: later playback does not disturb it
        assert "1:65536" in at11.entities["units"]

    def test_change_log_and_timeline(self, world):
        recs = _game(world)
        unit_changes = list(replay.changes(recs, "units"))
        assert [(r["turn"], r["key"], r["op"]) for r in unit_changes[3:]] == [
            (11, "0:65536", "set"),
            (12, "1:65536", "del"),
        ]
        track = replay.timeline(recs, "units", "0:65536")
        assert [(r["turn"], r["x"]) for r in track] == [(10, 0), (11, 1)]
        tile6 = replay.timeline(recs, "tiles", 6)
        assert [(r["turn"], r["owner"]) for r in tile6] == [(12, 0)]

    def test_presence_is_one_row_per_entity_per_turn(self, world):
        rows = list(replay.presence(_game(world), "units"))
        assert len(rows) == 3 + 3 + 2
        assert {r["turn"] for r in rows} == {10, 11, 12}
        assert set(rows[0]) == {"turn", "key", *replay.FIELDS["units"]}

    def test_keyframe_mid_stream_is_not_reported_as_mass_change(self, world):
        recs = _game(world)
        world.do("TURN = 13; WORLD[0].units[1].x = 2")
        recs.append(json.loads(json.dumps(snapshot_to_record(world.snapshot(True)))))
        assert recs[-1]["key"] is True
        late = [r for r in replay.changes(recs, "units") if r["turn"] == 13]
        assert [(r["key"], r["op"], r["x"]) for r in late] == [("0:65536", "set", 2)]

    def test_canonical_drops_the_abandoned_branch_after_a_reload(self):
        def rec(turn, key, x):
            body = {"turn": turn, "key": key, "units": {"set": {"0:1": [1, x, 0]}}}
            return body

        raw = [
            rec(1, True, 0),
            rec(2, False, 1),
            rec(3, False, 2),
            rec(2, True, 9),  # reloaded the turn-2 save
            rec(3, False, 8),
        ]
        kept = replay.canonical(raw)
        assert [(r["turn"], r["key"]) for r in kept] == [
            (1, True),
            (2, True),
            (3, False),
        ]
        assert [s.entities["units"]["0:1"][1] for s in replay.states(kept)] == [0, 9, 8]
        # A delta with no keyframe before it cannot be applied
        assert replay.canonical([rec(5, False, 1), rec(6, True, 2)]) == [
            rec(6, True, 2)
        ]

    def test_load_skips_torn_lines(self, tmp_path, world):
        recs = _game(world)
        path = tmp_path / "replay_x.jsonl"
        text = "\n".join(json.dumps(r) for r in recs) + '\n{"turn": 13, "key": fal'
        path.write_text(text, encoding="utf-8")
        assert [r["turn"] for r in replay.load(path)] == [10, 11, 12]

    def test_load_skips_deltas_that_depend_on_a_torn_record(self, tmp_path, world):
        recs = _game(world)  # 10 key, 11 delta, 12 delta
        world.do("TURN = 13; WORLD[0].units[1].x = 2")
        recs.append(json.loads(json.dumps(snapshot_to_record(world.snapshot(True)))))
        world.do("TURN = 14; WORLD[0].units[1].x = 3")
        recs.append(json.loads(json.dumps(snapshot_to_record(world.snapshot()))))
        lines = [json.dumps(r) for r in recs]
        lines[1] = lines[1][: len(lines[1]) // 2]  # turn 11 torn mid-file
        path = tmp_path / "replay_x.jsonl"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        loaded = replay.load(path)
        # Turn 12's delta would be applied to turn 10's state: skipped until
        # the turn-13 keyframe
        assert [(r["turn"], r["key"]) for r in loaded] == [
            (10, True),
            (13, True),
            (14, False),
        ]
        assert replay.state_at(loaded, 12).turn == 10
        assert replay.state_at(loaded, 14).get("units", "0:65536")["x"] == 3
        # raw keeps every readable record, as written
        assert [r["turn"] for r in replay.load(path, raw=True)] == [10, 12, 13, 14]

    def test_load_treats_a_non_record_line_as_missing(self, tmp_path):
        path = tmp_path / "replay_x.jsonl"
        path.write_text(
            '{"turn": 1, "key": true}\n[1, 2]\n{"turn": 2, "key": false}\n'
            '\n{"turn": 3, "key": true}\n',
            encoding="utf-8",
        )
        assert [r["turn"] for r in replay.load(path)] == [1, 3]

    def test_presence_for_tiles_is_sparse_unless_filled(self, world):
        recs = _game(world)  # tile 6 becomes owned on turn 12
        sparse = list(replay.presence(recs, "tiles"))
        assert [(r["turn"], r["key"]) for r in sparse] == [
            (10, "4"),
            (10, "5"),
            (11, "4"),
            (11, "5"),
            (12, "4"),
            (12, "5"),
            (12, "6"),
        ]
        full = list(replay.presence(recs, "tiles", fill_tiles=True))
        assert len(full) == 3 * 4 * 3  # every tile, every turn
        assert [r["key"] for r in full[:12]] == [str(i) for i in range(12)]
        empty = dict(zip(replay.FIELDS["tiles"], replay.EMPTY_TILE))
        assert full[0] == {"turn": 10, "key": "0", **empty}
        by = {(r["turn"], r["key"]): r for r in full}
        assert by[(11, "6")]["owner"] == -1 and by[(12, "6")]["owner"] == 0
        assert by[(10, "5")]["district"] == 0
        # Counting over the full table now sees unowned tiles too
        assert sum(1 for r in full if r["turn"] == 12 and r["owner"] == -1) == 9
        # A tile that returns to the default stays in the filled table
        world.do("TURN = 13; PLOTS[6].owner = -1")
        recs.append(json.loads(json.dumps(snapshot_to_record(world.snapshot()))))
        last = [r for r in replay.presence(recs, "tiles", fill_tiles=True)]
        assert {r["key"] for r in last if r["turn"] == 13} == {
            str(i) for i in range(12)
        }
        # fill_tiles does nothing for other kinds
        assert list(replay.presence(recs, "units", fill_tiles=True)) == list(
            replay.presence(recs, "units")
        )

    def test_events_projection(self):
        recs = [
            {"turn": 5, "key": True},
            {"turn": 6, "key": False, "events": [[1, 5, "UnitMoved", 0, 7, 3, 4]]},
        ]
        assert list(replay.events(recs)) == [
            {
                "seq": 1,
                "turn": 5,
                "captured_turn": 6,
                "event": "UnitMoved",
                "args": [0, 7, 3, 4],
            }
        ]


class TestAppendStartsOnAFreshLine:
    def test_a_record_after_a_torn_write_is_still_readable(self, tmp_path):
        from civ_mcp.telemetry import _append_jsonl

        path = tmp_path / "replay.jsonl"
        _append_jsonl(path, '{"turn":1,"key":true}')
        with open(path, "ab") as f:
            f.write(b'{"turn":2,"ke')  # a write that failed part-way
        _append_jsonl(path, '{"turn":3,"key":true}')
        lines = path.read_text().splitlines()
        assert lines == [
            '{"turn":1,"key":true}',
            '{"turn":2,"ke',
            '{"turn":3,"key":true}',
        ]

    def test_a_clean_file_gets_no_blank_lines(self, tmp_path):
        from civ_mcp.telemetry import _append_jsonl

        path = tmp_path / "log.jsonl"
        for i in range(3):
            _append_jsonl(path, str(i))
        assert path.read_bytes() == b"0\n1\n2\n"
