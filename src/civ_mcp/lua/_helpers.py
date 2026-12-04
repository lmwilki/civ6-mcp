"""Internal helpers — reduce boilerplate in Lua query/action builders."""

from __future__ import annotations

SENTINEL = "---END---"

# Item type → GameInfo table name (shared by produce + purchase builders)
_ITEM_TABLE_MAP: dict[str, str] = {
    "UNIT": "Units",
    "BUILDING": "Buildings",
    "DISTRICT": "Districts",
    "PROJECT": "Projects",
}

# Item type → CityOperationTypes param key (shared by produce + purchase builders)
_ITEM_PARAM_MAP: dict[str, str] = {
    "UNIT": "PARAM_UNIT_TYPE",
    "BUILDING": "PARAM_BUILDING_TYPE",
    "DISTRICT": "PARAM_DISTRICT_TYPE",
    "PROJECT": "PARAM_PROJECT_TYPE",
}


def _bail(msg: str) -> str:
    """Python-side helper that expands to the Lua bail pattern.

    Usage in f-strings: ``if cond then {_bail("ERR:REASON")} end``
    Generates: ``print("ERR:REASON"); print("---END---"); return``
    """
    return f'print("{msg}"); print("{SENTINEL}"); return'


def _bail_lua(lua_expr: str) -> str:
    """Like _bail but the argument is a raw Lua expression (for string concatenation).

    Usage in f-strings: ``if cond then {_bail_lua('"ERR:REASON|" .. luaVar')} end``
    Generates: ``print("ERR:REASON|" .. luaVar); print("---END---"); return``
    """
    return f'print({lua_expr}); print("{SENTINEL}"); return'


# ---------------------------------------------------------------------------
# Ruleset compatibility
#
# Rise and Fall and Gathering Storm each add Lua APIs, GameInfo tables and
# enum members that are simply nil under an earlier ruleset (base-game
# "Standard Rules", or Rise and Fall without Gathering Storm). Calling one
# raises "function expected instead of nil" and aborts the whole chunk, so
# builders must feature-detect instead of assuming Gathering Storm.
#
# The game's own UI uses the same idiom (Base/Assets/UI/PortraitSupport.lua:
# ``if Game.GetEras ~= nil then``).
# ---------------------------------------------------------------------------

# Lua prelude, safe to prepend to any chunk (single line, no comments).
#   civmcpHas(obj, name)                -> true when obj[name] is not nil
#   civmcpCall(default, obj, name, ...) -> obj:name(...), or default when the
#                                          method is missing or returns nil
# Errors raised by a method that does exist still propagate, as before.
_LUA_COMPAT = (
    "local function civmcpHas(obj, name) "
    "if obj == nil then return false end "
    "local ok, v = pcall(function() return obj[name] end) "
    "return ok and v ~= nil end "
    "local function civmcpCall(default, obj, name, ...) "
    "if not civmcpHas(obj, name) then return default end "
    "local v = obj[name](obj, ...) "
    "if v == nil then return default end "
    "return v end"
)

UNSUPPORTED_PREFIX = "ERR:UNSUPPORTED|"

# Whole systems that do not exist in every ruleset, keyed by short name:
# (Lua expression that is truthy when the system exists, message for the agent).
# Each probe tests the symbols the gated builders go on to use, in the InGame
# context those builders run in.
_RULESET_FEATURES: dict[str, tuple[str, str]] = {
    "governors": (
        'civmcpHas(Players[Game.GetLocalPlayer()], "GetGovernors") '
        'and civmcpHas(GameInfo, "Governors")',
        "Governors are not available in this ruleset "
        "(requires Rise and Fall or Gathering Storm)",
    ),
    "dedications": (
        'civmcpHas(Game, "GetEras") and civmcpHas(GameInfo, "CommemorationTypes")',
        "Era score, ages and dedications are not available in this ruleset "
        "(requires Rise and Fall or Gathering Storm)",
    ),
    "world_congress": (
        'civmcpHas(Game, "GetWorldCongress")',
        "The World Congress is not available in this ruleset "
        "(requires Gathering Storm)",
    ),
    "alliance_types": (
        'civmcpHas(GameInfo, "Alliances")',
        "Alliance types are not available in this ruleset "
        "(requires Rise and Fall or Gathering Storm)",
    ),
    "favor_trading": (
        'civmcpHas(DealItemTypes, "FAVOR")',
        "Diplomatic Favor is not available in this ruleset (requires Gathering Storm)",
    ),
}


def _require_feature(feature: str) -> str:
    """Lua guard: bail with ``ERR:UNSUPPORTED|<reason>`` when a system is absent.

    Put it first in a builder's Lua body, before anything that can fail or
    change game state. It includes ``_LUA_COMPAT``, so ``civmcpHas`` and
    ``civmcpCall`` are available to the rest of the chunk.
    """
    probe, reason = _RULESET_FEATURES[feature]
    return (
        f"{_LUA_COMPAT} if not ({probe}) then {_bail(UNSUPPORTED_PREFIX + reason)} end"
    )


def raise_if_unsupported(lines: list[str]) -> None:
    """Raise ValueError when a read query bailed via ``_require_feature``.

    Action results already surface the line through ``_action_result``; read
    parsers call this so the tool returns the reason instead of an empty
    status. Other ``ERR:`` lines are left for the parser to handle.
    """
    for line in lines:
        if line.startswith(UNSUPPORTED_PREFIX):
            raise ValueError(line[len(UNSUPPORTED_PREFIX) :])


