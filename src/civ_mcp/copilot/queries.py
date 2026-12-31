"""Lua the co-pilot daemon sends, and the parsers for what comes back.

Every query here only reads. None issues a command, moves the camera,
changes selection or touches a UI control. The one that is not a pure read
is ``build_install_hooks``: it registers event handlers that count game
events in a table on ``ExposedMembers``, so the daemon can tell cheaply that
something changed. The handlers only add one to a number.

Output is pipe-delimited, one record per line, ending with the sentinel.
The game cuts a printed line at about 2,000 characters, so the map rows are
packed into lines of at most ``MAX_LINE`` characters.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from civ_mcp.lua._helpers import _LUA_COMPAT, SENTINEL

MAX_LINE = 1200

# Bump when the handler set changes, so a newer daemon replaces older hooks.
HOOKS_VERSION = 1
HOOK_EVENTS = (
    "LocalPlayerTurnBegin",
    "LocalPlayerTurnEnd",
    "EndTurnBlockingChanged",
    "NotificationAdded",
    "NotificationDismissed",
    "CityProductionChanged",
    "ResearchChanged",
    "CivicChanged",
)

# One character per owner on the map. "." is unowned and "*" is an owner the
# player has not met; everything else indexes MapData.players.
OWNER_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
NO_OWNER = "."
UNKNOWN_OWNER = "*"
UNREVEALED = "?"

_CLEAN = 'local function clean(s) return (tostring(s):gsub("[|;\\r\\n]", "/")) end '


# ---------------------------------------------------------------------------
# Tick: has anything changed?
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Tick:
    turn: int
    player_id: int
    seed: str
    turn_active: bool
    hooks_version: int  # -1 when the hooks are not installed
    events: int  # how many hooked game events have fired; -1 without hooks


def build_tick_query() -> str:
    """GameCore: turn number, whose turn it is, and the hook counter."""
    return (
        "local me = Game.GetLocalPlayer() "
        "local h = ExposedMembers and ExposedMembers.CivMcpCopilot "
        "local seed = '' "
        "pcall(function() seed = tostring("
        'GameConfiguration.GetValue("GAME_SYNC_RANDOM_SEED")) end) '
        "local active = 1 "
        "pcall(function() active = Players[me]:IsTurnActive() and 1 or 0 end) "
        'print("TICK|" .. Game.GetCurrentGameTurn() .. "|" .. me .. "|" .. seed '
        '.. "|" .. active .. "|" .. (h and h.v or -1) .. "|" .. (h and h.n or -1)) '
        f'print("{SENTINEL}")'
    )


def parse_tick(lines: list[str]) -> Tick | None:
    for line in lines:
        if line.startswith("TICK|"):
            p = line.split("|")
            if len(p) < 7:
                return None
            try:
                return Tick(
                    turn=int(p[1]),
                    player_id=int(p[2]),
                    seed=p[3],
                    turn_active=p[4] == "1",
                    hooks_version=int(float(p[5])),
                    events=int(float(p[6])),
                )
            except ValueError:
                return None
    return None


def build_install_hooks() -> str:
    """InGame: count game events in ExposedMembers.CivMcpCopilot.

    Safe to send again and again: it does nothing when hooks of this version
    are already there. The table and the handlers go when the game restarts
    or loads a save; the tick then reports no hooks and the daemon sends
    this again.
    """
    events = ", ".join(f'"{e}"' for e in HOOK_EVENTS)
    return f"""
local cur = ExposedMembers.CivMcpCopilot
if cur and cur.v == {HOOKS_VERSION} then
    print("HOOKS|present|0")
else
    local M = {{ v = {HOOKS_VERSION}, n = 0 }}
    local function bump() M.n = M.n + 1 end
    local added = 0
    for _, name in ipairs({{ {events} }}) do
        if pcall(function() Events[name].Add(bump) end) then added = added + 1 end
    end
    ExposedMembers.CivMcpCopilot = M
    print("HOOKS|installed|" .. added)
