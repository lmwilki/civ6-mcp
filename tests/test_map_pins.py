"""Map pins: generated Lua, parsers, ownership tracking, narration and tools.

The Lua runs under ``lupa`` (Lua 5.1) against a small stand-in for the game's
``PlayerConfigurations`` / pin objects defined in this file. That proves the
chunks are valid Lua, that they follow the base game's call sequence and that
their output agrees with the parsers. It cannot prove the real game behaves
like the stand-in — ``scripts/map_pin_probe.py`` is for that.
"""

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest
from test_lua_escaping import HOSTILE, lua_skeleton

from civ_mcp import lua as lq
from civ_mcp import narrate as nr
from civ_mcp import pins
from civ_mcp.game_state import GameState
from civ_mcp.lua._helpers import SENTINEL

lua51 = pytest.importorskip("lupa.lua51")

# ---------------------------------------------------------------------------
# Stand-in game
# ---------------------------------------------------------------------------

_WORLD = r"""
OUT = {}
function print(s) OUT[#OUT + 1] = tostring(s) end

PINS = {}          -- id -> { id, x, y, name, icon, vis }
NEXT_ID = 0
BROADCASTS = 0
CALLS = {}         -- names of mutating calls, in order
UI_TOUCHED = 0

local function note(name) CALLS[#CALLS + 1] = name end

function pinObj(d)
    return {
        GetID = function() return d.id end,
        GetPlayerID = function() return 0 end,
        GetHexX = function() return d.x end,
        GetHexY = function() return d.y end,
        GetName = function() return d.name end,
        GetIconName = function() return d.icon end,
        GetVisibility = function() return d.vis end,
        IsVisible = function(_, pid) return d.vis == pid end,
        SetName = function(_, n) note("SetName") d.name = n end,
        SetIconName = function(_, n) note("SetIconName") d.icon = n end,
        SetVisibility = function(_, v) note("SetVisibility") d.vis = v end,
    }
end
PIN_FACTORY = pinObj

CFG = {
    GetCivilizationTypeName = function() return "CIVILIZATION_ROME" end,
    GetMapPins = function()
        local t = {}
        for id, d in pairs(PINS) do t[id] = PIN_FACTORY(d) end
        return t
    end,
    -- like the game: returns the pin on the tile, creating it if absent
    GetMapPin = function(_, x, y)
        for _, d in pairs(PINS) do
            if d.x == x and d.y == y then return PIN_FACTORY(d) end
        end
        note("GetMapPin")
        local d = { id = NEXT_ID, x = x, y = y, name = nil, icon = "ICON_MAP_PIN_CIRCLE", vis = -1 }
        NEXT_ID = NEXT_ID + 1
        PINS[d.id] = d
        return PIN_FACTORY(d)
    end,
    DeleteMapPin = function(_, id) note("DeleteMapPin") PINS[id] = nil end,
}
PlayerConfigurations = { [0] = CFG }
LOCAL = 0
Game = { GetLocalPlayer = function() return LOCAL end }
GameConfiguration = { GetValue = function() return 4242 end }
Map = { GetGridSize = function() return 10, 8 end }
Network = { BroadcastPlayerInfo = function() note("Broadcast") BROADCASTS = BROADCASTS + 1 end }

local function rows(list)
    local t = {}
    for _, r in ipairs(list) do t[#t + 1] = r end
    return setmetatable(t, { __call = function()
        local i = 0
        return function() i = i + 1 return t[i] end
    end })
end
GameInfo = {
    Districts = { DISTRICT_CAMPUS = {}, DISTRICT_CITY_CENTER = {} },
    Buildings = { BUILDING_PYRAMIDS = {} },
    Units = { UNIT_SETTLER = {} },
    Improvements = rows({ { Icon = "ICON_IMPROVEMENT_MINE" } }),
}
-- anything that would move the camera or open a screen
local function touched() UI_TOUCHED = UI_TOUCHED + 1 end
UI = setmetatable({}, { __index = function() return touched end })
LuaEvents = setmetatable({}, { __index = function() return touched end })
UIManager = setmetatable({}, { __index = function() return touched end })

-- extras the live probe reads
Players = { [0] = { GetCities = function() return { GetCapitalCity = function()
    return { GetX = function() return 5 end, GetY = function() return 4 end }
end } end } }
HANDLERS = {}
Events = { PlayerInfoChanged = {
    Add = function(fn) HANDLERS[#HANDLERS + 1] = fn end,
    Remove = function(fn)
        for i, f in ipairs(HANDLERS) do if f == fn then table.remove(HANDLERS, i) end end
    end,
} }
local rawBroadcast = Network.BroadcastPlayerInfo
Network.BroadcastPlayerInfo = function()
    rawBroadcast()
    for _, fn in ipairs(HANDLERS) do fn(0) end
end

function addPin(x, y, name, icon)
    local d = { id = NEXT_ID, x = x, y = y, name = name, icon = icon or "ICON_MAP_PIN_CIRCLE", vis = 0 }
    NEXT_ID = NEXT_ID + 1
    PINS[d.id] = d
    return d.id
end
"""


class World:
    def __init__(self):
        self.lua = lua51.LuaRuntime(unpack_returned_tuples=True)
        self.lua.execute(_WORLD)

    def run(self, code: str) -> list[str]:
        self.lua.execute("OUT = {}")
        self.lua.execute(code)
        out = list(self.lua.globals().OUT.values())
        assert out and out[-1] == SENTINEL, out
        assert all(len(line) <= 1200 for line in out)
        return out[:-1]

    def add(self, x, y, name, icon="ICON_MAP_PIN_CIRCLE") -> int:
        return self.lua.globals().addPin(x, y, name, icon)

    def pins(self) -> dict[int, tuple]:
        out = {}
        for pid, d in self.lua.globals().PINS.items():
            out[pid] = (d.x, d.y, d.name, d.icon)
        return out

    def calls(self) -> list[str]:
        return list(self.lua.globals().CALLS.values())

    @property
    def broadcasts(self) -> int:
        return self.lua.globals().BROADCASTS

    @property
    def ui_touched(self) -> int:
        return self.lua.globals().UI_TOUCHED

    def list(self) -> lq.MapPinList:
        return lq.parse_list_pins_response(self.run(lq.build_list_pins_query()))


@pytest.fixture
def world():
    return World()


def _set(world, specs, **kw) -> lq.PinBatchResult:
    return lq.parse_pin_batch_response(world.run(lq.build_set_pins(specs, **kw)))


def _pin(x, y, label="Campus +4", icon="ICON_DISTRICT_CAMPUS", expect=None):
    spec = {"x": x, "y": y, "name": lq.pin_name(label), "icon": icon}
    if expect is not None:
        spec["expect_id"] = expect
    return spec


# ---------------------------------------------------------------------------
# Labels and icons
# ---------------------------------------------------------------------------


