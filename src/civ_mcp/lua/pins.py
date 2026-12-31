"""Map pins (map tacks) — list, place, update and remove the game's own pins.

Pins are player-configuration data, edited by the game's own UI through
``PlayerConfigurations[player]`` in the InGame context. The sequences below
are the ones the base game performs (Base/Assets/UI):

* create / edit — ``Popups/MapPinPopup.lua``: ``RequestMapPin`` calls
  ``cfg:GetMapPin(x, y)`` (which returns the pin on that tile, creating it
  if there is none); ``OnOk`` then calls ``pin:SetName``,
  ``pin:SetIconName``, ``pin:SetVisibility`` and
  ``Network.BroadcastPlayerInfo()``.
* delete — ``OnDelete``: ``cfg:DeleteMapPin(id)`` then
  ``Network.BroadcastPlayerInfo()``.
* redraw — ``MapPinManager.lua`` (flags on the map) and
  ``Popups/MapPinListPanel.lua`` (the list beside the minimap) both rebuild
  on ``Events.PlayerInfoChanged``, which the broadcast raises. No LuaEvent
  is involved.

Nothing here opens the popup, moves the camera or plays a sound.

Verified in a live single-player game with ``scripts/map_pin_probe.py``.
In a separate save and reload check, all 35 wonder pins remained visible.

Wire format (one line each, pipe-delimited, free text last and cleaned of
``|`` and control characters so it cannot break a line):

    PIN|id|x|y|icon|visibility|visible(0/1)|name
    PINS|count|player|width|height
    SET|index|OK|id|x|y|created(0/1)|icon|name
    SET|index|ERR|reason|detail
    DEL|status|id|x|y|name            status: OK GONE MOVED NOT_MINE SKIPPED ERR
    DONE|changes|broadcast(0/1)
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from civ_mcp.lua._helpers import (
    _LUA_COMPAT,
    SENTINEL,
    _bail,
    _bail_lua,
    _int,
    lua_ident,
    lua_int,
    lua_str,
)
from civ_mcp.lua.models import MapPin, MapPinList, PinBatchResult, PinRemoval, PinSet

# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------

# Every pin this server places is named "~ <label>" (or just "~" with no
# label). The marker is how a pin is recognised as the server's own after
# pin ids change; a player who renames a pin and drops the marker takes the
# pin over. It is a prefix so that it survives the popup's edit box, which
# keeps only the first MAX_PIN_NAME characters.
PIN_MARKER = "~"
_MARKER_PREFIX = PIN_MARKER + " "

# The game's own popup limits a pin name to 20 characters
# (Popups/MapPinPopup.xml: EditBox ID="PinName" MaxLength="20"). Whether
# SetName itself accepts more is not known; stay inside what the UI makes.
MAX_PIN_NAME = 20
MAX_PIN_LABEL = MAX_PIN_NAME - len(_MARKER_PREFIX)

# One chunk per call; keeps the command and its reply comfortably small.
MAX_PIN_BATCH = 60

# Printed names are cut to this many bytes so a line stays far below the
# ~2,000 characters at which the game truncates a printed line.
_NAME_OUTPUT_CAP = 200

# ---------------------------------------------------------------------------
# Icons
# ---------------------------------------------------------------------------

# Base/Assets/UI/Icons/Icons_MapPins.xml and MapTacks.StockIcons()
STOCK_PIN_ICONS: tuple[str, ...] = (
    "ICON_MAP_PIN_STRENGTH",
    "ICON_MAP_PIN_RANGED",
    "ICON_MAP_PIN_BOMBARD",
    "ICON_MAP_PIN_DISTRICT",
    "ICON_MAP_PIN_CHARGES",
    "ICON_MAP_PIN_DEFENSE",
    "ICON_MAP_PIN_MOVEMENT",
    "ICON_MAP_PIN_NO",
    "ICON_MAP_PIN_PLUS",
    "ICON_MAP_PIN_CIRCLE",
    "ICON_MAP_PIN_TRIANGLE",
    "ICON_MAP_PIN_SUN",
    "ICON_MAP_PIN_SQUARE",
    "ICON_MAP_PIN_DIAMOND",
)
# The two fixed non-database icons the popup adds to its first row
# (MapTacks.lua: ICON_GOODY_HUT, ICON_BARBARIAN_CAMP).
EXTRA_PIN_ICONS: tuple[str, ...] = (
    "ICON_NOTIFICATION_DISCOVER_GOODY_HUT",
    "ICON_NOTIFICATION_BARBARIANS_SIGHTED",
)
# Database-driven icons: valid when the type exists in the running ruleset,
# which only the game can say, so these are checked in Lua against GameInfo.
# (MapTacks.lua builds "ICON_" .. DistrictType / BuildingType / UnitType and
# reads Improvements.Icon.)
PIN_ICON_FAMILIES: tuple[str, ...] = (
    "ICON_DISTRICT_",
    "ICON_BUILDING_",
    "ICON_IMPROVEMENT_",
    "ICON_UNIT_",
)
DEFAULT_PIN_ICON = "ICON_MAP_PIN_CIRCLE"

PIN_ICON_ALIASES: dict[str, str] = {
    **{name[len("ICON_MAP_PIN_") :]: name for name in STOCK_PIN_ICONS},
    "GOODY_HUT": "ICON_NOTIFICATION_DISCOVER_GOODY_HUT",
    "BARBARIAN_CAMP": "ICON_NOTIFICATION_BARBARIANS_SIGHTED",
    "CITY": "ICON_DISTRICT_CITY_CENTER",
    "WONDER": "ICON_DISTRICT_WONDER",
}


def pin_icon_help() -> str:
    """One paragraph listing the icons a pin may use."""
    stock = ", ".join(n[len("ICON_MAP_PIN_") :].lower() for n in STOCK_PIN_ICONS)
    return (
        f"Valid icons: {stock}, goody_hut, barbarian_camp, city, wonder; or a "
        "game type as ICON_DISTRICT_<x>, ICON_BUILDING_<x>, ICON_IMPROVEMENT_<x> "
        "or ICON_UNIT_<x> (e.g. ICON_DISTRICT_CAMPUS, ICON_BUILDING_PYRAMIDS; "
        "the ICON_ prefix is optional)"
    )


def normalize_pin_icon(icon: object) -> str:
    """Return the full icon name for ``icon`` or raise ``ValueError``.

    Accepts a stock name with or without ``ICON_MAP_PIN_`` (any case), one of
    the aliases, or a district / building / improvement / unit type with or
    without ``ICON_``. The result is a plain identifier in a known family, so
    it is safe inside a Lua string literal; whether a database type really
    exists is checked in Lua.
    """
    if icon is None or icon == "":
        return DEFAULT_PIN_ICON
    if not isinstance(icon, str):
        raise ValueError(f"Invalid icon {icon!r}. {pin_icon_help()}")
    try:
        name = lua_ident(icon.strip(), "icon").upper()
    except ValueError:
        raise ValueError(f"Invalid icon {icon!r}. {pin_icon_help()}") from None
    name = PIN_ICON_ALIASES.get(name, name)
    if not name.startswith("ICON_"):
        name = "ICON_" + name
    if name in STOCK_PIN_ICONS or name in EXTRA_PIN_ICONS:
        return name
    for family in PIN_ICON_FAMILIES:
        if name.startswith(family) and len(name) > len(family):
            return name
    raise ValueError(f"Unknown icon {icon!r}. {pin_icon_help()}")


# ---------------------------------------------------------------------------
# Labels
# ---------------------------------------------------------------------------


def sanitize_pin_label(label: object) -> str:
    """Clean free text for use as a pin label, or raise ``ValueError``.

    ``|`` (the field separator of the wire format) becomes ``/``; control
    characters, newlines and tabs become spaces; runs of whitespace collapse.
    The result is at most ``MAX_PIN_LABEL`` characters — longer text is
    rejected rather than cut, so a label never silently changes meaning.
    It still goes into Lua only through ``lua_str``.
    """
    if label is None:
        return ""
    if not isinstance(label, str):
        raise ValueError(f"Invalid label {label!r}: expected text")
    cleaned = "".join(
        "/" if ch == "|" else (" " if (ch < " " or ch == "\x7f") else ch)
        for ch in label
    )
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > MAX_PIN_LABEL:
        raise ValueError(
            f"Label {cleaned!r} is {len(cleaned)} characters; the limit is "
            f"{MAX_PIN_LABEL} (the game's pin names hold {MAX_PIN_NAME}, "
            f"{len(_MARKER_PREFIX)} of which mark the pin as placed by this server)"
        )
    return cleaned


def pin_name(label: str) -> str:
    """The in-game name for a server-placed pin: ``"~ label"``."""
    return _MARKER_PREFIX + label if label else PIN_MARKER


def is_marked_name(name: str) -> bool:
    """True when ``name`` carries the server's marker."""
    return name == PIN_MARKER or name.startswith(_MARKER_PREFIX)


