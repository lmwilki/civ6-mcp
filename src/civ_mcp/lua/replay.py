"""Replay capture — whole-map entity snapshots and in-game event buffering.

One Lua round-trip per turn dumps every unit, city, trade route, war and
changed tile for *all* players (omniscient, like the diary). Change detection
runs in Lua against the previous call's state, so a normal turn only sends
what changed; the first call after a game load (Lua globals wiped) or with
``reset=True`` sends everything and is marked as a keyframe.

Wire format, one tagged line per chunk of up to 40 entries::

    META|turn|gridW|gridH|localPlayer|isKey
    DEF|<table>|idx=TYPE;idx=TYPE;...        keyframe only: index -> type name
    ST|y|terrain,flags,river,continent;...   keyframe only: one line per row
    <TAG>|key=f1,f2,...;key=f1,f2,...        entities added or changed
    <TAG>-|key;key;...                       entities removed
    DONE                                     last line; absent = truncated

Entity tags: P players, T tiles, U units, C cities, R trade routes, W wars.
Field order per kind is ``civ_mcp.replay.FIELDS`` — keep the two in step.

The event half registers handlers on the game's ``Events`` table that append
to a Lua-side buffer, drained once per turn. It records raw handler
arguments, so it does not depend on any event's exact signature.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from civ_mcp.lua._helpers import SENTINEL

# Tag -> record section. Order is the order sections appear in a record.
KIND_TAGS: dict[str, str] = {
    "P": "players",
    "T": "tiles",
    "U": "units",
    "C": "cities",
    "R": "routes",
    "W": "wars",
}

# Fields that are text; everything else parses as a number.
_TEXT_FIELDS: dict[str, frozenset[int]] = {
    "players": frozenset({0, 1, 5}),  # civ, leader, cs_type
    "cities": frozenset({3}),  # name
}

_SNAPSHOT_LUA = """
local RESET = {RESET}
if RESET or not __civmcp_rp then __civmcp_rp = {} end
local S = __civmcp_rp
local isKey = (S.init ~= true)
S.init = true
local w, h = Map.GetGridSize()
local me = Game.GetLocalPlayer()
print("META|" .. Game.GetCurrentGameTurn() .. "|" .. w .. "|" .. h .. "|" .. me .. "|" .. (isKey and 1 or 0))

local function try(f, d)
    local ok, v = pcall(f)
    if ok and v ~= nil then return v end
    return d
end
local function tryn(f, d)
    local v = try(f, d)
    if type(v) ~= "number" then return d end
    return v
end
local function b(v) return v and 1 or 0 end
local function clean(s) return (tostring(s or ""):gsub("[|;,=%c]", "_")) end
-- The game cuts a printed line at about 2,000 characters, so lines are
-- packed by length, not by item count.
local LINE_MAX = 1200
local function emit(tag, items)
    local n = #items
    local i = 1
    while i <= n do
        local j, len = i, #items[i]
        while j < n and len + 1 + #items[j + 1] <= LINE_MAX do
            j = j + 1
            len = len + 1 + #items[j]
        end
        print(tag .. "|" .. table.concat(items, ";", i, j))
        i = j + 1
    end