class TestLabels:
    def test_name_carries_the_marker(self):
        assert lq.pin_name("Campus +4") == "~ Campus +4"
        assert lq.pin_name("") == "~"
        assert lq.is_marked_name("~ Campus +4") and lq.is_marked_name("~")
        assert not lq.is_marked_name("Campus") and not lq.is_marked_name("~Campus")
        assert lq.pin_label("~ Campus +4") == "Campus +4"
        assert lq.pin_label("Iron here") == "Iron here"

    def test_longest_label_fits_the_games_own_limit(self):
        label = "x" * lq.MAX_PIN_LABEL
        assert len(lq.pin_name(label)) == lq.MAX_PIN_NAME == 20

    def test_output_format_characters_are_replaced(self):
        assert lq.sanitize_pin_label("a|b") == "a/b"
        assert lq.sanitize_pin_label("a\nb\tc\r\nd") == "a b c d"
        assert lq.sanitize_pin_label("  a \x00 b\x7f ") == "a b"
        assert lq.sanitize_pin_label(None) == ""

    def test_too_long_is_rejected_not_cut(self):
        with pytest.raises(ValueError, match="limit is 18"):
            lq.sanitize_pin_label("x" * 19)

    def test_non_text_is_rejected(self):
        with pytest.raises(ValueError):
            lq.sanitize_pin_label(5)


class TestIcons:
    def test_stock_list_matches_the_game_file(self):
        # Base/Assets/UI/Icons/Icons_MapPins.xml, in atlas order
        assert [n.removeprefix("ICON_MAP_PIN_") for n in lq.STOCK_PIN_ICONS] == (
            "STRENGTH RANGED BOMBARD DISTRICT CHARGES DEFENSE MOVEMENT NO PLUS "
            "CIRCLE TRIANGLE SUN SQUARE DIAMOND"
        ).split()

    @pytest.mark.parametrize(
        "given,full",
        [
            (None, "ICON_MAP_PIN_CIRCLE"),
            ("", "ICON_MAP_PIN_CIRCLE"),
            ("circle", "ICON_MAP_PIN_CIRCLE"),
            ("ICON_MAP_PIN_SUN", "ICON_MAP_PIN_SUN"),
            ("map_pin_sun", "ICON_MAP_PIN_SUN"),
            ("city", "ICON_DISTRICT_CITY_CENTER"),
            ("wonder", "ICON_DISTRICT_WONDER"),
            ("goody_hut", "ICON_NOTIFICATION_DISCOVER_GOODY_HUT"),
            ("DISTRICT_CAMPUS", "ICON_DISTRICT_CAMPUS"),
            ("icon_district_campus", "ICON_DISTRICT_CAMPUS"),
            ("ICON_BUILDING_PYRAMIDS", "ICON_BUILDING_PYRAMIDS"),
            ("ICON_IMPROVEMENT_MINE", "ICON_IMPROVEMENT_MINE"),
            ("UNIT_SETTLER", "ICON_UNIT_SETTLER"),
        ],
    )
    def test_accepted_forms(self, given, full):
        assert lq.normalize_pin_icon(given) == full

    @pytest.mark.parametrize(
        "bad",
        ["star", "ICON_TECH_POTTERY", "ICON_DISTRICT_", "campus", 7, *HOSTILE],
    )
    def test_everything_else_is_rejected_with_the_valid_choices(self, bad):
        with pytest.raises(ValueError, match="circle, triangle") as e:
            lq.normalize_pin_icon(bad)
        assert "ICON_DISTRICT_<x>" in str(e.value)


# ---------------------------------------------------------------------------
# Escaping: nothing an agent sends can change the generated program
# ---------------------------------------------------------------------------


