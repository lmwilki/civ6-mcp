#!/usr/bin/env python
"""Probe the map-pin API against a live game.

The pin tools (set_map_pins / list_map_pins / clear_map_pins) were written
from the base game's UI scripts and tested against a stand-in. This answers
what only a running game can:

  * do the calls work from the tuner's InGame state at all?
  * does ``GetMapPin(x, y)`` create a pin, and what does a new pin look like?
  * which ``SetVisibility`` value shows the pin to the local player?
  * does ``Network.BroadcastPlayerInfo()`` raise ``Events.PlayerInfoChanged``
    (what MapPinManager redraws on), and does a flag appear without the pin
    popup being opened?
  * which icon names are accepted, how long may a name be, does delete work,
    are ids reused?

It places test pins on empty tiles near the capital, all named ``~ PROBE ...``,
and removes them at the end. It never edits or deletes a pin it did not
create, and checks at the end that the pins that were already there are
unchanged. Start a single-player game, stay on the map (no popup open), then:

    python scripts/map_pin_probe.py            # run, report, clean up
    python scripts/map_pin_probe.py --keep     # leave the test pins to look at
    python scripts/map_pin_probe.py --list     # just list every pin (read-only)
    python scripts/map_pin_probe.py --cleanup  # remove leftover "~ PROBE" pins

Connects with ``GameConnection()``: through the tuner broker when one is
running, otherwise straight to the game (stop the MCP server first then —
the game allows one tuner connection).

To learn whether pins and their ids survive a reload: run with ``--keep``,
note the ids, save, load that save, run ``--list``.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from civ_mcp import lua as lq  # noqa: E402
from civ_mcp.connection import GameConnection, LuaError  # noqa: E402
from civ_mcp.lua._helpers import SENTINEL  # noqa: E402

PROBE_PREFIX = "~ PROBE"  # every pin the probe creates is named with this

# Tried on one scratch pin, then read back. The stock list, the two extras the
# popup adds, one or two of each database family, and two that should not exist.
ICONS_TO_TRY = (
    *lq.STOCK_PIN_ICONS,
    *lq.EXTRA_PIN_ICONS,
    "ICON_DISTRICT_CITY_CENTER",
    "ICON_DISTRICT_CAMPUS",
    "ICON_DISTRICT_INDUSTRIAL_ZONE",
    "ICON_DISTRICT_WONDER",
    "ICON_BUILDING_PYRAMIDS",
    "ICON_BUILDING_MONUMENT",
    "ICON_IMPROVEMENT_MINE",
    "ICON_UNIT_SETTLER",
    "ICON_UNIT_WARRIOR",
    "ICON_DISTRICT_NOT_A_REAL_ONE",
    "NOT_AN_ICON",
)

# Left on the map by --keep so each icon family can be judged by eye.
SHOWCASE = (
    ("circle", "ICON_MAP_PIN_CIRCLE"),
    ("city", "ICON_DISTRICT_CITY_CENTER"),
    ("campus", "ICON_DISTRICT_CAMPUS"),
    ("wonder", "ICON_BUILDING_PYRAMIDS"),
    ("mine", "ICON_IMPROVEMENT_MINE"),
    ("settler", "ICON_UNIT_SETTLER"),
    ("bogus", "ICON_DISTRICT_NOT_A_REAL_ONE"),
)

NAME_LENGTHS = (20, 21, 32, 64, 128, 300)

# Wraps a step. ``out(tag, ...)`` prints one cleaned, pipe-joined line; a Lua
# error inside the step becomes a FAIL line instead of aborting the probe.
_FRAME = """
local me = Game.GetLocalPlayer()
local cfg = PlayerConfigurations and PlayerConfigurations[me]
local function clean(v)
    local t = string.gsub(tostring(v), "[%c|]", " ")
    if #t > 150 then t = string.sub(t, 1, 150) .. "..." end
    return t