end
print("{SENTINEL}")
"""


def parse_install_hooks(lines: list[str]) -> tuple[str, int] | None:
    """("present" | "installed", handlers added), or None if it did not run."""
    for line in lines:
        if line.startswith("HOOKS|"):
            p = line.split("|")
            try:
                return p[1], int(p[2])
            except (IndexError, ValueError):
                return None
    return None


# ---------------------------------------------------------------------------
# Empire: who you are, research, and what each city is building
# ---------------------------------------------------------------------------


@dataclass
class CityBrief:
    city_id: int
    name: str
    x: int
    y: int
    population: int
    producing: str  # display name; "" when the city has nothing to build
    turns_left: int  # -1 when nothing is being built
    loyalty: float = 100.0
    loyalty_per_turn: float = 0.0
    capital: bool = False


@dataclass
class EmpireBrief:
    player_id: int = 0
    seed: str = ""
    width: int = 0
    civ: str = ""
    leader: str = ""
    civ_type: str = ""  # CIVILIZATION_NETHERLANDS
    turn: int = 0
    era: str = ""
    turn_active: bool = True
    research: str = ""  # "" when no technology is chosen
    research_turns: int = -1
    civic: str = ""
    civic_turns: int = -1
    cities: list[CityBrief] = field(default_factory=list)
    at_war_with: list[int] = field(default_factory=list)  # player ids


def build_empire_query() -> str:
    """InGame: the local player's own empire. Reads only.

    InGame because a city's turns-to-complete and loyalty are not available
    in GameCore. Unlike ``build_cities_query`` this never edits a build
    queue.
    """
    return (
        _LUA_COMPAT
        + " "
        + _CLEAN
        + """
local me = Game.GetLocalPlayer()
local p = Players[me]
local cfg = PlayerConfigurations[me]
print("ME|" .. me .. "|" .. clean(Locale.Lookup(cfg:GetCivilizationShortDescription()))
    .. "|" .. clean(Locale.Lookup(cfg:GetLeaderName())) .. "|" .. clean(cfg:GetCivilizationTypeName()))
local eraIdx = 0
if civmcpHas(Game, "GetEras") then
    eraIdx = Game.GetEras():GetCurrentEra()
else
    eraIdx = civmcpCall(0, p, "GetEra")
end
local eraRow = GameInfo.Eras[eraIdx]
local active = 1
pcall(function() active = p:IsTurnActive() and 1 or 0 end)
print("TURN|" .. Game.GetCurrentGameTurn() .. "|" .. clean(eraRow and Locale.Lookup(eraRow.Name) or "")
    .. "|" .. active)
local te = p:GetTechs()
local cu = p:GetCulture()
local techName, techTurns, civicName, civicTurns = "", -1, "", -1
local techIdx = te:GetResearchingTech()
if techIdx >= 0 then
    techName = Locale.Lookup(GameInfo.Technologies[techIdx].Name)
    techTurns = te:GetTurnsToResearch(techIdx)
end
local civicIdx = cu:GetProgressingCivic()
if civicIdx >= 0 then
    civicName = Locale.Lookup(GameInfo.Civics[civicIdx].Name)
    civicTurns = cu:GetTurnsLeftOnCurrentCivic()
end
print("RES|" .. clean(techName) .. "|" .. techTurns .. "|" .. clean(civicName) .. "|" .. civicTurns)
local itemName = {}
for row in GameInfo.Units() do itemName[row.Hash] = row.Name end
for row in GameInfo.Buildings() do itemName[row.Hash] = row.Name end
for row in GameInfo.Districts() do itemName[row.Hash] = row.Name end
for row in GameInfo.Projects() do itemName[row.Hash] = row.Name end
local capID = -1
pcall(function() capID = p:GetCities():GetCapitalCity():GetID() end)
for _, c in p:GetCities():Members() do
    local bq = c:GetBuildQueue()
    local item, turns = "", -1
    pcall(function()
        if bq:GetSize() > 0 then
            local h = bq:GetCurrentProductionTypeHash()
            if h and h ~= 0 then
                item = itemName[h] and Locale.Lookup(itemName[h]) or "Unknown item"
                turns = bq:GetTurnsLeft()
            end
        end
    end)
    local loy, loyPT = 100, 0
    local cult = civmcpCall(nil, c, "GetCulturalIdentity")
    if cult then
        pcall(function() loy = cult:GetLoyalty(); loyPT = cult:GetLoyaltyPerTurn() end)
    end
    print("CITY|" .. c:GetID() .. "|" .. clean(Locale.Lookup(c:GetName())) .. "|" .. c:GetX() .. "|" .. c:GetY()
        .. "|" .. c:GetPopulation() .. "|" .. clean(item) .. "|" .. turns
        .. "|" .. string.format("%.1f", loy) .. "|" .. string.format("%.1f", loyPT)
        .. "|" .. (c:GetID() == capID and 1 or 0))
end
local pDiplo = p:GetDiplomacy()
local wars = {}
for i = 0, 63 do
    if i ~= me and Players[i] and Players[i]:IsAlive() and pDiplo:IsAtWarWith(i) then
        table.insert(wars, i)
    end