def pin_label(name: str) -> str:
    """The label part of a pin name (the name itself when it is unmarked)."""
    if name == PIN_MARKER:
        return ""
    if name.startswith(_MARKER_PREFIX):
        return name[len(_MARKER_PREFIX) :]
    return name


# ---------------------------------------------------------------------------
# Lua
# ---------------------------------------------------------------------------

_CFG_METHODS_READ = ("GetMapPins",)
_CFG_METHODS_WRITE = ("GetMapPins", "GetMapPin", "DeleteMapPin")
_PIN_METHODS_READ = ("GetID", "GetHexX", "GetHexY", "GetName", "GetIconName")
_PIN_METHODS_WRITE = (*_PIN_METHODS_READ, "SetName", "SetIconName")


def _lua_list(names: Sequence[str]) -> str:
    return "{" + ", ".join(lua_str(n) for n in names) + "}"


def _prelude(cfg_methods: Sequence[str], *, mutating: bool) -> str:
    """Shared opening: locate the local player's configuration, feature-test.

    Leaves ``me``, ``cfg``, ``W``, ``H``, ``civmcpClean``, ``civmcpMissing``,
    ``civmcpPinById`` and ``civmcpPinAt`` in scope. Every API the chunk goes
    on to call is tested first, so a missing one prints ``ERR:PIN_API_MISSING``
    instead of raising — and, in a mutating chunk, before anything changes.
    """
    missing = _bail_lua('"ERR:PIN_API_MISSING|" .. miss')
    parts = [
        _LUA_COMPAT,
        f"""
if Game == nil or PlayerConfigurations == nil or Map == nil then {_bail("ERR:PIN_API_MISSING|Game/PlayerConfigurations/Map")} end
if not civmcpHas(Game, "GetLocalPlayer") then {_bail("ERR:PIN_API_MISSING|Game.GetLocalPlayer")} end
if not civmcpHas(Map, "GetGridSize") then {_bail("ERR:PIN_API_MISSING|Map.GetGridSize")} end
local me = Game.GetLocalPlayer()
if me == nil or me < 0 then {_bail("ERR:NO_LOCAL_PLAYER")} end
local cfg = PlayerConfigurations[me]
if cfg == nil then {_bail("ERR:NO_PLAYER_CONFIG")} end
local function civmcpMissing(obj, names, what)
    for _, n in ipairs(names) do
        if not civmcpHas(obj, n) then return what .. "." .. n end
    end
    return nil
end
local miss = civmcpMissing(cfg, {_lua_list(cfg_methods)}, "PlayerConfiguration")
if miss then {missing} end
local W, H = Map.GetGridSize()
local function civmcpClean(s)
    if s == nil then return "" end
    local t = string.gsub(tostring(s), "[%c|]", " ")
    if #t > {_NAME_OUTPUT_CAP} then t = string.sub(t, 1, {_NAME_OUTPUT_CAP}) end
    return t
end
local function civmcpPinById(id)
    for _, p in pairs(cfg:GetMapPins() or {{}}) do
        if p:GetID() == id then return p end
    end
    return nil
end
local function civmcpPinAt(x, y)
    for _, p in pairs(cfg:GetMapPins() or {{}}) do
        if p:GetHexX() == x and p:GetHexY() == y then return p end
    end
    return nil
end""",
    ]
    if mutating:
        parts.append(
            f"""
if Network == nil or not civmcpHas(Network, "BroadcastPlayerInfo") then {_bail("ERR:PIN_API_MISSING|Network.BroadcastPlayerInfo")} end
for _, p in pairs(cfg:GetMapPins() or {{}}) do
    miss = civmcpMissing(p, {_lua_list(_PIN_METHODS_WRITE)}, "MapPin")
    if miss then {missing} end
    break
end"""
        )
    return "".join(parts)