end
local function out(...)
    local t = {}
    for i = 1, select("#", ...) do t[#t + 1] = clean((select(i, ...))) end
    print(table.concat(t, "|"))
end
local function has(obj, name)
    if obj == nil then return false end
    local ok, v = pcall(function() return obj[name] end)
    return ok and v ~= nil
end
local function try(obj, name, ...)
    if not has(obj, name) then return "<no " .. name .. ">" end
    local args = {...}
    local ok, v = pcall(function() return obj[name](obj, (unpack or table.unpack)(args)) end)
    if not ok then return "<error: " .. tostring(v) .. ">" end
    return v
end
local function pinAt(x, y)
    for _, p in pairs(cfg:GetMapPins() or {}) do
        if p:GetHexX() == x and p:GetHexY() == y then return p end
    end
    return nil
end
local function count()
    local n = 0
    for _ in pairs(cfg:GetMapPins() or {}) do n = n + 1 end
    return n
end
local function flags()
    -- MapPinManager's flag instances: total and currently shown
    if ContextPtr == nil or not has(ContextPtr, "LookUpControl") then return "n/a", "n/a" end
    local c = ContextPtr:LookUpControl("/InGame/MapPinManager/MapPinFlags")
    if c == nil or not has(c, "GetChildren") then return "n/a", "n/a" end
    local total, shown = 0, 0
    for _, child in ipairs(c:GetChildren()) do
        total = total + 1
        if has(child, "IsHidden") and not child:IsHidden() then shown = shown + 1 end
    end
    return total, shown
end
local ok, err = pcall(function()
@BODY@
end)
if not ok then out("FAIL", err) end
print("@SENTINEL@")
"""


class Probe:
    def __init__(self, conn) -> None:
        self.conn = conn
        self.created: list[tuple[int, int]] = []  # tiles the probe put a pin on
        self.free: list[tuple[int, int]] = []
        self.me = 0
        self.notes: list[str] = []

    async def lua(self, body: str, timeout: float = 15.0) -> list[list[str]]:
        code = _FRAME.replace("@BODY@", body).replace("@SENTINEL@", SENTINEL)
        try:
            lines = await self.conn.execute_write(code, timeout=timeout)
        except LuaError as e:
            return [["FAIL", f"chunk rejected: {e}"]]
        return [ln.split("|") for ln in lines]

    def take(self) -> tuple[int, int]:
        if not self.free:
            raise RuntimeError("ran out of empty tiles near the capital")
        tile = self.free.pop(0)
        self.created.append(tile)
        return tile

    # -- steps -------------------------------------------------------------

    async def environment(self) -> bool:
        rows = await self.lua(
            """
out("ME", me)
out("GLOBAL", "PlayerConfigurations", PlayerConfigurations ~= nil)
out("GLOBAL", "Network", Network ~= nil)
out("GLOBAL", "Events", Events ~= nil)
out("GLOBAL", "ContextPtr", ContextPtr ~= nil)
out("GLOBAL", "IconManager", IconManager ~= nil)
out("GLOBAL", "ChatTargetTypes", ChatTargetTypes ~= nil)
out("API", "Network.BroadcastPlayerInfo", has(Network, "BroadcastPlayerInfo"))
for _, n in ipairs({"GetMapPins", "GetMapPin", "GetMapPinID", "DeleteMapPin"}) do
    out("API", "PlayerConfiguration." .. n, has(cfg, n))
end
if ChatTargetTypes ~= nil then
    for _, n in ipairs({"NO_CHATTARGET", "CHATTARGET_ALL", "CHATTARGET_TEAM", "CHATTARGET_PLAYER"}) do
        out("CHAT", n, ChatTargetTypes[n])
    end
end
out("MODE", "multiplayer", try(GameConfiguration, "IsAnyMultiplayer"))
out("MODE", "hotseat", try(GameConfiguration, "IsHotseat"))
local w, h = Map.GetGridSize()
out("GRID", w, h)
local cx, cy = -1, -1
pcall(function()
    local cap = Players[me]:GetCities():GetCapitalCity()
    cx, cy = cap:GetX(), cap:GetY()
end)
if cx < 0 then
    pcall(function()
        for _, u in Players[me]:GetUnits():Members() do cx, cy = u:GetX(), u:GetY() break end
    end)
end
out("CAPITAL", cx, cy)
out("COUNT", count())
out("FLAGS", flags())
local popup = ContextPtr and has(ContextPtr, "LookUpControl") and ContextPtr:LookUpControl("/InGame/MapPinPopup")
out("POPUP_HIDDEN", popup and popup:IsHidden())
"""
        )
        _show("1. Environment (tuner InGame state)", rows)
        facts = {(r[0], r[1]): r[2:] for r in rows if len(r) > 2}
        self.me = int(float(_first(rows, "ME", "0")))
        needed = [
            ("API", "Network.BroadcastPlayerInfo"),
            ("API", "PlayerConfiguration.GetMapPins"),
            ("API", "PlayerConfiguration.GetMapPin"),
            ("API", "PlayerConfiguration.DeleteMapPin"),
        ]
        missing = [name for kind, name in needed if facts.get((kind, name)) != ["true"]]
        if missing or any(r[0] == "FAIL" for r in rows):
            print(f"\nSTOP: required API missing or failing: {missing or rows}")
            return False
        cap = next((r for r in rows if r[0] == "CAPITAL"), None)
        grid = next((r for r in rows if r[0] == "GRID"), None)
        if not cap or not grid or int(float(cap[1])) < 0:
            print("\nSTOP: could not find the capital or a unit to work near")
            return False
        await self.pick_tiles(
            int(float(cap[1])),
            int(float(cap[2])),
            int(float(grid[1])),
            int(float(grid[2])),
        )
        return True

    async def pick_tiles(self, cx: int, cy: int, w: int, h: int) -> None:
        rows = await self.lua(
            f"""
local cx, cy, w, h = {cx}, {cy}, {w}, {h}
for dy = -4, 4 do
    for dx = -4, 4 do
        local x, y = cx + dx, cy + dy
        if x >= 0 and y >= 0 and x < w and y < h and pinAt(x, y) == nil then
            local d = math.max(math.abs(dx), math.abs(dy))
            pcall(function() d = Map.GetPlotDistance(cx, cy, x, y) end)
            if d >= 2 and d <= 4 then out("TILE", d, x, y) end
        end
    end
end
"""
        )
        tiles = sorted(
            (int(float(r[1])), int(float(r[3])), int(float(r[2])))
            for r in rows
            if r[0] == "TILE"
        )
        self.free = [(x, y) for _, y, x in tiles]
        print(
            f"   {len(self.free)} empty tiles 2-4 from ({cx},{cy}) available for test pins"
        )

    async def snapshot(self) -> list[tuple[str, ...]]:
        rows = await self.lua(
            """
for _, p in pairs(cfg:GetMapPins() or {}) do
    out("PIN", p:GetID(), p:GetHexX(), p:GetHexY(), try(p, "GetIconName"),
        try(p, "GetVisibility"), try(p, "IsVisible", me), try(p, "GetName"))
end
"""
        )
        return sorted(tuple(r[1:]) for r in rows if r[0] == "PIN")

    async def create(self) -> None:
        x, y = self.take()
        rows = await self.lua(
            f"""
local x, y = {x}, {y}
local before = count()
local pin = cfg:GetMapPin(x, y)
out("RETURNED", pin ~= nil)
out("COUNT_BEFORE_AFTER", before, count())
if pin ~= nil then
    out("NEW_PIN", "id", try(pin, "GetID"))
    out("NEW_PIN", "xy", try(pin, "GetHexX"), try(pin, "GetHexY"))
    out("NEW_PIN", "name", try(pin, "GetName"))
    out("NEW_PIN", "icon", try(pin, "GetIconName"))
    out("NEW_PIN", "visibility", try(pin, "GetVisibility"))
    out("NEW_PIN", "IsVisible(me)", try(pin, "IsVisible", me))
    out("NEW_PIN", "IsPrivate", try(pin, "IsPrivate"))
    out("NEW_PIN", "owner", try(pin, "GetPlayerID"))
    for _, n in ipairs({{"SetName", "SetIconName", "SetVisibility"}}) do
        out("API", "MapPin." .. n, has(pin, n))
    end
    pin:SetName("{PROBE_PREFIX} create")
    local again = cfg:GetMapPin(x, y)
    out("SECOND_CALL_SAME_PIN", again ~= nil and again:GetID() == pin:GetID(), count())
    out("KEYED_BY_ID", (cfg:GetMapPins() or {{}})[pin:GetID()] ~= nil)
    out("GetMapPinID", has(cfg, "GetMapPinID") and cfg:GetMapPinID(pin:GetID()) ~= nil)
    if has(pin, "SetVisibility") then pin:SetVisibility(me) end
end
"""
        )
        _show(f"2. GetMapPin({x},{y}) on an empty tile", rows)

    async def visibility(self) -> None:
        candidates = [
            ("me", "me"),
            ("default", "nil"),  # left as GetMapPin made it
            ("all", "CHATTARGET_ALL"),
            ("team", "CHATTARGET_TEAM"),
            ("none", "NO_CHATTARGET"),
        ]
        body = []
        for label, expr in candidates:
            x, y = self.take()
            value = (
                "me"
                if expr == "me"
                else "nil"
                if expr == "nil"
                else f"(ChatTargetTypes and ChatTargetTypes.{expr})"
            )
            body.append(
                f"""
do
    local pin = cfg:GetMapPin({x}, {y})
    pin:SetName("{PROBE_PREFIX} vis {label}")
    pin:SetIconName("ICON_MAP_PIN_SUN")
    local v = {value}
    if v ~= nil then pin:SetVisibility(v) end
    out("VIS", "{label}", "set=" .. tostring(v), "GetVisibility=" .. tostring(try(pin, "GetVisibility")),
        "IsVisible(me)=" .. tostring(try(pin, "IsVisible", me)), "IsPrivate=" .. tostring(try(pin, "IsPrivate")),
        "at {x},{y}")
end"""
            )
        rows = await self.lua("\n".join(body))
        _show("3. SetVisibility values (one test pin each, sun icon)", rows)
        shown = [r[1] for r in rows if r[0] == "VIS" and "IsVisible(me)=true" in r]
        self.notes.append(
            "visibility values that report IsVisible(me)=true: "
            + (", ".join(shown) or "NONE")
            + "   (the tools use 'me', as the game's popup does)"
        )

    async def broadcast(self) -> None:
        rows = await self.lua(
            """
__civmcp_pin_probe = { n = 0 }
__civmcp_pin_probe.fn = function() __civmcp_pin_probe.n = __civmcp_pin_probe.n + 1 end
out("HOOKED", pcall(function() Events.PlayerInfoChanged.Add(__civmcp_pin_probe.fn) end))
out("FLAGS_BEFORE", flags())
Network.BroadcastPlayerInfo()
out("EVENT_COUNT_SAME_CHUNK", __civmcp_pin_probe.n)
"""
        )
        await asyncio.sleep(1.0)
        rows += await self.lua(
            """
local p = __civmcp_pin_probe
out("EVENT_COUNT_AFTER_1S", p and p.n)
if p then pcall(function() Events.PlayerInfoChanged.Remove(p.fn) end) end
__civmcp_pin_probe = nil
out("FLAGS_AFTER", flags())
out("PIN_COUNT", count())
local popup = ContextPtr and has(ContextPtr, "LookUpControl") and ContextPtr:LookUpControl("/InGame/MapPinPopup")
out("POPUP_HIDDEN", popup and popup:IsHidden())
"""
        )
        _show("7. Network.BroadcastPlayerInfo() -> redraw", rows)
        fired = _first(rows, "EVENT_COUNT_AFTER_1S", "0")
        self.notes.append(
            f"Events.PlayerInfoChanged fired {fired} time(s) after the broadcast"
            + (
                ""
                if fired not in ("0", "nil")
                else "  <-- flags will NOT redraw by themselves"
            )
        )
        self.notes.append(
            "MapPinManager flag controls (total, shown): before "
            f"{_rest(rows, 'FLAGS_BEFORE')} -> after {_rest(rows, 'FLAGS_AFTER')}; "
            f"popup hidden: {_first(rows, 'POPUP_HIDDEN', '?')}"
        )

    async def icons(self) -> None:
        x, y = self.take()
        names = ", ".join(f'"{n}"' for n in ICONS_TO_TRY)
        rows = await self.lua(
            f"""
local pin = cfg:GetMapPin({x}, {y})
pin:SetName("{PROBE_PREFIX} icons")
pin:SetVisibility(me)
for _, name in ipairs({{{names}}}) do
    local ok, err = pcall(function() pin:SetIconName(name) end)
    local atlas = "n/a"
    if IconManager ~= nil then
        atlas = ""
        for _, size in ipairs({{24, 26, 32}}) do
            local found = false
            pcall(function()
                local _, _, sheet = IconManager:FindIconAtlas(name, size)
                found = sheet ~= nil
            end)
            if found then atlas = atlas .. size .. " " end
        end
        if atlas == "" then atlas = "none" end
    end
    out("ICON", name, ok and "stored" or ("error " .. tostring(err)),
        "reads=" .. tostring(try(pin, "GetIconName")), "atlas=" .. atlas)
end
pin:SetIconName("ICON_MAP_PIN_NO")
"""
        )
        _show(
            f"4. Icon names on a scratch pin at ({x},{y}) "
            "(atlas = sizes IconManager has art for)",
            rows,
        )
        bad = [r[1] for r in rows if r[0] == "ICON" and r[1] not in r[3]]
        self.notes.append(
            "icon names NOT stored as given: " + (", ".join(bad) or "none")
        )
        body = []
        for label, icon in SHOWCASE:
            sx, sy = self.take()
            body.append(
                f"""
do
    local pin = cfg:GetMapPin({sx}, {sy})
    pin:SetName("{PROBE_PREFIX} {label}")
    pin:SetIconName("{icon}")
    pin:SetVisibility(me)
    out("SHOWCASE", "{label}", "{icon}", "at {sx},{sy}")
end"""
            )
        _show("   Showcase pins, one per icon family", await self.lua("\n".join(body)))

    async def names(self) -> None:
        x, y = self.take()
        lengths = ", ".join(str(n) for n in NAME_LENGTHS)
        rows = await self.lua(
            f"""
local pin = cfg:GetMapPin({x}, {y})
pin:SetIconName("ICON_MAP_PIN_SQUARE")
pin:SetVisibility(me)
for _, n in ipairs({{{lengths}}}) do
    local name = "{PROBE_PREFIX} " .. string.rep("x", n - {len(PROBE_PREFIX) + 1})
    local ok, err = pcall(function() pin:SetName(name) end)
    local got = pin:GetName()
    out("LEN", n, ok and "ok" or ("error " .. tostring(err)),
        "reads " .. tostring(got and #got) .. " chars", got == name and "intact" or "CHANGED")
end
for _, case in ipairs({{
    {{"pipe", "{PROBE_PREFIX} a|b"}},
    {{"markup", "{PROBE_PREFIX} [ICON_Science]+4"}},
    {{"non-ascii", "{PROBE_PREFIX} caf\\195\\169"}},
    {{"empty", ""}},
}}) do
    pcall(function() pin:SetName(case[2]) end)
    local got = pin:GetName()
    out("NAME", case[1], got == case[2] and "intact" or ("CHANGED to " .. tostring(got)), got == nil and "nil" or #got)
end
pin:SetName("{_sized(20)}")
"""
        )
        _show(f"5. Names on a pin at ({x},{y})", rows)
        intact = [int(r[1]) for r in rows if r[0] == "LEN" and "intact" in r]
        self.notes.append(
            f"longest name that round-trips: {max(intact) if intact else 'none'} "
            f"characters (tried {NAME_LENGTHS}); the popup's edit box allows 20"
        )
        lx, ly = self.take()
        await self.lua(
            f"""
local pin = cfg:GetMapPin({lx}, {ly})
pin:SetIconName("ICON_MAP_PIN_SQUARE")
pin:SetVisibility(me)
pin:SetName("{_sized(40)}")
"""
        )

    async def delete(self) -> None:
        x, y = self.take()
        rows = await self.lua(
            f"""
local pin = cfg:GetMapPin({x}, {y})
pin:SetName("{PROBE_PREFIX} delete")
local id, before = pin:GetID(), count()
cfg:DeleteMapPin(id)
out("DELETED", pinAt({x}, {y}) == nil, "count " .. before .. " -> " .. count())
local again = cfg:GetMapPin({x}, {y})
again:SetName("{PROBE_PREFIX} recreated")
again:SetVisibility(me)
out("ID_REUSED", again:GetID() == id, "old " .. id .. " new " .. again:GetID())
"""
        )
        _show(f"6. DeleteMapPin, then create again at ({x},{y})", rows)
        self.notes.append(
            "delete works: "
            + _first(rows, "DELETED", "?")
            + "; freed id reused: "
            + _first(rows, "ID_REUSED", "?")
        )

    async def remove_created(self) -> int:
        """Delete pins on tiles the probe used — and only if still probe pins."""
        if not self.created:
            return 0
        tiles = ", ".join(f"{{{x}, {y}}}" for x, y in self.created)
        rows = await self.lua(
            f"""
local n = 0
for _, t in ipairs({{{tiles}}}) do
    local p = pinAt(t[1], t[2])
    if p ~= nil then
        local name = p:GetName()
        if name == nil or name == "" or string.sub(name, 1, {len(PROBE_PREFIX)}) == "{PROBE_PREFIX}" then
            cfg:DeleteMapPin(p:GetID())
            n = n + 1
        else
            out("LEFT", t[1], t[2], name)
        end
    end
end
if n > 0 then Network.BroadcastPlayerInfo() end
out("REMOVED", n)
"""
        )
        for r in rows:
            if r[0] in ("LEFT", "FAIL"):
                print("   ", " | ".join(r))
        return int(float(_first(rows, "REMOVED", "0")))


def _sized(n: int) -> str:
    """A probe name of exactly ``n`` characters that says how long it is."""
    return f"{PROBE_PREFIX} {n} chars 0123456789012345678901234567890"[:n]


def _show(title: str, rows: list[list[str]]) -> None:
    print(f"\n{title}")
    for r in rows:
        mark = "!! " if r[0] == "FAIL" else "   "
        print(mark + " | ".join(r))


def _first(rows: list[list[str]], tag: str, default: str) -> str:
    for r in rows:
        if r[0] == tag and len(r) > 1:
            return r[1]
    return default


def _rest(rows: list[list[str]], tag: str) -> str:
    for r in rows:
        if r[0] == tag:
            return "(" + ", ".join(r[1:]) + ")"
    return "(?)"


async def run_probe(conn, keep: bool) -> bool:
    probe = Probe(conn)
    if not await probe.environment():
        return False
    before = await probe.snapshot()
    print(f"   {len(before)} pin(s) already on the map; they will not be touched")
    try:
        for step in (
            probe.create,
            probe.visibility,
            probe.icons,
            probe.names,
            probe.delete,
            probe.broadcast,
        ):
            try:
                await step()
            except RuntimeError as e:
                print(f"\n!! {step.__name__} skipped: {e}")
    finally:
        if not keep:
            removed = await probe.remove_created()
            print(f"\n8. Cleanup: removed {removed} test pin(s)")
    after = await probe.snapshot()
    survivors = [p for p in after if p in before]
    untouched = len(survivors) == len(before)
    extra = [p for p in after if p not in before]

    print("\n" + "=" * 72)
    print("SUMMARY")
    for note in probe.notes:
        print(" *", note)
    print(
        " * pins that were there before the probe: "
        + ("all unchanged" if untouched else "CHANGED — compare the lists above")
    )
    if keep:
        print(f" * {len(extra)} test pin(s) left on the map (--keep):")
        for p in extra:
            print(
                f"     #{p[0]} ({p[1]},{p[2]}) {p[6]!r} icon={p[3]} vis={p[4]} shown={p[5]}"
            )
        print(
            "\nLOOK AT THE MAP near your capital (do not open the pin popup first):\n"
            "  1. Are the '~ PROBE ...' flags there at all, without any click?\n"
            "     If not, open the pin list (pin button above the minimap): are\n"
            "     they listed? Do the flags appear after that?\n"
            "  2. The five sun pins '~ PROBE vis <x>': which are visible? Compare\n"
            "     with IsVisible(me) in section 3.\n"
            "  3. The showcase pins: circle (stock), city and campus (hex icon in\n"
            "     the pin head), wonder (colour), mine (grey), settler (white).\n"
            "     Which draw their icon, which draw a '?' (bogus should)?\n"
            "  4. The two square pins: is the 20-character label readable, and how\n"
            "     is the 40-character one drawn (cut, overflowing, fine)?\n"
            "  5. Click one probe pin: does the popup show its name and icon, and\n"
            "     does OK keep the '~ ' at the start?\n"
            "  6. Did the camera move or any window open during the run? (It should not.)\n"
            "Then: save, load that save, run --list (same pins? same ids?), and\n"
            "finish with --cleanup."
        )
    elif extra:
        print(f" * WARNING: {len(extra)} pin(s) remain that were not there before:")
        for p in extra:
            print(f"     #{p[0]} ({p[1]},{p[2]}) {p[6]!r}")
        print("   run --cleanup to remove any named '~ PROBE'")
    return untouched


async def run_list(conn) -> None:
    listing = lq.parse_list_pins_response(
        await conn.execute_write(lq.build_list_pins_query())
    )
    print(
        f"{len(listing.pins)} pin(s) for player {listing.player_id} "
        f"on a {listing.width}x{listing.height} map"
    )
    for p in listing.pins:
        print(
            f"  #{p.id} ({p.x},{p.y}) {p.name!r} icon={p.icon} "
            f"visibility={p.visibility} shown={p.visible}"
        )


async def run_cleanup(conn) -> None:
    """Remove every pin named '~ PROBE...' — nothing else."""
    listing = lq.parse_list_pins_response(
        await conn.execute_write(lq.build_list_pins_query())
    )
    targets = [p for p in listing.pins if p.name.startswith(PROBE_PREFIX)]
    probe = Probe(conn)
    probe.created = [(p.x, p.y) for p in targets]
    # remove_created re-checks each name in the game before deleting; a blank
    # name cannot be selected here, so only '~ PROBE' pins go.
    removed = await probe.remove_created()
    print(
        f"removed {removed} of {len(targets)} '{PROBE_PREFIX}' pin(s); "
        f"{len(listing.pins) - len(targets)} other pin(s) untouched"
    )


async def _main(args: argparse.Namespace) -> int:
    conn = GameConnection()
    try:
        await conn.connect()
        via = "tuner broker" if conn.via_broker else "game"
        print(f"connected to the {via} on port {conn.port}")
        if args.list:
            await run_list(conn)
        elif args.cleanup:
            await run_cleanup(conn)
        else:
            ok = await run_probe(conn, keep=args.keep)
            return 0 if ok else 1
    except ConnectionError as e:
        print(f"Cannot reach the game: {e}")
        return 2
    except ValueError as e:
        print(f"Error: {e}")
        return 1
    finally:
        await conn.disconnect()
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument(
        "--keep", action="store_true", help="leave the test pins on the map"
    )
    mode.add_argument("--list", action="store_true", help="list all pins and exit")
    mode.add_argument(
        "--cleanup", action="store_true", help="remove leftover '~ PROBE' pins"
    )
    sys.exit(asyncio.run(_main(ap.parse_args())))


if __name__ == "__main__":
    main()