end
print("WAR|" .. table.concat(wars, ","))
local width = Map.GetGridSize()
print("EMPIRE_END|" .. GameConfiguration.GetValue("GAME_SYNC_RANDOM_SEED") .. "|" .. width)
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)
    )


def parse_empire(lines: list[str]) -> EmpireBrief:
    e = EmpireBrief()
    for line in lines:
        p = line.split("|")
        try:
            if p[0] == "ME" and len(p) >= 5:
                e.player_id, e.civ, e.leader, e.civ_type = int(p[1]), p[2], p[3], p[4]
            elif p[0] == "TURN" and len(p) >= 4:
                e.turn, e.era, e.turn_active = int(p[1]), p[2], p[3] == "1"
            elif p[0] == "RES" and len(p) >= 5:
                e.research, e.research_turns = p[1], int(float(p[2]))
                e.civic, e.civic_turns = p[3], int(float(p[4]))
            elif p[0] == "CITY" and len(p) >= 10:
                e.cities.append(
                    CityBrief(
                        city_id=int(p[1]),
                        name=p[2],
                        x=int(p[3]),
                        y=int(p[4]),
                        population=int(p[5]),
                        producing=p[6],
                        turns_left=int(float(p[7])),
                        loyalty=float(p[8]),
                        loyalty_per_turn=float(p[9]),
                        capital=len(p) > 10 and p[10] == "1",
                    )
                )
            elif p[0] == "WAR" and len(p) >= 2:
                e.at_war_with = [int(v) for v in p[1].split(",") if v]
            elif p[0] == "EMPIRE_END":
                e.seed, e.width = p[1], int(p[2])
        except (ValueError, IndexError) as exc:
            raise ValueError("Malformed empire reply") from exc
    if (
        not e.civ_type
        or not e.seed
        or e.width <= 0
        or not all(
            any(line.startswith(prefix) for line in lines)
            for prefix in ("TURN|", "RES|", "WAR|")
        )
    ):
        raise ValueError("Incomplete empire reply")
    return e


# ---------------------------------------------------------------------------
# Mini-map: the revealed part of the world
# ---------------------------------------------------------------------------


@dataclass
class MapPlayer:
    slot: str  # the character used in MapData.owners
    player_id: int
    name: str
    kind: str  # "me" | "major" | "minor"


@dataclass
class MapCity:
    x: int
    y: int
    slot: str
    name: str
    population: int


@dataclass
class MapData:
    """Terrain and borders of what the player has revealed.

    ``terrain`` and ``owners`` hold one string per map row, row 0 first (the
    game's y = 0, drawn at the top of the screen). A terrain character is
    "?" for a tile never revealed; otherwise a letter, "a" + the terrain's
    GameInfo index, in upper case when the tile is in view right now.
    """

    width: int = 0
    height: int = 0
    terrain: list[str] = field(default_factory=list)
    owners: list[str] = field(default_factory=list)
    players: list[MapPlayer] = field(default_factory=list)
    cities: list[MapCity] = field(default_factory=list)
    revealed: int = 0  # tiles revealed, for the page's caption