def _lua_close_diplo_session() -> str:
    """Lua snippet: close any open diplomacy session with ``target``, restore UI.

    Expects ``me`` and ``target`` to be defined in scope.
    """
    return (
        "for r = 1, 5 do "
        "sid = DiplomacyManager.FindOpenSessionID(me, target) "
        "if not sid or sid < 0 then break end "
        'DiplomacyManager.AddResponse(sid, me, "NEGATIVE") '
        "sid = DiplomacyManager.FindOpenSessionID(me, target) "
        "if not sid or sid < 0 then break end "
        "DiplomacyManager.CloseSession(sid) "
        "end "
        "LuaEvents.DiplomacyActionView_ShowIngameUI() "
        "pcall(function() Events.HideLeaderScreen() end)"
    )


def _lua_get_unit(unit_index: int) -> str:
    """Lua snippet: look up a unit in InGame context or bail."""
    return (
        f"local me = Game.GetLocalPlayer() "
        f"local unit = UnitManager.GetUnit(me, {unit_index}) "
        f"if unit == nil then {_bail('ERR:UNIT_NOT_FOUND')} end"
    )


def _lua_get_unit_gamecore(unit_index: int) -> str:
    """Lua snippet: look up a unit in GameCore context or bail."""
    return (
        f"local me = Game.GetLocalPlayer() "
        f"local unit = Players[me]:GetUnits():FindID({unit_index}) "
        f"if unit == nil then {_bail('ERR:UNIT_NOT_FOUND')} end"
    )


def _lua_get_city(city_id: int) -> str:
    """Lua snippet: look up a city in InGame context or bail."""
    return (
        f"local me = Game.GetLocalPlayer() "
        f"local pCity = CityManager.GetCity(me, {city_id} % 65536) "
        f"if pCity == nil then {_bail('ERR:CITY_NOT_FOUND')} end"
    )


# ---------------------------------------------------------------------------
# Parser helpers — reduce noise in pipe-delimited response parsers
# ---------------------------------------------------------------------------


def _int(s: str) -> int:
    """Parse a string that may be a float representation to int.

    Lua prints integers as floats (e.g. ``3.0``).  This avoids the
    ``int(float(x))`` pattern repeated across every parser.
    """
    return int(float(s))


# ---------------------------------------------------------------------------
# Shared Lua snippet constants — compose into builders via string concat.
# These are plain strings (NOT f-strings), so Lua braces are unescaped.
# Interpolate into f-string builders with {_LUA_RES_VISIBLE} etc.
# ---------------------------------------------------------------------------

# Resource visibility check — expects ``pTech`` in scope.
_LUA_RES_VISIBLE = """\
local function resVisible(resEntry)
    if not resEntry.PrereqTech then return true end
    local t = GameInfo.Technologies[resEntry.PrereqTech]
    return t and pTech:HasTech(t.Index)
end"""

# Victory-enabled check — prints VENABLED| lines for each enabled victory type.
# Yield label table + formatters for trade route yield display.
# fmtY: format array of {YieldIndex, Amount} objects (from GetOutgoingRoutes).
# fmtFlat/sumFlat: format/sum flat 6-element arrays (from Calculate* APIs).
# Both share the yN label table.
_LUA_YIELD_LABELS = 'local yN = {"F","P","G","S","C","A"}'

_LUA_FMT_Y = """\
local function fmtY(tbl)
    if not tbl then return "" end
    local s = ""
    for _, e in ipairs(tbl) do
        if e.Amount and e.Amount > 0 then
            local idx = e.YieldIndex + 1
            if idx >= 1 and idx <= 6 then
                local amt = e.Amount
                if amt == math.floor(amt) then amt = math.floor(amt) end
                s = s .. yN[idx] .. amt
            end
        end
    end
    return s
end"""

_LUA_FMT_FLAT = """\
local function sumFlat(...)
    local s = {0,0,0,0,0,0}
    for _, t in ipairs({...}) do
        if t then for j = 1, 6 do s[j] = s[j] + (t[j] or 0) end end
    end
    return s
end
local function fmtFlat(arr)
    if not arr then return "" end
    local s = ""
    for j = 1, 6 do
        local v = arr[j]
        if v and v > 0 then
            if v == math.floor(v) then v = math.floor(v) end
            s = s .. yN[j] .. v
        end
    end
    return s
end"""

# XP threshold calculation for unit promotions.
# Expects ``exp`` (unit:GetExperience()), ``promClass`` (PromotionClass string) in scope.
# Produces: xpPromoCount, xp, xpNeeded.
# Uses GetExperienceForNextLevel() directly — the game engine already
# accounts for current level when returning the threshold.
_LUA_XP_THRESHOLD = """\
local xpPromoCount = 0
if promClass ~= "" then
    for p in GameInfo.UnitPromotions() do
        if p.PromotionClass == promClass and exp:HasPromotion(p.Index) then
            xpPromoCount = xpPromoCount + 1
        end
    end
end
local xp = exp:GetExperiencePoints()
local xpNeeded = exp:GetExperienceForNextLevel()"""

_LUA_VICTORY_ENABLED = """\
local _vtypes = {"VICTORY_TECHNOLOGY","VICTORY_CULTURE","VICTORY_RELIGIOUS","VICTORY_DIPLOMATIC","VICTORY_CONQUEST"}
for _, vt in ipairs(_vtypes) do
    local row = GameInfo.Victories[vt]
    if row then
        local ok, en = pcall(function() return Game.IsVictoryEnabled(row.Index) end)
        if ok and en then print("VENABLED|" .. vt) end
    end
end"""