def build_list_pins_query() -> str:
    """List the local player's map pins (InGame context). Read-only."""
    return (
        _prelude(_CFG_METHODS_READ, mutating=False)
        + f"""
local n = 0
for _, p in pairs(cfg:GetMapPins() or {{}}) do
    if n == 0 then
        miss = civmcpMissing(p, {_lua_list(_PIN_METHODS_READ)}, "MapPin")
        if miss then {_bail_lua('"ERR:PIN_API_MISSING|" .. miss')} end
    end
    n = n + 1
    local ok, line = pcall(function()
        local seen = civmcpCall(true, p, "IsVisible", me)
        return "PIN|" .. p:GetID() .. "|" .. p:GetHexX() .. "|" .. p:GetHexY()
            .. "|" .. civmcpClean(p:GetIconName())
            .. "|" .. tostring(civmcpCall(-99, p, "GetVisibility"))
            .. "|" .. (seen and 1 or 0)
            .. "|" .. civmcpClean(p:GetName())
    end)
    if ok then print(line) end
end
print("PINS|" .. n .. "|" .. me .. "|" .. W .. "|" .. H)
print("{SENTINEL}")"""
    )


# Lua body shared by the set and remove chunks. Expects ``removes``
# ({id, x, y, dep} with id or x < 0 for "not given"), ``sets`` and
# ``needPrefix`` (a string, or false) to be defined. Sets run first; a
# removal with dep > 0 happens only if set number ``dep`` succeeded, so a pin
# that is being moved is not lost when its replacement cannot be placed. One
# broadcast at the end redraws everything.
_LUA_APPLY = (
    """
local changes = 0
local placed = {}
local function marked(name)
    if not needPrefix then return true end
    name = name or ""
    return name == needPrefix or string.sub(name, 1, #needPrefix + 1) == needPrefix .. " "
end
local function iconKnown(name)
    if stock[name] then return true end
    local ok, found = pcall(function()
        local t = string.sub(name, 6)
        for _, tbl in ipairs({"Districts", "Buildings", "Units"}) do
            if GameInfo[tbl] ~= nil and GameInfo[tbl][t] ~= nil then return true end
        end
        if GameInfo.Improvements ~= nil then
            for row in GameInfo.Improvements() do
                if row.Icon == name then return true end
            end
        end
        return false
    end)
    return ok and found
end
for i, s in ipairs(sets) do
    local function fail(reason, detail)
        print("SET|" .. i .. "|ERR|" .. reason .. "|" .. civmcpClean(detail))
    end
    local existing
    local created = false
    local ok, err = pcall(function()
        if s.x < 0 or s.y < 0 or s.x >= W or s.y >= H then
            fail("OFF_MAP", "map is " .. W .. "x" .. H)
            return
        end
        if not iconKnown(s.i) then fail("BAD_ICON", s.i) return end
        existing = civmcpPinAt(s.x, s.y)
        if existing ~= nil and existing:GetID() ~= s.e then
            fail("OCCUPIED", existing:GetID() .. " " .. tostring(existing:GetName()))
            return
        end
        local pin = existing or cfg:GetMapPin(s.x, s.y)
        if pin == nil then fail("CREATE_FAILED", "GetMapPin returned nil") return end
        created = (existing == nil)
        local miss = civmcpMissing(pin, """
    + _lua_list(_PIN_METHODS_WRITE)
    + """, "MapPin")
        if miss then error("PIN_API_MISSING " .. miss) end
        pin:SetName(s.n)
        pin:SetIconName(s.i)
        if created and civmcpHas(pin, "SetVisibility") then pin:SetVisibility(me) end
        changes = changes + 1
        placed[i] = true
        print("SET|" .. i .. "|OK|" .. pin:GetID() .. "|" .. pin:GetHexX() .. "|" .. pin:GetHexY()
            .. "|" .. (created and 1 or 0) .. "|" .. civmcpClean(pin:GetIconName())
            .. "|" .. civmcpClean(pin:GetName()))
    end)
    if not ok then
        if created then
            pcall(function()
                local stray = civmcpPinAt(s.x, s.y)
                if stray ~= nil then cfg:DeleteMapPin(stray:GetID()) changes = changes + 1 end
            end)
        end
        fail("LUA", err)
    end
end
for _, r in ipairs(removes) do
    local ok, err = pcall(function()
        if r[4] > 0 and not placed[r[4]] then
            print("DEL|SKIPPED|" .. r[1] .. "|" .. r[2] .. "|" .. r[3] .. "|")
            return
        end
        local p
        if r[1] >= 0 then p = civmcpPinById(r[1]) else p = civmcpPinAt(r[2], r[3]) end
        if p == nil then
            print("DEL|GONE|" .. r[1] .. "|" .. r[2] .. "|" .. r[3] .. "|")
            return
        end
        local id, x, y, name = p:GetID(), p:GetHexX(), p:GetHexY(), p:GetName()
        local tail = "|" .. id .. "|" .. x .. "|" .. y .. "|" .. civmcpClean(name)
        if r[1] >= 0 and r[2] >= 0 and (x ~= r[2] or y ~= r[3]) then
            print("DEL|MOVED" .. tail)
        elseif not marked(name) then
            print("DEL|NOT_MINE" .. tail)
        else
            cfg:DeleteMapPin(id)
            changes = changes + 1
            print("DEL|OK" .. tail)
        end
    end)
    if not ok then print("DEL|ERR|" .. r[1] .. "|" .. r[2] .. "|" .. r[3] .. "|" .. civmcpClean(err)) end
end
local sent = 0
if changes > 0 then
    Network.BroadcastPlayerInfo()
    sent = 1
end
print("DONE|" .. changes .. "|" .. sent)
print(\""""
    + SENTINEL
    + """\")"""
)