class TestEscaping:
    BENIGN = lua_skeleton(lq.build_set_pins([_pin(1, 1, "ZZZ")]))[0]

    @pytest.mark.parametrize("payload", HOSTILE)
    def test_hostile_name_cannot_change_structure(self, payload):
        lua = lq.build_set_pins([{"x": 1, "y": 1, "name": payload, "icon": "circle"}])
        skeleton, strings = lua_skeleton(lua)
        assert skeleton == self.BENIGN
        assert payload in strings
        assert "\x00" not in lua

    @pytest.mark.parametrize("payload", HOSTILE)
    def test_hostile_label_through_the_tool_path(self, payload, world):
        try:
            (req,) = pins.parse_pin_requests([{"x": 1, "y": 1, "label": payload}])
        except ValueError:
            return  # too long once cleaned
        lua = lq.build_set_pins([_pin(1, 1, req.label, req.icon)])
        assert lua_skeleton(lua)[0] == self.BENIGN
        result = lq.parse_pin_batch_response(world.run(lua))
        assert [s.ok for s in result.sets] == [True]
        # one pin, named exactly marker + cleaned label, and nothing else ran
        assert list(world.pins().values()) == [
            (1, 1, lq.pin_name(req.label), "ICON_MAP_PIN_CIRCLE")
        ]
        assert "|" not in req.label and "\n" not in req.label

    @pytest.mark.parametrize("payload", HOSTILE)
    @pytest.mark.parametrize("field", ["x", "y", "icon", "expect_id"])
    def test_hostile_values_in_other_fields_are_rejected(self, field, payload):
        spec = {"x": 1, "y": 1, "name": "~ a", "icon": "circle", "expect_id": 3}
        spec[field] = payload
        with pytest.raises(ValueError):
            lq.build_set_pins([spec])

    @pytest.mark.parametrize("payload", HOSTILE)
    def test_hostile_ids_and_coords_are_rejected(self, payload):
        for build in (
            lambda: lq.build_remove_pins(ids=[payload]),
            lambda: lq.build_remove_pins(ids=[(1, payload, 2)]),
            lambda: lq.build_remove_pins(coords=[(payload, 2)]),
            lambda: lq.build_clear_pins([payload]),
            lambda: lq.build_set_pins([], remove=[payload]),
        ):
            with pytest.raises(ValueError):
                build()

    def test_wrong_shapes_are_rejected(self):
        for bad in ("[]", {"x": 1}, [["x", 1]], [None], 5):
            with pytest.raises(ValueError):
                lq.build_set_pins(bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            lq.build_set_pins([{"x": 1, "y": 1, "name": 5, "icon": "circle"}])
        with pytest.raises(ValueError):
            lq.build_set_pins([{"x": -1, "y": 1, "name": "a", "icon": "circle"}])
        with pytest.raises(ValueError):
            lq.build_remove_pins(ids=[-1])
        with pytest.raises(ValueError):
            lq.build_remove_pins(coords=[(1, 2, 3)])
        with pytest.raises(ValueError, match="limit 60"):
            lq.build_set_pins([_pin(i, 0) for i in range(61)])

    @pytest.mark.parametrize("payload", HOSTILE)
    def test_hostile_tool_fields_never_reach_lua(self, payload):
        for field in ("x", "y", "icon"):
            item = {"x": 1, "y": 1, "label": "a"}
            item[field] = payload
            with pytest.raises(ValueError, match="no pins were placed"):
                pins.parse_pin_requests([item])
        # a key is only ever written to the registry file
        try:
            (req,) = pins.parse_pin_requests([{"x": 1, "y": 1, "key": payload}])
        except ValueError:
            return
        assert payload.strip() == req.key


# ---------------------------------------------------------------------------
# Lua: list / set / remove against the stand-in
# ---------------------------------------------------------------------------


class TestListLua:
    def test_empty(self, world):
        listing = world.list()
        assert listing.pins == []
        assert (listing.player_id, listing.width, listing.height) == (0, 10, 8)

    def test_pins_sorted_by_id_with_all_fields(self, world):
        world.add(3, 4, "Iron here", "ICON_MAP_PIN_SUN")
        world.add(1, 2, "~ Campus +4", "ICON_DISTRICT_CAMPUS")
        a, b = world.list().pins
        assert (a.id, a.x, a.y, a.name, a.icon) == (
            0,
            3,
            4,
            "Iron here",
            "ICON_MAP_PIN_SUN",
        )
        assert (b.id, b.name, b.visibility, b.visible) == (1, "~ Campus +4", 0, True)

    def test_unnamed_pin_and_awkward_names(self, world):
        world.add(1, 1, None)
        world.add(2, 2, "a|b\nc")
        a, b = world.list().pins
        assert a.name == ""
        assert b.name == "a b c"  # cannot break the line format

    def test_listing_changes_nothing(self, world):
        world.add(1, 1, "x")
        world.list()
        assert world.calls() == [] and world.broadcasts == 0 and world.ui_touched == 0

    @pytest.mark.parametrize(
        "sabotage,missing",
        [
            ("CFG.GetMapPins = nil", "PlayerConfiguration.GetMapPins"),
            ("Map.GetGridSize = nil", "Map.GetGridSize"),
            ("PlayerConfigurations = nil", "PlayerConfigurations"),
            (
                "PIN_FACTORY = function(d) local p = pinObj(d) p.GetIconName = nil return p end",
                "MapPin.GetIconName",
            ),
        ],
    )
    def test_missing_api_is_a_clear_error(self, world, sabotage, missing):
        world.add(1, 1, "x")
        world.lua.execute(sabotage)
        lines = world.run(lq.build_list_pins_query())
        assert lines[0].startswith("ERR:PIN_API_MISSING|")
        with pytest.raises(ValueError, match=missing.replace(".", r"\.")):
            lq.parse_list_pins_response(lines)

    def test_no_local_player(self, world):
        world.lua.execute("LOCAL = -1")
        with pytest.raises(ValueError, match="no local player"):
            world.list()

    def test_optional_methods_may_be_absent(self, world):
        world.add(1, 1, "x")
        world.lua.execute(
            "PIN_FACTORY = function(d) local p = pinObj(d) "
            "p.GetVisibility = nil p.IsVisible = nil return p end"
        )
        (pin,) = world.list().pins
        assert pin.visibility == -99 and pin.visible is True

    def test_truncated_output_is_an_error_not_an_empty_list(self):
        with pytest.raises(ValueError, match="no summary"):
            lq.parse_list_pins_response(["PIN|0|1|1|ICON_MAP_PIN_CIRCLE|0|1|x"])


class TestSetLua:
    def test_create_follows_the_games_sequence(self, world):
        result = _set(world, [_pin(3, 4)])
        (s,) = result.sets
        assert (s.ok, s.created, s.index, s.x, s.y) == (True, True, 0, 3, 4)
        assert (s.name, s.icon) == ("~ Campus +4", "ICON_DISTRICT_CAMPUS")
        # MapPinPopup.lua: GetMapPin -> SetName, SetIconName, SetVisibility
        # -> Network.BroadcastPlayerInfo
        assert world.calls() == [
            "GetMapPin",
            "SetName",
            "SetIconName",
            "SetVisibility",
            "Broadcast",
        ]
        assert world.list().pins[0].visibility == 0  # the local player's id
        assert result.complete and result.broadcast and result.changes == 1

    def test_batch_is_one_chunk_with_one_broadcast(self, world):
        result = _set(world, [_pin(x, 1, f"p{x}", "circle") for x in range(5)])
        assert [s.ok for s in result.sets] == [True] * 5
        assert [s.index for s in result.sets] == [0, 1, 2, 3, 4]
        assert world.broadcasts == 1
        assert world.calls()[-1] == "Broadcast"
        assert len(world.pins()) == 5

    def test_never_touches_camera_or_ui(self, world):
        _set(world, [_pin(3, 4)], remove=[])
        world.run(lq.build_remove_pins(coords=[(3, 4)]))
        assert world.ui_touched == 0

    def test_update_needs_the_expected_id(self, world):
        mine = world.add(3, 4, "~ old", "ICON_MAP_PIN_SUN")
        result = _set(world, [_pin(3, 4, "new", "circle", expect=mine)])
        (s,) = result.sets
        assert (s.ok, s.created, s.id) == (True, False, mine)
        assert world.pins() == {mine: (3, 4, "~ new", "ICON_MAP_PIN_CIRCLE")}
        assert "SetVisibility" not in world.calls()  # only set on creation
        assert "GetMapPin" not in world.calls()

    def test_occupied_tile_is_left_alone(self, world):
        theirs = world.add(3, 4, "Iron here", "ICON_MAP_PIN_SUN")
        for expect in (None, theirs + 7):
            result = _set(world, [_pin(3, 4, expect=expect)])
            (s,) = result.sets
            assert (s.ok, s.error) == (False, "OCCUPIED")
            assert s.detail.startswith(f"{theirs} Iron here")
        assert world.pins() == {theirs: (3, 4, "Iron here", "ICON_MAP_PIN_SUN")}
        assert world.broadcasts == 0

    def test_off_map_and_unknown_icon_are_per_pin_errors(self, world):
        result = _set(
            world,
            [
                _pin(10, 1),
                _pin(1, 8),
                _pin(1, 1, icon="ICON_DISTRICT_NOPE"),
                _pin(2, 2, icon="ICON_UNIT_SETTLER"),
                _pin(3, 3, icon="ICON_IMPROVEMENT_MINE"),
                _pin(4, 4, icon="ICON_BUILDING_PYRAMIDS"),
                _pin(5, 5, icon="goody_hut"),
            ],
        )
        assert [(s.ok, s.error) for s in result.sets] == [
            (False, "OFF_MAP"),
            (False, "OFF_MAP"),
            (False, "BAD_ICON"),
            (True, ""),
            (True, ""),
            (True, ""),
            (True, ""),
        ]
        assert result.sets[0].detail == "map is 10x8"
        assert result.sets[2].detail == "ICON_DISTRICT_NOPE"
        assert len(world.pins()) == 4 and world.broadcasts == 1

    def test_move_places_the_new_pin_then_removes_the_old(self, world):
        old = world.add(1, 1, "~ site", "ICON_MAP_PIN_SUN")
        result = _set(world, [_pin(2, 2, "site")], remove=[(old, 1, 1, 0)])
        assert [(r.status, r.id) for r in result.removals] == [("OK", old)]
        assert world.calls()[0] == "GetMapPin" and "DeleteMapPin" in world.calls()
        assert [(x, y) for x, y, *_ in world.pins().values()] == [(2, 2)]
        assert world.broadcasts == 1

    def test_move_keeps_the_old_pin_when_the_new_one_fails(self, world):
        old = world.add(1, 1, "~ site", "ICON_MAP_PIN_SUN")
        stale = world.add(3, 3, "~ stale")
        result = _set(
            world,
            [_pin(2, 2, "site", icon="ICON_DISTRICT_NOPE")],
            remove=[(old, 1, 1, 0), (stale, 3, 3)],
        )
        assert [s.error for s in result.sets] == ["BAD_ICON"]
        assert [(r.status, r.id) for r in result.removals] == [
            ("SKIPPED", old),
            ("OK", stale),  # not tied to a set: removed regardless
        ]
        assert list(world.pins()) == [old]

    def test_failed_edit_rolls_back_the_blank_pin(self, world):
        world.lua.execute(
            "PIN_FACTORY = function(d) local p = pinObj(d) "
            "p.SetIconName = function() error('boom') end return p end"
        )
        result = _set(world, [_pin(3, 4)])
        (s,) = result.sets
        assert (s.ok, s.error) == (False, "LUA") and "boom" in s.detail
        assert world.pins() == {}
        assert result.complete

    @pytest.mark.parametrize(
        "sabotage,missing",
        [
            ("Network.BroadcastPlayerInfo = nil", "Network.BroadcastPlayerInfo"),
            ("Network = nil", "Network.BroadcastPlayerInfo"),
            ("CFG.GetMapPin = nil", "PlayerConfiguration.GetMapPin"),
            ("CFG.DeleteMapPin = nil", "PlayerConfiguration.DeleteMapPin"),
            (
                "PIN_FACTORY = function(d) local p = pinObj(d) p.SetName = nil return p end",
                "MapPin.SetName",
            ),
        ],
    )
    def test_missing_api_stops_before_anything_changes(self, world, sabotage, missing):
        keep = world.add(5, 5, "x")
        world.lua.execute(sabotage)
        for code in (
            lq.build_set_pins([_pin(3, 4)]),
            lq.build_remove_pins(ids=[keep], require_marker=False),
        ):
            lines = world.run(code)
            assert lines == [f"ERR:PIN_API_MISSING|{missing}"]
            with pytest.raises(ValueError, match="not available"):
                lq.parse_pin_batch_response(lines)
        assert list(world.pins()) == [keep] and world.broadcasts == 0

    def test_missing_setter_found_only_on_a_new_pin_is_rolled_back(self, world):
        # no pin exists yet, so the pin API can only be tested once one is made
        world.lua.execute(
            "PIN_FACTORY = function(d) local p = pinObj(d) p.SetName = nil return p end"
        )
        (s,) = _set(world, [_pin(3, 4)]).sets
        assert s.error == "LUA" and "MapPin.SetName" in s.detail
        assert world.pins() == {}


class TestRemoveLua:
    def _run(self, world, **kw) -> lq.PinBatchResult:
        return lq.parse_pin_batch_response(world.run(lq.build_remove_pins(**kw)))

    def test_by_id_and_by_coordinates(self, world):
        a = world.add(1, 1, "~ a")
        b = world.add(2, 2, "~ b")
        result = self._run(world, ids=[a], coords=[(2, 2)])
        assert [(r.status, r.id, r.x, r.y, r.name) for r in result.removals] == [
            ("OK", a, 1, 1, "~ a"),
            ("OK", b, 2, 2, "~ b"),
        ]
        assert world.pins() == {} and world.broadcasts == 1

    def test_marker_is_required_by_default(self, world):
        theirs = world.add(1, 1, "Iron here")
        also = world.add(2, 2, "~not marked")
        unnamed = world.add(3, 3, None)
        result = self._run(world, ids=[theirs, also], coords=[(3, 3)])
        assert [r.status for r in result.removals] == ["NOT_MINE"] * 3
        assert sorted(world.pins()) == [theirs, also, unnamed]
        assert world.broadcasts == 0 and not result.broadcast and result.complete

    def test_explicit_flag_removes_any_pin(self, world):
        theirs = world.add(1, 1, "Iron here")
        result = self._run(world, ids=[theirs], require_marker=False)
        assert [r.status for r in result.removals] == ["OK"]
        assert world.pins() == {}

    def test_guarded_id_does_not_delete_a_reused_id(self, world):
        # the id we remember now belongs to a pin somewhere else
        reused = world.add(7, 7, "~ other")
        result = self._run(world, ids=[(reused, 1, 1)])
        assert [(r.status, r.x, r.y) for r in result.removals] == [("MOVED", 7, 7)]
        assert list(world.pins()) == [reused]

    def test_absent_pins_are_reported(self, world):
        result = self._run(world, ids=[42], coords=[(1, 1)])
        assert [(r.status, r.id, r.x, r.y) for r in result.removals] == [
            ("GONE", 42, -1, -1),
            ("GONE", -1, 1, 1),
        ]
        assert world.broadcasts == 0

    def test_clear_is_remove_by_id(self, world):
        a = world.add(1, 1, "~ a")
        assert lq.build_clear_pins([a]) == lq.build_remove_pins(ids=[a])


# ---------------------------------------------------------------------------
# Ownership registry and planning (no game)
# ---------------------------------------------------------------------------


def _live(*rows) -> lq.MapPinList:
    return lq.MapPinList(
        pins=[
            lq.MapPin(id=i, x=x, y=y, icon=icon, name=name)
            for i, x, y, name, icon in rows
        ],
        player_id=0,
        width=10,
        height=8,
    )


C = "ICON_MAP_PIN_CIRCLE"


@pytest.fixture
def registry(tmp_path):
    return pins.PinRegistry.for_game("rome", 4242, tmp_path)


class TestRegistry:
    def test_file_is_named_for_the_game_like_other_per_game_files(self, tmp_path):
        path = pins.registry_path("rome", 4242, tmp_path)
        assert path == tmp_path / "pins_rome_4242.json"
        assert pins.registry_path("../x", 1, tmp_path).parent == tmp_path

    def test_round_trip(self, registry, tmp_path):
        registry.record(3, 1, 2, "site-1")
        registry.record(4, 5, 6)
        registry.save()
        again = pins.PinRegistry.for_game("rome", 4242, tmp_path)
        assert [(p.id, p.x, p.y, p.key) for p in again.pins] == [
            (3, 1, 2, "site-1"),
            (4, 5, 6, ""),
        ]
        assert [p.name for p in tmp_path.iterdir()] == ["pins_rome_4242.json"]
        assert json.loads(registry.path.read_text(encoding="utf-8"))["v"] == 1

    def test_other_game_has_its_own_file(self, registry, tmp_path):
        registry.record(3, 1, 2)
        registry.save()
        assert pins.PinRegistry.for_game("rome", 1, tmp_path).pins == []
        assert pins.PinRegistry.for_game("egypt", 4242, tmp_path).pins == []

    def test_corrupt_file_means_owns_nothing(self, tmp_path):
        path = pins.registry_path("rome", 4242, tmp_path)
        for junk in ("{not json", '{"pins": [{"id": "x"}]}', "[]", ""):
            path.write_text(junk, encoding="utf-8")
            assert pins.PinRegistry.for_game("rome", 4242, tmp_path).pins == []

    def test_nothing_written_until_something_changes(self, registry):
        registry.save()
        assert not registry.path.exists()

    def test_key_is_unique_and_sticky(self, registry):
        registry.record(1, 1, 1, "site-1")
        registry.record(2, 2, 2, "site-1")  # the key moved
        assert registry.by_key("site-1").x == 2
        assert registry.at(1, 1).key == ""
        registry.record(9, 2, 2)  # no key given: keep the one it had
        assert (registry.at(2, 2).id, registry.at(2, 2).key) == (9, "site-1")


class TestOwnership:
    def test_owned_needs_recorded_tile_and_marker(self, registry):
        registry.record(0, 1, 1)
        registry.record(1, 2, 2)
        live = _live(
            (0, 1, 1, "~ mine", C),
            (1, 2, 2, "Renamed by player", C),  # recorded, marker gone
            (2, 3, 3, "~ typed by hand", C),  # marker, never recorded
            (3, 4, 4, "Iron here", C),
        )
        assert list(registry.owned(live.pins)) == [(1, 1)]
        assert [lp.owner for lp in pins.classify(registry, live.pins)] == [
            pins.MINE,
            pins.PLAYER,
            pins.UNTRACKED,
            pins.PLAYER,
        ]

    def test_survives_id_changes(self, registry):
        registry.record(0, 1, 1, "site-1")
        live = _live((57, 1, 1, "~ mine", C))  # same tile and marker, new id
        owned = registry.owned(live.pins)
        assert owned[(1, 1)].id == 57 and owned[(1, 1)].key == "site-1"
        assert pins.plan_clear(registry, live).removes == [(57, 1, 1)]

    def test_reused_id_on_another_tile_is_not_ours(self, registry):
        registry.record(0, 1, 1)
        # our pin was deleted; the player's new pin got the freed id
        live = _live((0, 6, 6, "Iron here", C))
        assert registry.owned(live.pins) == {}
        assert pins.plan_clear(registry, live).removes == []
        plan = pins.plan_clear(registry, live, ids=[0])
        assert plan.removes == [] and [p.id for p in plan.refused] == [0]

    def test_player_pin_on_a_tile_we_once_used_is_not_ours(self, registry):
        registry.record(0, 1, 1)
        live = _live((0, 1, 1, "Iron here", C))
        assert registry.owned(live.pins) == {}

    def test_entry_survives_loading_an_earlier_save(self, registry):
        registry.record(0, 1, 1, "site-1")
        assert registry.owned(_live().pins) == {}  # earlier save: pin absent
        assert list(registry.owned(_live((0, 1, 1, "~ a", C)).pins)) == [(1, 1)]


class TestPlanClear:
    def _reg(self, registry):
        registry.record(0, 1, 1, "site-1")
        registry.record(1, 2, 2, "site-2/campus")
        return _live(
            (0, 1, 1, "~ a", C),
            (1, 2, 2, "~ b", C),
            (2, 3, 3, "Iron here", C),
            (3, 4, 4, "~ untracked", C),
        )

    def test_default_removes_only_our_pins(self, registry):
        live = self._reg(registry)
        plan = pins.plan_clear(registry, live)
        assert plan.removes == [(0, 1, 1), (1, 2, 2)]
        assert plan.refused == [] and plan.scope == "mine"

    def test_ids_of_player_pins_are_refused_under_mine(self, registry):
        live = self._reg(registry)
        plan = pins.plan_clear(registry, live, ids=[1, 2, 3, 99])
        assert plan.removes == [(1, 2, 2)]
        assert [p.id for p in plan.refused] == [2, 3]
        assert plan.missing == [99]

    def test_all_is_the_explicit_flag(self, registry):
        live = self._reg(registry)
        assert pins.plan_clear(registry, live, "all", ids=[2]).removes == [(2, 3, 3)]
        assert len(pins.plan_clear(registry, live, "all").removes) == 4

    def test_key_prefix_only_ever_selects_our_pins(self, registry):
        live = self._reg(registry)
        for scope in ("mine", "all"):
            plan = pins.plan_clear(registry, live, scope, key_prefix="site-2")
            assert plan.removes == [(1, 2, 2)]

    def test_bad_scope(self, registry):
        with pytest.raises(ValueError, match="scope"):
            pins.plan_clear(registry, _live(), "everything")


class TestPlanSet:
    def _req(self, x, y, label="a", icon=C, key=""):
        return pins.PinRequest(x=x, y=y, label=label, icon=icon, key=key)

    def test_empty_tile_creates(self, registry):
        plan = pins.plan_set(registry, _live(), [self._req(1, 1, "a")])
        assert plan.sets == [
            {"x": 1, "y": 1, "name": "~ a", "icon": C, "expect_id": -1}
        ]

    def test_player_pin_blocks_and_is_not_sent(self, registry):
        live = _live((0, 1, 1, "Iron here", C), (1, 2, 2, "~ untracked", C))
        plan = pins.plan_set(registry, live, [self._req(1, 1), self._req(2, 2)])
        assert plan.sets == [] and not plan.needs_game
        assert [pin.id for _, pin in plan.blocked] == [0, 1]

    def test_own_pin_is_updated_or_left_if_identical(self, registry):
        registry.record(0, 1, 1)
        registry.record(1, 2, 2)
        live = _live((0, 1, 1, "~ a", C), (1, 2, 2, "~ old", C))
        plan = pins.plan_set(
            registry, live, [self._req(1, 1, "a"), self._req(2, 2, "new")]
        )
        assert [req.label for req, _ in plan.unchanged] == ["a"]
        assert [s["expect_id"] for s in plan.sets] == [1]

    def test_key_moves_the_pin_instead_of_duplicating(self, registry):
        registry.record(0, 1, 1, "site-1")
        live = _live((0, 1, 1, "~ City", C))
        plan = pins.plan_set(registry, live, [self._req(5, 5, "City", key="site-1")])
        # tied to set 0: removed only once the new pin is placed
        assert plan.removes == [(0, 1, 1, 0)]
        assert [(s["x"], s["y"], s["expect_id"]) for s in plan.sets] == [(5, 5, -1)]

    def test_key_does_not_move_when_the_new_tile_is_refused(self, registry):
        registry.record(0, 1, 1, "site-1")
        registry.record(1, 2, 2, "site-2")
        live = _live((0, 1, 1, "~ A", C), (1, 2, 2, "~ B", C), (2, 5, 5, "Iron", C))
        plan = pins.plan_set(
            registry,
            live,
            [self._req(5, 5, key="site-1"), self._req(50, 1, key="site-2")],
        )
        assert plan.removes == [] and not plan.needs_game
        assert len(plan.blocked) == 1 and len(plan.off_map) == 1

    def test_key_does_not_remove_a_pin_the_player_took_over(self, registry):
        registry.record(0, 1, 1, "site-1")
        live = _live((0, 1, 1, "My capital", C))
        plan = pins.plan_set(registry, live, [self._req(5, 5, key="site-1")])
        assert plan.removes == []

    def test_swapping_two_keyed_tiles_removes_nothing(self, registry):
        registry.record(0, 1, 1, "a")
        registry.record(1, 2, 2, "b")
        live = _live((0, 1, 1, "~ A", C), (1, 2, 2, "~ B", C))
        plan = pins.plan_set(
            registry,
            live,
            [self._req(2, 2, "A", key="a"), self._req(1, 1, "B", key="b")],
        )
        assert plan.removes == []
        assert sorted(s["expect_id"] for s in plan.sets) == [0, 1]

    def test_prune_removes_only_our_stale_keys_under_the_prefix(self, registry):
        registry.record(0, 1, 1, "site-1")
        registry.record(1, 2, 2, "site-2")
        registry.record(2, 3, 3, "other")
        registry.record(3, 4, 4)
        live = _live(
            (0, 1, 1, "~ 1", C),
            (1, 2, 2, "~ 2", C),
            (2, 3, 3, "~ o", C),
            (3, 4, 4, "~ n", C),
            (4, 5, 5, "Iron here", C),
        )
        plan = pins.plan_set(
            registry, live, [self._req(1, 1, "1", key="site-1")], "site-"
        )
        assert plan.removes == [(1, 2, 2, -1)]
        assert plan.remove_reasons == ["site-2 is no longer in the plan"]

    def test_off_map_is_caught_before_the_game(self, registry):
        plan = pins.plan_set(registry, _live(), [self._req(10, 1), self._req(1, 8)])
        assert len(plan.off_map) == 2 and not plan.needs_game


class TestParseRequests:
    def test_accepts_list_json_string_and_single_object(self):
        item = {"x": 1, "y": 2, "label": "Campus +4", "icon": "district_campus"}
        for raw in ([item], json.dumps([item]), item):
            (req,) = pins.parse_pin_requests(raw)
            assert (req.x, req.y, req.name, req.icon, req.key) == (
                1,
                2,
                "~ Campus +4",
                "ICON_DISTRICT_CAMPUS",
                "",
            )

    def test_every_problem_is_named_and_nothing_passes(self):
        with pytest.raises(ValueError) as e:
            pins.parse_pin_requests(
                [
                    {"x": 1, "y": 1},
                    {"x": 1, "y": 1},
                    {"x": "a", "y": 1},
                    {"x": 2, "y": 2, "icon": "star"},
                    {"x": 3, "y": 3, "lable": "typo"},
                    {"x": 4, "y": 4, "label": "x" * 30},
                    {"x": 5, "y": 5, "key": "k"},
                    {"x": 6, "y": 6, "key": "k"},
                    {"x": -1, "y": 6},
                    "nope",
                ]
            )
        msg = str(e.value)
        assert msg.startswith("no pins were placed.")
        for needle in (
            "pins[1]: (1,1) is already used by pins[0]",
            "pins[2]: Invalid x",
            "pins[3]: Unknown icon 'star'",
            "pins[4]: unknown field(s) lable",
            "pins[5]: Label",
            "pins[7]: key 'k' is already used by pins[6]",
            "pins[8]: (-1,6) is off the map",
            "pins[9]: expected an object",
        ):
            assert needle in msg

    @pytest.mark.parametrize("raw", ["", "not json", [], 5, None, "5"])
    def test_wrong_shapes(self, raw):
        with pytest.raises(ValueError):
            pins.parse_pin_requests(raw)

    def test_batch_limit(self):
        with pytest.raises(ValueError, match="limit is 60"):
            pins.parse_pin_requests([{"x": i, "y": 0} for i in range(61)])


# ---------------------------------------------------------------------------
# GameState end to end: generated Lua + registry + narration
# ---------------------------------------------------------------------------


class _WorldConn:
    """Runs what GameState sends in the stand-in game."""

    def __init__(self, world: World):
        self.world = world
        self.sent: list[str] = []

    async def execute_write(self, code: str, timeout: float = 5.0) -> list[str]:
        self.sent.append(code)
        return self.world.run(code)

    async def execute_read(self, code: str, timeout: float = 5.0) -> list[str]:
        raise AssertionError("pins are UI-context data: use execute_write")


@pytest.fixture
def game(world, tmp_path, monkeypatch):
    monkeypatch.setattr(pins, "PIN_DIR", tmp_path)
    return GameState(_WorldConn(world))  # type: ignore[arg-type]


def _run(coro):
    return asyncio.run(coro)


def _reqs(*items):
    return pins.parse_pin_requests(list(items))


class TestGameState:
    def test_set_list_clear_round_trip(self, game, world, tmp_path):
        theirs = world.add(7, 7, "Iron here", "ICON_MAP_PIN_SUN")
        report = _run(
            game.set_map_pins(
                _reqs(
                    {"x": 1, "y": 1, "label": "City", "icon": "city", "key": "site-1"},
                    {"x": 2, "y": 1, "label": "Campus +4", "icon": "district_campus"},
                    {"x": 7, "y": 7, "label": "Mine"},
                )
            )
        )
        assert [s.name for _, s in report.placed] == ["~ City", "~ Campus +4"]
        assert [pin.id for _, pin in report.blocked] == [theirs]
        assert world.pins()[theirs] == (7, 7, "Iron here", "ICON_MAP_PIN_SUN")
        assert world.broadcasts == 1
        assert (tmp_path / "pins_rome_4242.json").exists()

        listed = _run(game.list_map_pins())
        assert [(lp.pin.name, lp.owner, lp.key) for lp in listed] == [
            ("Iron here", "player", ""),
            ("~ City", "mine", "site-1"),
            ("~ Campus +4", "mine", ""),
        ]

        cleared = _run(game.clear_map_pins())
        assert len(cleared.removed) == 2 and cleared.players_pins_left == 1
        assert list(world.pins()) == [theirs]
        assert world.broadcasts == 2 and world.ui_touched == 0
        assert pins.PinRegistry.for_game("rome", 4242, tmp_path).pins == []

    def test_rerunning_a_plan_changes_nothing(self, game, world):
        plan = _reqs(
            {"x": 1, "y": 1, "label": "City", "icon": "city", "key": "site-1"},
            {"x": 2, "y": 1, "label": "Campus +4", "key": "site-1/campus"},
        )
        _run(game.set_map_pins(plan))
        before = (world.pins(), world.broadcasts, len(game.conn.sent))
        report = _run(game.set_map_pins(plan))
        assert len(report.unchanged) == 2 and not report.placed
        # identity + list only: no edit chunk, no redraw
        assert (world.pins(), world.broadcasts) == before[:2]
        assert len(game.conn.sent) == before[2] + 2

    def test_rerun_with_changes_updates_moves_and_prunes(self, game, world):
        _run(
            game.set_map_pins(
                _reqs(
                    {"x": 1, "y": 1, "label": "City", "key": "site-1"},
                    {"x": 2, "y": 1, "label": "Campus +3", "key": "site-1/campus"},
                    {"x": 5, "y": 5, "label": "City", "key": "site-2"},
                    {"x": 9, "y": 7, "label": "Scout this"},
                )
            )
        )
        report = _run(
            game.set_map_pins(
                _reqs(
                    {"x": 1, "y": 1, "label": "City", "key": "site-1"},
                    {"x": 2, "y": 2, "label": "Campus +4", "key": "site-1/campus"},
                ),
                prune_key_prefix="site-",
            )
        )
        assert len(report.unchanged) == 1 and len(report.placed) == 1
        assert sorted(reason for _, reason in report.removed) == [
            "site-1/campus moved to (2,2)",
            "site-2 is no longer in the plan",
        ]
        assert sorted((x, y, n) for x, y, n, _ in world.pins().values()) == [
            (1, 1, "~ City"),
            (2, 2, "~ Campus +4"),
            (9, 7, "~ Scout this"),  # no key: not part of the plan, kept
        ]

    def test_move_onto_a_players_tile_keeps_the_old_pin(self, game, world):
        _run(game.set_map_pins(_reqs({"x": 1, "y": 1, "label": "City", "key": "s"})))
        world.add(5, 5, "Iron here")
        report = _run(
            game.set_map_pins(_reqs({"x": 5, "y": 5, "label": "City", "key": "s"}))
        )
        assert len(report.blocked) == 1 and not report.removed
        assert sorted(n for _, _, n, _ in world.pins().values()) == [
            "Iron here",
            "~ City",
        ]
        # and the key still names the old pin, so a later move works
        report = _run(
            game.set_map_pins(_reqs({"x": 6, "y": 6, "label": "City", "key": "s"}))
        )
        assert len(report.placed) == 1 and len(report.removed) == 1

    def test_never_deletes_or_overwrites_a_player_pin_by_default(self, game, world):
        theirs = world.add(1, 1, "Iron here")
        marked_by_hand = world.add(2, 2, "~ my own note")
        _run(game.set_map_pins(_reqs({"x": 3, "y": 3, "label": "ours"})))
        _run(game.set_map_pins(_reqs({"x": 1, "y": 1}, {"x": 2, "y": 2})))
        report = _run(game.clear_map_pins(ids=[theirs, marked_by_hand]))
        assert [p.id for p in report.refused] == [theirs, marked_by_hand]
        _run(game.clear_map_pins())
        assert world.pins() == {
            theirs: (1, 1, "Iron here", C),
            marked_by_hand: (2, 2, "~ my own note", C),
        }
        # the explicit flag does remove it
        _run(game.clear_map_pins(scope="all", ids=[theirs]))
        assert list(world.pins()) == [marked_by_hand]

    def test_player_rename_takes_the_pin_over(self, game, world):
        _run(game.set_map_pins(_reqs({"x": 1, "y": 1, "label": "Campus", "key": "k"})))
        world.lua.execute("for _, d in pairs(PINS) do d.name = 'My campus' end")
        assert _run(game.clear_map_pins()).removed == []
        report = _run(game.set_map_pins(_reqs({"x": 1, "y": 1, "label": "Campus"})))
        assert len(report.blocked) == 1
        assert [n for _, _, n, _ in world.pins().values()] == ["My campus"]

    def test_ownership_survives_new_ids_after_a_reload(self, game, world):
        _run(game.set_map_pins(_reqs({"x": 1, "y": 1, "label": "Campus", "key": "k"})))
        theirs = world.add(4, 4, "Iron here")
        # reload: every pin comes back under a different id
        world.lua.execute(
            "local t = {} for id, d in pairs(PINS) do d.id = id + 40 t[d.id] = d end PINS = t"
        )
        listed = _run(game.list_map_pins())
        assert [(lp.pin.id, lp.owner, lp.key) for lp in listed] == [
            (40, "mine", "k"),
            (theirs + 40, "player", ""),
        ]
        report = _run(game.set_map_pins(_reqs({"x": 1, "y": 1, "label": "Campus +4"})))
        assert [s.id for _, s in report.updated] == [40]
        _run(game.clear_map_pins())
        assert list(world.pins()) == [theirs + 40]

    def test_stale_id_never_deletes_the_pin_that_reused_it(self, game, world):
        _run(game.set_map_pins(_reqs({"x": 1, "y": 1, "label": "ours"})))
        # the player deletes our pin and places their own, which gets id 0 again
        world.lua.execute("PINS = {} NEXT_ID = 0")
        theirs = world.add(6, 6, "~ looks marked")
        assert theirs == 0
        _run(game.clear_map_pins())
        _run(game.clear_map_pins(ids=[0]))
        assert list(world.pins()) == [theirs]

    def test_player_edit_between_list_and_set_is_respected(self, game, world):
        _run(game.set_map_pins(_reqs({"x": 1, "y": 1, "label": "ours"})))
        real = game.conn.execute_write

        async def racing(code, timeout=5.0):
            if "local removes" in code:  # the edit chunk: player renames first
                world.lua.execute("for _, d in pairs(PINS) do d.name = 'Mine now' end")
            return await real(code, timeout)

        game.conn.execute_write = racing
        report = _run(game.clear_map_pins())
        assert [status for _, status in report.kept] == ["NOT_MINE"]
        assert [n for _, _, n, _ in world.pins().values()] == ["Mine now"]

    def test_off_map_and_bad_icon_are_reported(self, game, world):
        report = _run(
            game.set_map_pins(
                _reqs(
                    {"x": 50, "y": 1, "label": "far"},
                    {"x": 1, "y": 1, "label": "x", "icon": "ICON_DISTRICT_NOPE"},
                    {"x": 2, "y": 2, "label": "ok"},
                )
            )
        )
        assert [why for _, why in report.failed] == [
            "off the map (map is 10x8)",
            "icon ICON_DISTRICT_NOPE does not exist in this game's ruleset",
        ]
        assert len(report.placed) == 1

    def test_missing_api_surfaces_as_a_tool_error(self, game, world):
        world.lua.execute("CFG.GetMapPins = nil")
        with pytest.raises(ValueError, match="PlayerConfiguration.GetMapPins"):
            _run(game.list_map_pins())

    def test_unwritable_registry_is_reported_not_raised(self, game, world, monkeypatch):
        def boom(self):
            raise OSError("disk full")

        monkeypatch.setattr(pins.PinRegistry, "save", boom)
        report = _run(game.set_map_pins(_reqs({"x": 1, "y": 1, "label": "a"})))
        assert len(report.placed) == 1 and "disk full" in report.registry_error
        assert "Could not record ownership" in nr.narrate_set_map_pins(report)


# ---------------------------------------------------------------------------
# Narration
# ---------------------------------------------------------------------------


class TestNarration:
    def test_list(self):
        assert nr.narrate_map_pins([]) == "No map pins."
        text = nr.narrate_map_pins(
            [
                pins.ListedPin(
                    lq.MapPin(0, 1, 2, "ICON_DISTRICT_CAMPUS", "~ Campus +4"),
                    pins.MINE,
                    "site-1/campus",
                ),
                pins.ListedPin(lq.MapPin(1, 3, 4, C, "Iron here"), pins.PLAYER),
                pins.ListedPin(
                    lq.MapPin(2, 5, 6, C, "~ x", visible=False), pins.UNTRACKED
                ),
            ]
        )
        assert text.splitlines() == [
            '3 pins on the map — 1 placed by this server (names start with "~"), '
            "2 the player's:",
            '  #0 (1,2) "~ Campus +4" [DISTRICT_CAMPUS] key=site-1/campus — mine',
            '  #1 (3,4) "Iron here" [circle] — player\'s',
            '  #2 (5,6) "~ x" [circle] — marked "~" but not tracked for this game — '
            "treated as the player's (hidden from the local player)",
        ]

    def test_set(self):
        req = pins.PinRequest(1, 2, "Campus +4", "ICON_DISTRICT_CAMPUS", "site-1")
        report = pins.SetReport(
            placed=[
                (
                    req,
                    lq.PinSet(
                        0, True, 4, 1, 2, True, "ICON_DISTRICT_CAMPUS", "~ Campus +4"
                    ),
                )
            ],
            updated=[
                (
                    pins.PinRequest(3, 3, "b"),
                    lq.PinSet(1, True, 5, 3, 3, False, C, "~ b"),
                )
            ],
            unchanged=[(pins.PinRequest(4, 4, "c"), lq.MapPin(6, 4, 4, C, "~ c"))],
            removed=[(lq.PinRemoval("OK", 2, 9, 9, "~ old"), "site-2 moved to (1,2)")],
            blocked=[
                (pins.PinRequest(7, 7, "d"), lq.MapPin(1, 7, 7, C, "Iron here")),
                (pins.PinRequest(8, 7, "e"), lq.MapPin(3, 8, 7, C, "~ stray")),
            ],
            failed=[(pins.PinRequest(50, 1, "far"), "off the map (map is 10x8)")],
            incomplete=True,
        )
        assert nr.narrate_set_map_pins(report).splitlines() == [
            "Map pins: 1 placed, 1 updated, 1 already as requested, 1 removed, "
            "3 not placed.",
            '  + #4 (1,2) "~ Campus +4" [DISTRICT_CAMPUS] key=site-1',
            '  ~ #5 (3,3) "~ b" [circle]',
            '  - #2 (9,9) "~ old" — site-2 moved to (1,2)',
            '  ! (7,7) "d" not placed: tile holds the player\'s pin #1 "Iron here" '
            "— left alone",
            '  ! (8,7) "e" not placed: tile holds pin #3 "~ stray", marked but not '
            'tracked for this game; clear_map_pins(scope="all", ids=[3]) frees the tile',
            '  ! (50,1) "far" not placed: off the map (map is 10x8)',
            "  ! The game did not confirm the whole batch — call list_map_pins to check.",
        ]
        assert nr.narrate_set_map_pins(pins.SetReport()) == "Map pins: nothing to do."

    def test_clear(self):
        assert (
            nr.narrate_clear_map_pins(pins.ClearReport())
            == "No pins placed by this server to remove."
        )
        assert nr.narrate_clear_map_pins(pins.ClearReport(scope="all")) == (
            "No pins to remove."
        )
        report = pins.ClearReport(
            removed=[(lq.PinRemoval("OK", 2, 9, 9, "~ old"), "")],
            kept=[(lq.PinRemoval("NOT_MINE", 3, 1, 1, "Mine now"), "NOT_MINE")],
            refused=[lq.MapPin(1, 7, 7, C, "Iron here")],
            missing=[99],
        )
        assert nr.narrate_clear_map_pins(report).splitlines() == [
            "Removed 1 pin.",
            '  - #2 (9,9) "~ old"',
            "  ! #3 (1,1) kept: its name no longer carries the marker "
            "(the player renamed it)",
            '  ! #1 (7,7) "Iron here" kept: not placed by this server. '
            'clear_map_pins(scope="all", ids=[1]) removes it anyway.',
            "  ! No pin with id 99.",
        ]
        left = pins.ClearReport(
            removed=[(lq.PinRemoval("OK", 2, 9, 9, "~ old"), "")], players_pins_left=2
        )
        assert nr.narrate_clear_map_pins(left).splitlines()[-1] == (
            "  2 pins of the player's left untouched."
        )


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


class TestTools:
    def test_registered_with_the_right_hints(self):
        from civ_mcp.server import mcp

        tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
        assert tools["list_map_pins"].annotations.read_only_hint
        for name in ("set_map_pins", "clear_map_pins"):
            assert not tools[name].annotations
        props = tools["set_map_pins"].input_schema["properties"]
        assert set(props) == {"pins", "prune_key_prefix"}
        assert set(tools["clear_map_pins"].input_schema["properties"]) == {
            "scope",
            "ids",
            "key_prefix",
        }
        # the docstring's label limit is the real one
        assert (
            f"at most {lq.MAX_PIN_LABEL} characters"
            in tools["set_map_pins"].description
        )


# ---------------------------------------------------------------------------
# The live probe, run against the stand-in: its Lua is valid, it reports, it
# cleans up after itself and it leaves other pins alone.
# ---------------------------------------------------------------------------


def _load_probe():
    path = Path(__file__).resolve().parents[1] / "scripts" / "map_pin_probe.py"
    spec = importlib.util.spec_from_file_location("map_pin_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestProbe:
    @pytest.fixture
    def probe(self, monkeypatch):
        module = _load_probe()

        async def no_sleep(_):
            return None

        monkeypatch.setattr(module.asyncio, "sleep", no_sleep)
        return module

    def test_runs_reports_and_cleans_up(self, probe, world, capsys):
        theirs = world.add(5, 6, "Iron here", "ICON_MAP_PIN_SUN")  # 2 from capital
        marked = world.add(9, 7, "~ Campus +4")
        before = world.pins()
        assert _run(probe.run_probe(_WorldConn(world), keep=False)) is True
        assert world.pins() == before
        assert world.ui_touched == 0
        assert world.lua.globals().HANDLERS[1] is None  # event hook removed
        out = capsys.readouterr().out
        assert "!!" not in out and "FAIL" not in out
        assert "Events.PlayerInfoChanged fired 1 time(s)" in out
        assert "visibility values that report IsVisible(me)=true: me" in out
        assert "longest name that round-trips: 300" in out
        assert "delete works: true" in out
        assert "all unchanged" in out
        assert theirs in world.pins() and marked in world.pins()

    def test_keep_leaves_only_labelled_test_pins(self, probe, world, capsys):
        theirs = world.add(5, 6, "Iron here")
        _run(probe.run_probe(_WorldConn(world), keep=True))
        kept = {pid: p for pid, p in world.pins().items() if pid != theirs}
        assert len(kept) >= 15
        assert all(name.startswith("~ PROBE") for _, _, name, _ in kept.values())
        assert all((x, y) != (5, 6) for x, y, _, _ in kept.values())
        assert "LOOK AT THE MAP" in capsys.readouterr().out
        # --list is read-only; --cleanup removes the test pins and nothing else
        calls = len(world.calls())
        _run(probe.run_list(_WorldConn(world)))
        assert len(world.calls()) == calls
        _run(probe.run_cleanup(_WorldConn(world)))
        assert world.pins() == {theirs: (5, 6, "Iron here", C)}

    def test_stops_cleanly_when_the_api_is_missing(self, probe, world, capsys):
        world.add(5, 6, "Iron here")
        world.lua.execute("CFG.GetMapPin = nil")
        assert _run(probe.run_probe(_WorldConn(world), keep=False)) is False
        assert "STOP: required API missing" in capsys.readouterr().out
        assert world.calls() == []