end
local function diff(kind, tag, cur)
    local prev = S[kind] or {}
    local set, del = {}, {}
    for k, s in pairs(cur) do
        if prev[k] ~= s then set[#set + 1] = k .. "=" .. s end
    end
    for k in pairs(prev) do
        if cur[k] == nil then del[#del + 1] = tostring(k) end
    end
    emit(tag, set)
    emit(tag .. "-", del)
    S[kind] = cur
end

if isKey then
    local function defs(name, tbl, col, filter)
        local parts = {}
        pcall(function()
            for row in tbl() do
                if not filter or row[filter] then
                    parts[#parts + 1] = row.Index .. "=" .. row[col]
                end
            end
        end)
        emit("DEF|" .. name, parts)
    end
    defs("terrains", GameInfo.Terrains, "TerrainType")
    defs("features", GameInfo.Features, "FeatureType")
    defs("resources", GameInfo.Resources, "ResourceType")
    defs("improvements", GameInfo.Improvements, "ImprovementType")
    defs("districts", GameInfo.Districts, "DistrictType")
    defs("wonders", GameInfo.Buildings, "BuildingType", "IsWonder")
    defs("routes", GameInfo.Routes, "RouteType")
    defs("units", GameInfo.Units, "UnitType")
    defs("religions", GameInfo.Religions, "ReligionType")
    defs("great_people", GameInfo.GreatPersonIndividuals, "GreatPersonIndividualType")
    defs("continents", GameInfo.Continents, "ContinentType")
    for y = 0, h - 1 do
        local parts = {}
        for x = 0, w - 1 do
            local plot = Map.GetPlot(x, y)
            local flags = b(plot:IsHills()) + 2 * b(plot:IsMountain()) + 4 * b(plot:IsWater())
                + 8 * b(try(function() return plot:IsLake() end, false))
                + 16 * b(plot:IsCoastalLand())
            local river = b(try(function() return plot:IsWOfRiver() end, false))
                + 2 * b(try(function() return plot:IsNWOfRiver() end, false))
                + 4 * b(try(function() return plot:IsNEOfRiver() end, false))
                + 8 * b(plot:IsRiver())
            local cont = tryn(function() return plot:GetContinentType() end, -1)
            parts[#parts + 1] = plot:GetTerrainType() .. "," .. flags .. "," .. river .. "," .. cont
        end
        emit("ST|" .. y, parts)
    end
end

-- Players (every slot that has ever been alive, so eliminations show as alive=0)
local csTypeMap = {
    LEADER_MINOR_CIV_SCIENTIFIC = "Scientific", LEADER_MINOR_CIV_CULTURAL = "Cultural",
    LEADER_MINOR_CIV_MILITARISTIC = "Militaristic", LEADER_MINOR_CIV_RELIGIOUS = "Religious",
    LEADER_MINOR_CIV_TRADE = "Trade", LEADER_MINOR_CIV_INDUSTRIAL = "Industrial",
}
local players, alive = {}, {}
for i = 0, 63 do
    local p = Players[i]
    local cfg = PlayerConfigurations[i]
    if p and cfg then
        local isAlive = p:IsAlive()
        if isAlive then alive[#alive + 1] = i end
        if isAlive or try(function() return p:WasEverAlive() end, false) then
            local leader = cfg:GetLeaderTypeName() or ""
            local cs = ""
            if not p:IsMajor() then
                cs = try(function() return csTypeMap[GameInfo.Leaders[leader].InheritFrom] end, "")
            end
            local c1, c2 = -1, -1
            pcall(function()
                local a, bb = UI.GetPlayerColors(i)
                if type(a) == "number" then c1 = a end
                if type(bb) == "number" then c2 = bb end
            end)
            players[i] = table.concat({
                clean(cfg:GetCivilizationTypeName()), clean(leader), b(p:IsMajor()),
                b(try(function() return p:IsBarbarian() end, false)), b(isAlive), cs, c1, c2,
            }, ",")
        end
    end
end
diff("players", "P", players)

-- Districts by tile (completion / pillage state lives on the district object)
local distFlags = {}
local cities = {}
local routes = {}
local ccIdx = try(function() return GameInfo.Districts["DISTRICT_CITY_CENTER"].Index end, -1)
for _, i in ipairs(alive) do
    for _, c in Players[i]:GetCities():Members() do
        local garHP, garMax, wallHP, wallMax = 0, 0, 0, 0
        pcall(function()
            for _, d in c:GetDistricts():Members() do
                local dx, dy = d:GetX(), d:GetY()
                distFlags[dy * w + dx] = b(try(function() return d:IsComplete() end, true))
                    + 2 * b(try(function() return d:IsPillaged() end, false))
                if d:GetType() == ccIdx then
                    pcall(function()
                        garMax = d:GetMaxDamage(DefenseTypes.DISTRICT_GARRISON) or 0
                        garHP = garMax - (d:GetDamage(DefenseTypes.DISTRICT_GARRISON) or 0)
                        wallMax = d:GetMaxDamage(DefenseTypes.DISTRICT_OUTER) or 0
                        wallHP = wallMax - (d:GetDamage(DefenseTypes.DISTRICT_OUTER) or 0)
                    end)
                end
            end
        end)
        local loyalty = tryn(function() return math.floor(c:GetCulturalIdentity():GetLoyalty() + 0.5) end, -1)
        cities[i .. ":" .. c:GetID()] = table.concat({
            c:GetX(), c:GetY(), c:GetPopulation(), clean(try(function() return Locale.Lookup(c:GetName()) end, c:GetName())),
            b(try(function() return c:IsCapital() end, false)),
            tryn(function() return c:GetOriginalOwner() end, -1),
            tryn(function() return c:GetReligion():GetMajorityReligion() end, -1),
            loyalty, garHP, garMax, wallHP, wallMax,
            b(try(function() return c:IsOccupied() end, false)),
        }, ",")
        pcall(function()
            local out = c:GetTrade():GetOutgoingRoutes()
            if not out then return end
            for _, r in ipairs(out) do
                routes[i .. ":" .. r.TraderUnitID] = table.concat({
                    c:GetID(), r.DestinationCityPlayer, r.DestinationCityID,
                }, ",")
            end
        end)
    end
end
diff("cities", "C", cities)
diff("routes", "R", routes)

-- Units
local units = {}
for _, i in ipairs(alive) do
    for _, u in Players[i]:GetUnits():Members() do
        local x, y = u:GetX(), u:GetY()
        if x and y and x >= 0 and y >= 0 then
            local maxHP = tryn(function() return u:GetMaxDamage() end, 100)
            units[i .. ":" .. u:GetID()] = table.concat({
                u:GetType(), x, y, maxHP - tryn(function() return u:GetDamage() end, 0), maxHP,
                tryn(function() return u:GetMilitaryFormation() end, 0),
                tryn(function() return u:GetExperience():GetLevel() end, 0),
                tryn(function() return u:GetReligionType() end, -1),
                tryn(function() return u:GetGreatPerson():GetIndividual() end, -1),
            }, ",")
        end
    end
end
diff("units", "U", units)

-- Wars (unordered pairs, barbarians and free cities excluded)
local wars = {}
for ai = 1, #alive do
    local a = alive[ai]
    if a < 62 then
        local dip = try(function() return Players[a]:GetDiplomacy() end, nil)
        if dip then
            for bi = ai + 1, #alive do
                local bb = alive[bi]
                if bb < 62 and try(function() return dip:IsAtWarWith(bb) end, false) then
                    wars[a .. ":" .. bb] = "1"
                end
            end
        end
    end
end
diff("wars", "W", wars)

-- Tiles: only tiles that differ from the empty default are held at all
local vis = PlayersVisibility[me]
local EMPTY = "-1,-1,-1,0,-1,0,-1,-1,-1,0"
local tiles = {}
for y = 0, h - 1 do
    for x = 0, w - 1 do
        local idx = y * w + x
        local plot = Map.GetPlot(x, y)
        local imp = plot:GetImprovementType()
        local impPil = 0
        if imp >= 0 then impPil = b(try(function() return plot:IsImprovementPillaged() end, false)) end
        local dist = plot:GetDistrictType()
        local v = 0
        if vis then
            if try(function() return vis:IsVisible(idx) end, false) then v = 2
            elseif try(function() return vis:IsRevealed(idx) end, false) then v = 1 end
        end
        local sig = plot:GetFeatureType() .. "," .. plot:GetResourceType() .. "," .. imp .. "," .. impPil
            .. "," .. dist .. "," .. (dist >= 0 and (distFlags[idx] or 1) or 0)
            .. "," .. tryn(function() return plot:GetWonderType() end, -1)
            .. "," .. plot:GetOwner() .. "," .. tryn(function() return plot:GetRouteType() end, -1)
            .. "," .. v
        if sig ~= EMPTY then tiles[idx] = sig end
    end
end
diff("tiles", "T", tiles)
print("DONE")
print("{SENTINEL}")
"""


def build_replay_snapshot(reset: bool = False) -> str:
    """Whole-map entity snapshot as a delta against the previous call.

    ``reset=True`` discards the Lua-side previous state so the result is a
    full keyframe. Must run in the InGame context (trade routes, district
    objects and player colours are not available in GameCore).
    """
    return _SNAPSHOT_LUA.replace("{RESET}", "true" if reset else "false").replace(
        "{SENTINEL}", SENTINEL
    )


@dataclass
class ReplaySnapshot:
    """One parsed replay snapshot: a keyframe or a delta."""

    turn: int
    grid_w: int
    grid_h: int
    local_player: int
    is_key: bool
    # kind -> {key: [fields]} for added/changed entities
    set: dict[str, dict[str, list]] = field(default_factory=dict)
    # kind -> [keys] for removed entities
    delete: dict[str, list[str]] = field(default_factory=dict)
    # Keyframe only: table name -> {index: type name}
    defs: dict[str, dict[str, str]] = field(default_factory=dict)
    # Keyframe only: flat row-major [terrain, flags, river, continent] per tile
    static: list[int] = field(default_factory=list)


def _num(text: str) -> int | float | None:
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return None  # a damaged field must not lose the whole capture


def _parse_fields(kind: str, raw: str) -> list:
    text_at = _TEXT_FIELDS.get(kind, frozenset())
    return [v if i in text_at else _num(v) for i, v in enumerate(raw.split(","))]


def parse_replay_snapshot(lines: list[str]) -> ReplaySnapshot | None:
    """Parse the output of ``build_replay_snapshot``.

    Returns None when the output is unusable — no META line, or no DONE line
    (the call timed out part-way). The Lua side has already advanced its
    previous-state tables by then, so the caller must request a keyframe.
    """
    snap: ReplaySnapshot | None = None
    done = False
    static_rows: dict[int, list[int]] = {}

    for line in lines:
        tag, _, rest = line.partition("|")
        if tag == "META":
            p = rest.split("|")
            if len(p) < 5:
                return None
            snap = ReplaySnapshot(
                turn=int(p[0]),
                grid_w=int(p[1]),
                grid_h=int(p[2]),
                local_player=int(p[3]),
                is_key=p[4] == "1",
            )
        elif tag == "DONE":
            done = True
        elif snap is None or not rest:
            continue
        elif tag == "DEF":
            name, _, body = rest.partition("|")
            table = snap.defs.setdefault(name, {})
            for entry in body.split(";"):
                idx, sep, type_name = entry.partition("=")
                if sep:
                    table[idx] = type_name
        elif tag == "ST":
            y, _, body = rest.partition("|")
            row: list[int] = []
            for cell in body.split(";"):
                row.extend(int(v) for v in cell.split(","))
            # A wide row arrives as several lines, in order.
            static_rows.setdefault(int(y), []).extend(row)
        elif tag in KIND_TAGS:
            kind = KIND_TAGS[tag]
            bucket = snap.set.setdefault(kind, {})
            for entry in rest.split(";"):
                key, sep, raw = entry.partition("=")
                if sep:
                    bucket[key] = _parse_fields(kind, raw)
        elif tag.endswith("-") and tag[:-1] in KIND_TAGS:
            snap.delete.setdefault(KIND_TAGS[tag[:-1]], []).extend(
                k for k in rest.split(";") if k
            )

    if snap is None or not done:
        return None
    for y in sorted(static_rows):
        snap.static.extend(static_rows[y])
    return snap


# ---------------------------------------------------------------------------
# Event buffering
# ---------------------------------------------------------------------------

# Bump when the handler set or buffer layout changes: a running game that
# holds an older install is re-hooked on the next drain.
EVENT_HOOK_VERSION = 1
EVENT_BUFFER_CAP = 10000

# Events recorded with their raw handler arguments. Names the running game
# does not have are skipped; the install result lists what actually hooked.
EVENT_NAMES: tuple[str, ...] = (
    "UnitAddedToMap",
    "UnitRemovedFromMap",
    "UnitMoved",
    "UnitTeleported",
    "UnitKilledInCombat",
    "UnitCaptured",
    "UnitUpgraded",
    "UnitFormCorps",
    "UnitFormArmy",
    "UnitGreatPersonCreated",
    "UnitGreatPersonActivated",
    "CityAddedToMap",
    "CityRemovedFromMap",
    "CityTransfered",
    "CityLiberated",
    "CityOccupationChanged",
    "CitySiegeStatusChanged",
    "CityReligionChanged",
    "DistrictAddedToMap",
    "DistrictRemovedFromMap",
    "DistrictPillaged",
    "BuildingAddedToMap",
    "WonderCompleted",
    "ImprovementAddedToMap",
    "ImprovementRemovedFromMap",
    "FeatureAddedToMap",
    "FeatureRemovedFromMap",
    "ResourceRemovedFromMap",
    "RouteAddedToMap",
    "NaturalWonderRevealed",
    "DiplomacyDeclareWar",
    "DiplomacyMakePeace",
    "DiplomacyMeet",
    "ResearchCompleted",
    "CivicCompleted",
    "GovernmentChanged",
    "PantheonFounded",
    "ReligionFounded",
    "GreatWorkCreated",
    "TradeRouteActivityChanged",
    "PlayerEraChanged",
    "GameEraChanged",
    "RandomEventOccurred",
    "NuclearWeaponDetonated",
    "PlayerDefeat",
    "TeamVictory",
)

_EVENTS_INSTALL_LUA = """
local VER = {VER}
local CAP = {CAP}
local old = __civmcp_ev
if old and old.ver == VER then
    print("EVHOOK|" .. table.concat(old.hooked, ","))
    print("{SENTINEL}")
    return
end
if old and old.handlers then
    for name, fn in pairs(old.handlers) do
        pcall(function() Events[name].Remove(fn) end)
    end
end
__civmcp_ev = { ver = VER, cap = CAP, buf = {}, n = 0, dropped = 0, seq = 0, hooked = {}, handlers = {} }

local function ser(v)
    local t = type(v)
    if t == "number" then
        if v == math.floor(v) then return string.format("%d", v) end
        return string.format("%.2f", v)
    elseif t == "boolean" then return v and "T" or "F"
    elseif t == "string" then return (v:gsub("[|;,%c]", "_"))
    elseif t == "nil" then return ""
    end
    return "?"
end
local function push(name, ...)
    local args = { ... }
    local nargs = select("#", ...)
    pcall(function()
        local E = __civmcp_ev
        if not E then return end
        E.seq = E.seq + 1
        if E.n >= E.cap then E.dropped = E.dropped + 1; return end
        local parts = { E.seq, Game.GetCurrentGameTurn(), name }
        for i = 1, nargs do parts[#parts + 1] = ser(args[i]) end
        E.n = E.n + 1
        E.buf[E.n] = table.concat(parts, ",")
    end)
end
local function hook(name, fn)
    local ok = pcall(function() Events[name].Add(fn) end)
    if ok then
        local E = __civmcp_ev
        E.hooked[#E.hooked + 1] = name
        E.handlers[name] = fn
    end
end

for _, name in ipairs({ {NAMES} }) do
    hook(name, function(...) push(name, ...) end)
end

-- Combat carries a nested result table; flatten the parts worth keeping.
hook("Combat", function(result)
    local row = {}
    pcall(function()
        local P = CombatResultParameters
        local function side(t)
            local id = t[P.ID] or {}
            return id.player, id.id, id.type, t[P.DAMAGE_TO], t[P.FINAL_DAMAGE_TO], t[P.MAX_HIT_POINTS]
        end
        local loc = result[P.LOCATION] or {}
        local a1, a2, a3, a4, a5, a6 = side(result[P.ATTACKER])
        local d1, d2, d3, d4, d5, d6 = side(result[P.DEFENDER])
        row = { result[P.COMBAT_TYPE], loc.x, loc.y, a1, a2, a3, a4, a5, a6, d1, d2, d3, d4, d5, d6 }
    end)
    push("Combat", row[1], row[2], row[3], row[4], row[5], row[6], row[7], row[8], row[9],
        row[10], row[11], row[12], row[13], row[14], row[15])
end)

print("EVHOOK|" .. table.concat(__civmcp_ev.hooked, ","))
print("{SENTINEL}")
"""

_EVENTS_DRAIN_LUA = """
local E = __civmcp_ev
if not E or E.ver ~= {VER} then
    print("EVSTATE|0")
else
    print("EVSTATE|1|" .. E.n .. "|" .. E.dropped .. "|" .. E.seq)
    local i = 1
    while i <= E.n do
        local j, len = i, #E.buf[i]
        while j < E.n and len + 1 + #E.buf[j + 1] <= 1200 do
            j = j + 1
            len = len + 1 + #E.buf[j]
        end
        print("EV|" .. table.concat(E.buf, ";", i, j))
        i = j + 1
    end
    E.buf = {}
    E.n = 0
    E.dropped = 0
end
print("DONE")
print("{SENTINEL}")
"""


def build_replay_events_install() -> str:
    """Register the event handlers (idempotent). InGame context.

    Handlers live in the InGame Lua state, so a game load discards them;
    ``build_replay_events_drain`` reports that and the caller installs again.
    """
    names = ", ".join(f'"{n}"' for n in EVENT_NAMES)
    return (
        _EVENTS_INSTALL_LUA.replace("{VER}", str(EVENT_HOOK_VERSION))
        .replace("{CAP}", str(EVENT_BUFFER_CAP))
        .replace("{NAMES}", names)
        .replace("{SENTINEL}", SENTINEL)
    )


def build_replay_events_drain() -> str:
    """Print and clear the buffered events. InGame context."""
    return _EVENTS_DRAIN_LUA.replace("{VER}", str(EVENT_HOOK_VERSION)).replace(
        "{SENTINEL}", SENTINEL
    )


def parse_replay_events_install(lines: list[str]) -> list[str]:
    """Names of the events that hooked successfully."""
    for line in lines:
        if line.startswith("EVHOOK|"):
            return [n for n in line[len("EVHOOK|") :].split(",") if n]
    return []


@dataclass
class ReplayEvents:
    """Drained event buffer."""

    installed: bool
    # Each event: [seq, turn, name, *raw handler args]
    events: list[list] = field(default_factory=list)
    dropped: int = 0
    complete: bool = True


def _event_value(text: str) -> int | float | bool | str | None:
    if text == "":
        return None
    if text == "T":
        return True
    if text == "F":
        return False
    value = _num(text)
    return text if value is None else value


def parse_replay_events_drain(lines: list[str]) -> ReplayEvents:
    """Parse the output of ``build_replay_events_drain``."""
    out = ReplayEvents(installed=False, complete=False)
    for line in lines:
        tag, _, rest = line.partition("|")
        if tag == "EVSTATE":
            p = rest.split("|")
            out.installed = p[0] == "1"
            if out.installed and len(p) >= 3:
                out.dropped = int(p[2])
        elif tag == "EV" and rest:
            for entry in rest.split(";"):
                p = entry.split(",")
                if len(p) >= 3:
                    out.events.append(
                        [int(p[0]), int(p[1]), p[2], *map(_event_value, p[3:])]
                    )
        elif tag == "DONE":
            out.complete = True
    return out