_LUA_STOCK = (
    "local stock = {"
    + ", ".join(f"[{lua_str(n)}] = true" for n in (*STOCK_PIN_ICONS, *EXTRA_PIN_ICONS))
    + "}"
)

_MAX_COORD = 10_000


def _coord(value: object, what: str) -> int:
    n = lua_int(value, what)
    if n < 0 or n > _MAX_COORD:
        raise ValueError(f"Invalid {what} {value!r}: outside the map")
    return n


def _pin_id(value: object) -> int:
    n = lua_int(value, "pin id")
    if n < 0:
        raise ValueError(f"Invalid pin id {value!r}")
    return n


def _removal_rows(
    ids: Sequence[object], coords: Sequence[Sequence[object]]
) -> list[str]:
    """Lua rows ``{id, x, y, dep}``.

    ``ids`` holds ints, guarded ``(id, x, y)`` or dependent ``(id, x, y,
    set_index)`` (0-based index of the set that must succeed first).
    """
    rows: list[str] = []
    for item in ids:
        if isinstance(item, (tuple, list)):
            if len(item) not in (3, 4):
                raise ValueError(f"Invalid pin reference {item!r}: expected (id, x, y)")
            dep = 0
            if len(item) == 4:
                dep = lua_int(item[3], "set index") + 1
                if dep < 0:
                    raise ValueError(f"Invalid set index {item[3]!r}")
            rows.append(
                f"{{{_pin_id(item[0])}, {_coord(item[1], 'x')}, "
                f"{_coord(item[2], 'y')}, {dep}}}"
            )
        else:
            rows.append(f"{{{_pin_id(item)}, -1, -1, 0}}")
    for pair in coords:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise ValueError(f"Invalid coordinates {pair!r}: expected (x, y)")
        rows.append(f"{{-1, {_coord(pair[0], 'x')}, {_coord(pair[1], 'y')}, 0}}")
    if len(rows) > MAX_PIN_BATCH * 2:
        raise ValueError(f"Too many pins in one call (limit {MAX_PIN_BATCH * 2})")
    return rows