def build_map_query(full_knowledge: bool = False) -> str:
    """GameCore: terrain, borders and cities of the revealed map, in one call.

    Fog rule: a tile the player has not revealed is "?" and carries no owner.
    A revealed tile shows its terrain and current owner; an owner the player
    has not met is "*". Foreign cities are listed only on revealed tiles and
    only for players that have been met.

    That is the game's own rule, not an approximation of it. Its city banner
    manager shows a banner for every city on a plot the local player has
    revealed, and re-applies that at the start of each of the player's turns
    (CityBannerManager.lua, OnRefreshBannerPositions, called from
    OnPlayerTurnActivated), so a city founded in the fog on explored land
    has its banner by the player's next turn. Its mini-map and plot tooltips
    read the current owner of any revealed plot (MinimapPanel.lua,
    ShowMinimapTooltips; PlotToolTip.lua). The visibility API offers only
    IsVisible, IsRevealed and GetState per plot: there is no "last seen
    owner" to read. Requiring the owner to be met is stricter than the game.
    ``full_knowledge`` lifts all of that and is off (see ``copilot.fog``).
    """
    return (
        _CLEAN
        + f"""
local FULL = {"true" if full_knowledge else "false"}
local ALPHA = "{OWNER_ALPHABET}"
local me = Game.GetLocalPlayer()
local vis = PlayersVisibility[me]
local pDiplo = Players[me]:GetDiplomacy()
local w, h = Map.GetGridSize()
local slots, nSlots = {{}}, 0
local function slotFor(pid)
    if slots[pid] ~= nil then return slots[pid] end
    local s = "{UNKNOWN_OWNER}"
    if (pid == me or FULL or pDiplo:HasMet(pid)) and nSlots < #ALPHA then
        nSlots = nSlots + 1
        s = ALPHA:sub(nSlots, nSlots)
        local name = "Player " .. pid
        pcall(function()
            name = Locale.Lookup(PlayerConfigurations[pid]:GetCivilizationShortDescription())
        end)
        local kind = "minor"
        if pid == me then kind = "me" elseif Players[pid]:IsMajor() then kind = "major" end
        print("MAPP|" .. s .. "|" .. pid .. "|" .. clean(name) .. "|" .. kind)
    end
    slots[pid] = s
    return s
end
slotFor(me)
print("MAPDIM|" .. w .. "|" .. h)
local perLine = math.max(1, math.floor({MAX_LINE} / w))
local tRows, oRows, y0, revealed = {{}}, {{}}, 0, 0
for y = 0, h - 1 do
    local t, o = {{}}, {{}}
    for x = 0, w - 1 do
        local plot = Map.GetPlot(x, y)
        if plot and (FULL or vis:IsRevealed(x, y)) then
            revealed = revealed + 1
            local ti = plot:GetTerrainType()
            local ch = (ti >= 0 and ti < 26) and string.char(97 + ti) or "z"
            if FULL or vis:IsVisible(x, y) then ch = ch:upper() end
            t[#t + 1] = ch
            local owner = plot:GetOwner()
            o[#o + 1] = (owner >= 0 and Players[owner]) and slotFor(owner) or "{NO_OWNER}"
        else
            t[#t + 1] = "{UNREVEALED}"
            o[#o + 1] = "{NO_OWNER}"
        end
    end
    tRows[#tRows + 1] = table.concat(t)
    oRows[#oRows + 1] = table.concat(o)
    if #tRows >= perLine or y == h - 1 then
        print("MAPT|" .. y0 .. "|" .. table.concat(tRows))
        print("MAPO|" .. y0 .. "|" .. table.concat(oRows))
        tRows, oRows, y0 = {{}}, {{}}, y + 1
    end
end
print("MAPREV|" .. revealed)
local buf, len = {{}}, 0
local function flush()
    if #buf > 0 then print("MAPC|" .. table.concat(buf, ";")) end
    buf, len = {{}}, 0
end
for pid = 0, 62 do
    local pl = Players[pid]
    if pl and pl:IsAlive() and (pid == me or FULL or pDiplo:HasMet(pid)) then
        local cities = pl:GetCities()
        if cities then
            for _, c in cities:Members() do
                local cx, cy = c:GetX(), c:GetY()
                if pid == me or FULL or vis:IsRevealed(cx, cy) then
                    local rec = cx .. "," .. cy .. "," .. slotFor(pid) .. "," .. c:GetPopulation()
                        .. "," .. (clean(Locale.Lookup(c:GetName())):gsub(",", " "))
                    if len + #rec > {MAX_LINE} - 40 then flush() end
                    buf[#buf + 1] = rec
                    len = len + #rec + 1
                end
            end
        end
    end
end
flush()
print("MAP_END")
print("{SENTINEL}")
"""
    )


def parse_map(lines: list[str]) -> MapData | None:
    """Parse the map query. None when the reply is missing or malformed."""
    m = MapData()
    terrain: dict[int, str] = {}
    owners: dict[int, str] = {}
    for line in lines:
        p = line.split("|")
        try:
            if p[0] == "MAPDIM":
                m.width, m.height = int(p[1]), int(p[2])
            elif p[0] == "MAPT":
                terrain[int(p[1])] = p[2]
            elif p[0] == "MAPO":
                owners[int(p[1])] = p[2]
            elif p[0] == "MAPP":
                m.players.append(MapPlayer(p[1], int(p[2]), p[3], p[4]))
            elif p[0] == "MAPREV":
                m.revealed = int(p[1])
            elif p[0] == "MAPC":
                for rec in p[1].split(";"):
                    f = rec.split(",", 4)
                    if len(f) == 5:
                        m.cities.append(
                            MapCity(int(f[0]), int(f[1]), f[2], f[4], int(f[3]))
                        )
        except (IndexError, ValueError):
            return None
    if "MAP_END" not in lines or m.width <= 0 or m.height <= 0:
        return None
    for packed, rows in ((terrain, m.terrain), (owners, m.owners)):
        joined = "".join(packed[k] for k in sorted(packed))
        if len(joined) != m.width * m.height:
            return None  # a line was cut short or lost
        rows.extend(joined[i : i + m.width] for i in range(0, len(joined), m.width))
    return m
