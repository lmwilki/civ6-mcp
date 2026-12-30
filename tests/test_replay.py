"""Replay capture: generated Lua, wire parsing, capture class and reader.

The Lua runs under ``lupa`` (Lua 5.1) against a small fake world defined in
this file, so the delta logic is exercised end to end without a game. The
fake proves the script is valid Lua and that its change detection and output
format agree with the parser; it cannot prove the real game exposes every API
the script calls (each optional one is wrapped in pcall for that reason).
"""

import asyncio
import json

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
        local row = { Index = i - 1, IsWonder = (name == "BUILDING_PYRAMIDS") }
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
            PLOTS[4].feature = -1                                     -- forest chopped
            PLOTS[4].pillaged = true
            PLOTS[5].owner = -1; PLOTS[5].district = -1; VISIBLE[5] = nil; REVEALED[5] = nil
            WORLD[0].wars[1] = true
            WORLD[2].alive = false
            """
        )
        snap = world.snapshot()
        assert snap.turn == 11 and not snap.is_key
        assert snap.set["units"] == {"0:65536": [1, 1, 0, 70, 100, 0, 1, -1, -1]}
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


class TestSnapshotParser:
    def test_truncated_output_is_rejected(self, world):
        lines = world.run(lq.build_replay_snapshot())
        assert lines[-1] == "DONE"
        assert lq.parse_replay_snapshot(lines[:-1]) is None
        assert lq.parse_replay_snapshot([]) is None
        assert lq.parse_replay_snapshot(["U|0:1=1,2,3"]) is None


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
        # Buffer is cleared, sequence keeps counting
        world.do('fire("UnitMoved", 0, 1, 1, 1)')
        again = lq.parse_replay_events_drain(world.run(lq.build_replay_events_drain()))
        assert [e[0] for e in again.events] == [6]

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

    async def emit(self, event_type, data):
        assert event_type == "replay"
        # Records must survive a JSON round trip unchanged
        self.records.append(json.loads(json.dumps(data)))


class WorldConn:
    """GameConnection stand-in that runs the Lua in the fake world."""

    def __init__(self, world):
        self.world = world
        self.fail_next = False
        self.truncate_next = False
        self.calls = []

    async def execute_write(self, code, timeout=5.0):
        self.calls.append(code)
        if self.fail_next:
            self.fail_next = False
            raise ConnectionError("gone")
        lines = self.world.run(code)
        if self.truncate_next:
            self.truncate_next = False
            return lines[: len(lines) // 2]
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