def _need_prefix(require_marker: bool) -> str:
    return lua_str(PIN_MARKER) if require_marker else "false"


def build_set_pins(
    pins: Sequence[Mapping[str, Any]],
    remove: Sequence[object] = (),
    *,
    remove_requires_marker: bool = True,
) -> str:
    """Create or update a batch of pins in one chunk (InGame context).

    Each pin is a mapping with ``x``, ``y``, ``name`` (the full in-game
    name), ``icon`` (any form ``normalize_pin_icon`` accepts) and optional
    ``expect_id``: the id of the pin already on that tile which may be
    overwritten. Without it (or with -1) the tile must be empty — a pin
    found there is reported as ``OCCUPIED`` and left alone, so a player's pin
    is never overwritten by accident.

    ``remove`` lists pins to delete after the sets, as ids, guarded
    ``(id, x, y)`` triples (deleted only if that id is still on that tile) or
    ``(id, x, y, set_index)`` — deleted only if that set succeeded, which is
    how a keyed pin moves without being lost when the new tile is refused.
    With ``remove_requires_marker`` they must also still carry the server's
    marker. One ``Network.BroadcastPlayerInfo()`` at the end.
    """
    if isinstance(pins, (str, bytes, Mapping)) or not isinstance(pins, Sequence):
        raise ValueError("pins must be a list of {x, y, label, icon} objects")
    if len(pins) > MAX_PIN_BATCH:
        raise ValueError(f"Too many pins in one call (limit {MAX_PIN_BATCH})")
    rows: list[str] = []
    for pin in pins:
        if not isinstance(pin, Mapping):
            raise ValueError(f"Invalid pin {pin!r}: expected an object")
        name = pin.get("name", "")
        if not isinstance(name, str):
            raise ValueError(f"Invalid pin name {name!r}: expected text")
        if len(name) > _NAME_OUTPUT_CAP:
            raise ValueError("Pin name too long")
        expect = pin.get("expect_id")
        rows.append(
            "{"
            f"x={_coord(pin.get('x'), 'x')}, y={_coord(pin.get('y'), 'y')}, "
            f"n={lua_str(name)}, i={lua_str(normalize_pin_icon(pin.get('icon')))}, "
            f"e={-1 if expect is None else lua_int(expect, 'expect_id')}"
            "}"
        )
    removes = _removal_rows(remove, ())
    return (
        _prelude(_CFG_METHODS_WRITE, mutating=True)
        + f"\nlocal needPrefix = {_need_prefix(remove_requires_marker)}"
        + f"\nlocal removes = {{{', '.join(removes)}}}"
        + f"\nlocal sets = {{{', '.join(rows)}}}"
        + f"\n{_LUA_STOCK}"
        + _LUA_APPLY
    )


def build_remove_pins(
    ids: Sequence[object] = (),
    coords: Sequence[Sequence[object]] = (),
    *,
    require_marker: bool = True,
) -> str:
    """Delete pins by id and/or by tile in one chunk (InGame context).

    ``ids`` holds pin ids, or guarded ``(id, x, y)`` triples that delete the
    pin only if that id is still on that tile (pin ids are reused, so an id
    alone can come to mean a different pin). ``coords`` holds ``(x, y)``
    tiles. With ``require_marker`` (the default) a pin whose name does not
    carry the server's marker is reported as ``NOT_MINE`` and kept.
    """
    removes = _removal_rows(ids, coords)
    return (
        _prelude(_CFG_METHODS_WRITE, mutating=True)
        + f"\nlocal needPrefix = {_need_prefix(require_marker)}"
        + f"\nlocal removes = {{{', '.join(removes)}}}"
        + "\nlocal sets = {}"
        + f"\n{_LUA_STOCK}"
        + _LUA_APPLY
    )


def build_clear_pins(ids: Sequence[object], *, require_marker: bool = True) -> str:
    """Delete a set of pins by id (see ``build_remove_pins``)."""
    return build_remove_pins(ids=ids, require_marker=require_marker)


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------

_PIN_ERRORS = {
    "ERR:NO_LOCAL_PLAYER": "no local player (observer or autoplay)",
    "ERR:NO_PLAYER_CONFIG": "the local player has no configuration",
}


def _raise_on_error(lines: list[str]) -> None:
    for line in lines:
        if line.startswith("ERR:PIN_API_MISSING|"):
            raise ValueError(
                "Map pins are not available: the game does not expose "
                f"{line.split('|', 1)[1]}"
            )
        if line.startswith("ERR:"):
            raise ValueError(
                f"Map pins are not available: {_PIN_ERRORS.get(line, line)}"
            )


def parse_list_pins_response(lines: list[str]) -> MapPinList:
    """Parse ``build_list_pins_query`` output. Pins come back sorted by id."""
    _raise_on_error(lines)
    result = MapPinList()
    complete = False
    for line in lines:
        if line.startswith("PIN|"):
            p = line.split("|", 7)
            if len(p) < 8:
                continue
            try:
                result.pins.append(
                    MapPin(
                        id=_int(p[1]),
                        x=_int(p[2]),
                        y=_int(p[3]),
                        icon=p[4],
                        visibility=_int(p[5]),
                        visible=p[6] == "1",
                        name=p[7],
                    )
                )
            except ValueError:
                continue
        elif line.startswith("PINS|"):
            p = line.split("|")
            if len(p) >= 5:
                result.player_id = _int(p[2])
                result.width = _int(p[3])
                result.height = _int(p[4])
                complete = True
    if not complete:
        raise ValueError("Map pin query returned no summary line (game busy?)")
    result.pins.sort(key=lambda pin: pin.id)
    return result


def parse_pin_batch_response(lines: list[str]) -> PinBatchResult:
    """Parse the output of ``build_set_pins`` / ``build_remove_pins``.

    ``PinSet.index`` is 0-based (the position in the list given to the
    builder); Lua prints it 1-based.
    """
    _raise_on_error(lines)
    result = PinBatchResult()
    for line in lines:
        if line.startswith("SET|"):
            p = line.split("|", 8)
            try:
                if len(p) >= 9 and p[2] == "OK":
                    result.sets.append(
                        PinSet(
                            index=_int(p[1]) - 1,
                            ok=True,
                            id=_int(p[3]),
                            x=_int(p[4]),
                            y=_int(p[5]),
                            created=p[6] == "1",
                            icon=p[7],
                            name=p[8],
                        )
                    )
                elif len(p) >= 4 and p[2] == "ERR":
                    result.sets.append(
                        PinSet(
                            index=_int(p[1]) - 1,
                            ok=False,
                            error=p[3],
                            detail="|".join(p[4:]).strip(),
                        )
                    )
            except ValueError:
                continue
        elif line.startswith("DEL|"):
            p = line.split("|", 5)
            if len(p) < 6:
                continue
            try:
                result.removals.append(
                    PinRemoval(
                        status=p[1],
                        id=_int(p[2]),
                        x=_int(p[3]),
                        y=_int(p[4]),
                        name=p[5],
                    )
                )
            except ValueError:
                continue
        elif line.startswith("DONE|"):
            p = line.split("|")
            if len(p) >= 3:
                result.changes = _int(p[1])
                result.broadcast = p[2] == "1"
                result.complete = True
    return result
