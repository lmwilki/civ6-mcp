"""Offline stand-in for the Civ VI Lua API, one profile per ruleset.

The generated Lua in ``civ_mcp.lua`` is executed under ``lupa`` (Lua 5.1)
against the small fake game below. A *profile* names the methods, GameInfo
tables, GameInfo rows and enum members that are nil in a ruleset:

    standard         base game ("Standard Rules")
    rise_and_fall    Rise and Fall without Gathering Storm
    gathering_storm  everything present

These stubs can only prove that the guards hold for the names listed here.
They say nothing about which APIs the real game is missing: the lists come
from forks that fixed crashes against live base-game sessions and from which
expansion's UI Lua and schema reference each name. The Rise and Fall / Gathering
Storm split is inferred from the game files only; nobody has run it live.

Run as a script to dump every case's Gathering Storm output as JSON. This is
how ``fixtures/ruleset_gs_golden.json`` was produced, with PYTHONPATH pointing
at a checkout of the builders from before any ruleset guard was added:

    PYTHONPATH=<old checkout>/src python tests/ruleset_stubs.py out.json
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field

from lupa import lua51

import civ_mcp.lua as lq

# ---------------------------------------------------------------------------
# What each expansion adds (nil without it)
# ---------------------------------------------------------------------------

# Rise and Fall: era manager, governors, loyalty, alliance types.
RF_METHODS = frozenset(
    {
        "GetEras",
        "GetGovernors",
        "GetCulturalIdentity",
        "GetAllianceType",
        "GetAllianceLevel",
        "GetNextRebelledCity",
    }
)
RF_TABLES = frozenset(
    {
        "Governors",
        "GovernorPromotions",
        "GovernorPromotionSets",
        "GovernorPromotionPrereqs",
        "CommemorationTypes",
        "Alliances",
    }
)
RF_ENUMS = frozenset(
    {
        "PlayerOperations.APPOINT_GOVERNOR",
        "PlayerOperations.ASSIGN_GOVERNOR",
        "PlayerOperations.PROMOTE_GOVERNOR",
        "PlayerOperations.PARAM_GOVERNOR_TYPE",
        "PlayerOperations.PARAM_GOVERNOR_PROMOTION_TYPE",
        "PlayerOperations.COMMEMORATE",
        "PlayerOperations.PARAM_COMMEMORATION_TYPE",
        "CityDestroyDirectives.REJECT",
    }
)

# Gathering Storm: diplomatic favor, grievances, World Congress, strategic
# stockpiles, victory points.
GS_METHODS = frozenset(
    {
        "GetFavor",
        "GetGrievancesAgainst",
        "GetWorldCongress",
        "GetResourceStockpileCap",
        "GetResourceAccumulationPerTurn",
        "GetUnitResourceDemandPerTurn",
        "GetResourceImportPerTurn",
        "GetScienceVictoryPoints",
        "GetScienceVictoryPointsTotalNeeded",
        "GetDiplomaticVictoryPoints",
        "IsDominantOver",
    }
)
GS_TABLES = frozenset({"Resolutions"})
GS_ROWS = frozenset({"Victories.VICTORY_DIPLOMATIC"})
GS_ENUMS = frozenset(
    {
        "DealItemTypes.FAVOR",
        "Events.WorldCongressStage1",
        "PlayerOperations.WORLD_CONGRESS_RESOLUTION_VOTE",
        "PlayerOperations.WORLD_CONGRESS_SUBMIT_TURN",
        "PlayerOperations.WORLD_CONGRESS_LOOKED_AT_AVAILABLE",
        "PlayerOperations.PARAM_RESOLUTION_TYPE",
        "PlayerOperations.PARAM_RESOLUTION_OPTION",
        "PlayerOperations.PARAM_RESOLUTION_SELECTION",
        "PlayerOperations.PARAM_WORLD_CONGRESS_VOTES",
    }
)

EXPANSION_METHODS = RF_METHODS | GS_METHODS


@dataclass(frozen=True)
class Profile:
    name: str
    missing_methods: frozenset[str] = frozenset()
    missing_tables: frozenset[str] = frozenset()
    missing_rows: frozenset[str] = frozenset()
    missing_enums: frozenset[str] = frozenset()


STANDARD = Profile(
    "standard",
    missing_methods=RF_METHODS | GS_METHODS,
    missing_tables=RF_TABLES | GS_TABLES,
    missing_rows=GS_ROWS,
    missing_enums=RF_ENUMS | GS_ENUMS,
)
RISE_AND_FALL = Profile(
    "rise_and_fall",
    missing_methods=GS_METHODS,
    missing_tables=GS_TABLES,
    missing_rows=GS_ROWS,
    missing_enums=GS_ENUMS,
)
GATHERING_STORM = Profile("gathering_storm")

PROFILES = {p.name: p for p in (STANDARD, RISE_AND_FALL, GATHERING_STORM)}

# ---------------------------------------------------------------------------
# The fake game
#
# Players: 0 = us (Rome), 1 = Egypt (met, allied), 3 = Greece (met, declared
# friend), 2 = Geneva (city-state). Everything is stateless: requests are
# accepted and ignored.
#
# Objects are built with mk{...}. A method the profile lists as missing reads
# as nil. A method that is not stubbed explicitly falls back to a harmless
# default (Is*/Has*/Can* -> false, Get* -> 0) so incidental getters need no
# boilerplate. Every expansion API is stubbed explicitly with a distinctive
# value, and calls to them are counted in CALLS. CALLS.REQUEST counts the
# calls that would change game state.
# ---------------------------------------------------------------------------

STUB_LUA = r"""
CALLS = {}

local function mk(methods)
    return setmetatable({}, {__index = function(_, k)
        if MISSING[k] then return nil end
        local v = methods[k]
        if v ~= nil then
            if TRACKED[k] and type(v) == "function" then
                return function(...)
                    CALLS[k] = (CALLS[k] or 0) + 1
                    return v(...)
                end
            end
            return v
        end
        if type(k) ~= "string" then return nil end
        if k:find("^Is") or k:find("^Has") or k:find("^Can") then
            return function() return false end
        end
        if k:find("^Get") then return function() return 0 end end
        return nil
    end})
end

local function enum(name, explicit)
    return setmetatable({}, {__index = function(_, k)
        if MISSING_ENUMS[name .. "." .. k] then return nil end
        if explicit and explicit[k] ~= nil then return explicit[k] end
        local h = 7
        for i = 1, #k do h = (h * 31 + k:byte(i)) % 1000003 end
        return h
    end})
end

local function members(items)
    return function() return ipairs(items) end
end

-- Wraps the calls that would change game state, so tests can tell whether a
-- chunk bailed before reaching one.
local function request(fn)
    return function(...)
        CALLS.REQUEST = (CALLS.REQUEST or 0) + 1
        return fn(...)
    end
end

-- GameInfo ------------------------------------------------------------------
local nextHash = 1000
local function gi(tableName, keyField, rows)
    local kept = {}
    for _, r in ipairs(rows) do
        if not MISSING_ROWS[tableName .. "." .. tostring(r[keyField])] then
            r.Index = #kept
            nextHash = nextHash + 1
            r.Hash = nextHash
            if r.Name == nil then r.Name = r[keyField] end
            kept[#kept + 1] = r
        end
    end
    local byKey = {}
    for _, r in ipairs(kept) do
        if r[keyField] ~= nil then byKey[r[keyField]] = r end
    end
    return setmetatable({}, {
        __call = function()
            local i = 0
            return function() i = i + 1; return kept[i] end
        end,
        __index = function(_, k)
            if type(k) == "number" then return kept[k + 1] end
            return byKey[k]
        end,
    })
end

local tables = {
    Units = gi("Units", "UnitType", {
        {UnitType = "UNIT_WARRIOR", Name = "Warrior", Maintenance = 1, FormationClass = "FORMATION_CLASS_LAND_COMBAT"},
        {UnitType = "UNIT_BUILDER", Name = "Builder", Maintenance = 0, FormationClass = "FORMATION_CLASS_CIVILIAN"},
    }),
    Buildings = gi("Buildings", "BuildingType", {
        {BuildingType = "BUILDING_MONUMENT", Name = "Monument", IsWonder = false},
        {BuildingType = "BUILDING_PYRAMIDS", Name = "Pyramids", IsWonder = true},
    }),
    Districts = gi("Districts", "DistrictType", {
        {DistrictType = "DISTRICT_CITY_CENTER", Name = "City Center"},
        {DistrictType = "DISTRICT_CAMPUS", Name = "Campus", PrereqTech = "TECH_POTTERY"},
        {DistrictType = "DISTRICT_SPACEPORT", Name = "Spaceport"},
    }),
    Projects = gi("Projects", "ProjectType", {
        {ProjectType = "PROJECT_LAUNCH_EARTH_SATELLITE", Name = "Launch Earth Satellite", PrereqTech = "TECH_ROCKETRY"},
        {ProjectType = "PROJECT_LAUNCH_MOON_LANDING", Name = "Launch Moon Landing"},
    }),
    Technologies = gi("Technologies", "TechnologyType", {
        {TechnologyType = "TECH_POTTERY", Name = "Pottery", EraType = "ERA_ANCIENT", Cost = 25},
        {TechnologyType = "TECH_MINING", Name = "Mining", EraType = "ERA_ANCIENT", Cost = 25},
        {TechnologyType = "TECH_BRONZE_WORKING", Name = "Bronze Working", EraType = "ERA_ANCIENT", Cost = 80},
        {TechnologyType = "TECH_ROCKETRY", Name = "Rocketry", EraType = "ERA_ATOMIC", Cost = 1800},
        {TechnologyType = "TECH_SATELLITES", Name = "Satellites", EraType = "ERA_INFORMATION", Cost = 2100},
    }),
    TechnologyPrereqs = gi("TechnologyPrereqs", "Technology", {
        {Technology = "TECH_BRONZE_WORKING", PrereqTech = "TECH_MINING"},
    }),
    Civics = gi("Civics", "CivicType", {
        {CivicType = "CIVIC_CODE_OF_LAWS", Name = "Code of Laws", EraType = "ERA_ANCIENT"},
        {CivicType = "CIVIC_CRAFTSMANSHIP", Name = "Craftsmanship", EraType = "ERA_ANCIENT"},
        {CivicType = "CIVIC_STATE_WORKFORCE", Name = "State Workforce", EraType = "ERA_ANCIENT"},
        {CivicType = "CIVIC_DIPLOMATIC_SERVICE", Name = "Diplomatic Service", EraType = "ERA_RENAISSANCE"},
        {CivicType = "CIVIC_NATIONALISM", Name = "Nationalism", EraType = "ERA_INDUSTRIAL"},
    }),
    CivicPrereqs = gi("CivicPrereqs", "Civic", {
        {Civic = "CIVIC_CRAFTSMANSHIP", PrereqCivic = "CIVIC_CODE_OF_LAWS"},
        {Civic = "CIVIC_STATE_WORKFORCE", PrereqCivic = "CIVIC_CRAFTSMANSHIP"},
        {Civic = "CIVIC_NATIONALISM", PrereqCivic = "CIVIC_STATE_WORKFORCE"},
    }),
    Boosts = gi("Boosts", "BoostID", {
        {BoostID = 1, TechnologyType = "TECH_BRONZE_WORKING", TriggerDescription = "Kill 3 Barbarians"},
        {BoostID = 2, CivicType = "CIVIC_CRAFTSMANSHIP", TriggerDescription = "Improve 3 tiles"},
    }),
    Eras = gi("Eras", "EraType", {
        {EraType = "ERA_ANCIENT", Name = "Ancient Era", ChronologyIndex = 1},
        {EraType = "ERA_CLASSICAL", Name = "Classical Era", ChronologyIndex = 2},
        {EraType = "ERA_MEDIEVAL", Name = "Medieval Era", ChronologyIndex = 3},
        {EraType = "ERA_RENAISSANCE", Name = "Renaissance Era", ChronologyIndex = 4},
        {EraType = "ERA_INDUSTRIAL", Name = "Industrial Era", ChronologyIndex = 5},
        {EraType = "ERA_MODERN", Name = "Modern Era", ChronologyIndex = 6},
        {EraType = "ERA_ATOMIC", Name = "Atomic Era", ChronologyIndex = 7},
        {EraType = "ERA_INFORMATION", Name = "Information Era", ChronologyIndex = 8},
    }),
    Governments = gi("Governments", "GovernmentType", {
        {GovernmentType = "GOVERNMENT_CHIEFDOM", Name = "Chiefdom", Tier = "GOVERNMENT_TIER_2"},
    }),
    Policies = gi("Policies", "PolicyType", {
        {PolicyType = "POLICY_DISCIPLINE", Name = "Discipline"},
    }),
    Religions = gi("Religions", "ReligionType", {
        {ReligionType = "RELIGION_CATHOLICISM", Name = "Catholicism"},
    }),
    Beliefs = gi("Beliefs", "BeliefType", {
        {BeliefType = "BELIEF_GOD_OF_THE_FORGE", Name = "God of the Forge"},
    }),
    GreatPersonClasses = gi("GreatPersonClasses", "GreatPersonClassType", {
        {GreatPersonClassType = "GREAT_PERSON_CLASS_SCIENTIST", Name = "Great Scientist"},
    }),
    Improvements = gi("Improvements", "ImprovementType", {
        {ImprovementType = "IMPROVEMENT_MINE", Name = "Mine", PrereqTech = "TECH_MINING"},
    }),
    Resources = gi("Resources", "ResourceType", {
        {ResourceType = "RESOURCE_IRON", Name = "Iron", ResourceClassType = "RESOURCECLASS_STRATEGIC", PrereqTech = "TECH_BRONZE_WORKING"},
        {ResourceType = "RESOURCE_HORSES", Name = "Horses", ResourceClassType = "RESOURCECLASS_STRATEGIC"},
        {ResourceType = "RESOURCE_WINE", Name = "Wine", ResourceClassType = "RESOURCECLASS_LUXURY"},
        {ResourceType = "RESOURCE_WHEAT", Name = "Wheat", ResourceClassType = "RESOURCECLASS_BONUS"},
    }),
    Agendas = gi("Agendas", "AgendaType", {
        {AgendaType = "AGENDA_QUEEN_OF_NILE", Name = "Queen of the Nile", Description = "Likes strong militaries"},
    }),
    HistoricalAgendas = gi("HistoricalAgendas", "LeaderType", {
        {LeaderType = "LEADER_CLEOPATRA", AgendaType = "AGENDA_QUEEN_OF_NILE"},
    }),
    Victories = gi("Victories", "VictoryType", {
        {VictoryType = "VICTORY_TECHNOLOGY", Name = "Science"},
        {VictoryType = "VICTORY_CULTURE", Name = "Culture"},
        {VictoryType = "VICTORY_CONQUEST", Name = "Domination"},
        {VictoryType = "VICTORY_RELIGIOUS", Name = "Religious"},
        {VictoryType = "VICTORY_DIPLOMATIC", Name = "Diplomatic"},
    }),
    Difficulties = gi("Difficulties", "DifficultyType", {
        {DifficultyType = "DIFFICULTY_PRINCE", Name = "Prince"},
    }),
    GameSpeeds = gi("GameSpeeds", "GameSpeedType", {
        {GameSpeedType = "GAMESPEED_STANDARD", Name = "Standard", CostMultiplier = 100},
    }),
    -- Rise and Fall
    Governors = gi("Governors", "GovernorType", {
        {GovernorType = "GOVERNOR_THE_EDUCATOR", Name = "Pingala", Title = "The Educator", Description = "Boosts science and culture", TransitionStrength = 100},
        {GovernorType = "GOVERNOR_THE_DEFENDER", Name = "Victor", Title = "The Castellan", Description = "Defends the city", TransitionStrength = 100},
    }),
    GovernorPromotions = gi("GovernorPromotions", "GovernorPromotionType", {
        {GovernorPromotionType = "GOVERNOR_PROMOTION_EDUCATOR_LIBRARIAN", Name = "Librarian", Description = "+15% science", Level = 0, Column = 1},
        {GovernorPromotionType = "GOVERNOR_PROMOTION_EDUCATOR_RESEARCHER", Name = "Researcher", Description = "+1 science per citizen", Level = 1, Column = 0},
        {GovernorPromotionType = "GOVERNOR_PROMOTION_REDOUBT", Name = "Redoubt", Description = "+5 city strength", Level = 0, Column = 1},
    }),
    GovernorPromotionSets = gi("GovernorPromotionSets", "GovernorPromotion", {
        {GovernorType = "GOVERNOR_THE_EDUCATOR", GovernorPromotion = "GOVERNOR_PROMOTION_EDUCATOR_LIBRARIAN"},
        {GovernorType = "GOVERNOR_THE_EDUCATOR", GovernorPromotion = "GOVERNOR_PROMOTION_EDUCATOR_RESEARCHER"},
        {GovernorType = "GOVERNOR_THE_DEFENDER", GovernorPromotion = "GOVERNOR_PROMOTION_REDOUBT"},
    }),
    GovernorPromotionPrereqs = gi("GovernorPromotionPrereqs", "GovernorPromotionType", {
        {GovernorPromotionType = "GOVERNOR_PROMOTION_EDUCATOR_RESEARCHER", PrereqGovernorPromotion = "GOVERNOR_PROMOTION_EDUCATOR_LIBRARIAN"},
    }),
    CommemorationTypes = gi("CommemorationTypes", "CommemorationType", {
        {CommemorationType = "COMMEMORATION_SCIENTIFIC", NormalAgeBonusDescription = "Free Inquiry (normal)", GoldenAgeBonusDescription = "Free Inquiry (golden)", DarkAgeBonusDescription = "Free Inquiry (dark)"},
        {CommemorationType = "COMMEMORATION_CULTURAL", NormalAgeBonusDescription = "Pen, Brush, and Voice (normal)", GoldenAgeBonusDescription = "Pen, Brush, and Voice (golden)", DarkAgeBonusDescription = "Pen, Brush, and Voice (dark)"},
    }),
    Alliances = gi("Alliances", "AllianceType", {
        {AllianceType = "ALLIANCE_RESEARCH", Name = "Research Alliance"},
        {AllianceType = "ALLIANCE_CULTURAL", Name = "Cultural Alliance"},
    }),
    -- Gathering Storm
    Resolutions = gi("Resolutions", "ResolutionType", {
        {ResolutionType = "WC_RES_LUXURY", Name = "Luxury Policy", TargetKind = "TARGET_RESOURCE", Effect1Description = "Duplicates grant amenities", Effect2Description = "The resource grants no amenities"},
    }),
}
for name in pairs(MISSING_TABLES) do tables[name] = nil end
GameInfo = tables

-- Enums ---------------------------------------------------------------------
PlayerOperations = enum("PlayerOperations")
UnitOperationTypes = enum("UnitOperationTypes")
CityCommandTypes = enum("CityCommandTypes")
CityOperationTypes = enum("CityOperationTypes")
CityDestroyDirectives = enum("CityDestroyDirectives")
DealItemTypes = enum("DealItemTypes", {GOLD = 1, RESOURCES = 2, AGREEMENTS = 3, CITIES = 4, GREATWORK = 5, FAVOR = 6})
DealAgreementTypes = enum("DealAgreementTypes")
DealDirection = enum("DealDirection")
DealProposalAction = enum("DealProposalAction")
ActionTypes = enum("ActionTypes")
DefenseTypes = enum("DefenseTypes")

-- Cities --------------------------------------------------------------------
local function district(typeName, x, y)
    return mk{
        GetType = function() return GameInfo.Districts[typeName].Index end,
        GetX = function() return x end,
        GetY = function() return y end,
        IsComplete = function() return true end,
        GetDefenseStrength = function() return 18 end,
        GetMaxDamage = function() return 200 end,
        GetDamage = function() return 20 end,
    }
end

local function city(owner, id, name, x, y, pop, loyalty)
    local districts = {district("DISTRICT_CITY_CENTER", x, y), district("DISTRICT_CAMPUS", x + 1, y)}
    return mk{
        GetID = function() return id end,
        GetOwner = function() return owner end,
        GetName = function() return name end,
        GetX = function() return x end,
        GetY = function() return y end,
        GetPopulation = function() return pop end,
        IsCapital = function() return id % 65536 == 0 end,
        IsOriginalCapital = function() return id % 65536 == 0 end,
        GetYield = function(_, yieldIndex) return 2.5 + yieldIndex end,
        GetStrengthValue = function() return 25 end,
        GetBuildQueue = function() return mk{
            GetSize = function() return 1 end,
            GetCurrentProductionTypeHash = function() return GameInfo.Units["UNIT_WARRIOR"].Hash end,
            GetTurnsLeft = function() return 4 end,
        } end,
        GetGrowth = function() return mk{
            GetAmenitiesNeeded = function() return 2 end,
            GetAmenities = function() return 1 end,
            GetHousing = function() return 6.0 end,
            GetTurnsUntilGrowth = function() return 5 end,
            GetFoodSurplus = function() return 1.5 end,
            GetFood = function() return 10.0 end,
            GetGrowthThreshold = function() return 24 end,
        } end,
        GetDistricts = function() return mk{Members = members(districts)} end,
        GetBuildings = function() return mk{
            HasBuilding = function(_, idx) return idx == 0 end,
            IsPillaged = function() return false end,
        } end,
        GetReligion = function() return mk{GetMajorityReligion = function() return -1 end} end,
        GetTrade = function() return mk{GetOutgoingRoutes = function() return {} end} end,
        -- Rise and Fall: loyalty
        GetCulturalIdentity = function() return mk{
            GetLoyalty = function() return loyalty end,
            GetMaxLoyalty = function() return 100 end,
            GetLoyaltyPerTurn = function() return -3.5 end,
            GetTurnsToConversion = function() return 7 end,
        } end,
    }
end

local playerCities = {
    [0] = {city(0, 65536, "Roma", 10, 10, 7, 77.5), city(0, 65537, "Ostia", 14, 10, 3, 100)},
    [1] = {city(1, 131072, "Thebes", 20, 12, 5, 62.0)},
    [3] = {city(3, 262144, "Athens", 30, 8, 6, 88.0)},
    [2] = {city(2, 196608, "Geneva", 5, 20, 4, 100)},
}

-- Governors (Rise and Fall) -------------------------------------------------
local educator = mk{
    GetAssignedCity = function() return playerCities[0][1] end,
    IsEstablished = function() return true end,
    GetTurnsToEstablish = function() return 0 end,
    HasPromotion = function(_, key)
        local row = GameInfo.GovernorPromotions["GOVERNOR_PROMOTION_EDUCATOR_LIBRARIAN"]
        return key == row.Index or key == row.Hash
    end,
}
local governors = mk{
    GetGovernorPoints = function() return 3 end,
    GetGovernorPointsSpent = function() return 2 end,
    CanAppoint = function() return true end,
    HasGovernor = function(_, hash) return hash == GameInfo.Governors["GOVERNOR_THE_EDUCATOR"].Hash end,
    GetGovernor = function() return educator end,
    CanPromoteGovernor = function() return true end,
}

-- Players -------------------------------------------------------------------
local names = {
    [0] = {civ = "Rome", leader = "Trajan", leaderType = "LEADER_TRAJAN"},
    [1] = {civ = "Egypt", leader = "Cleopatra", leaderType = "LEADER_CLEOPATRA"},
    [2] = {civ = "Geneva", leader = "Geneva", leaderType = "LEADER_MINOR_CIV_SCIENTIFIC"},
    [3] = {civ = "Greece", leader = "Pericles", leaderType = "LEADER_PERICLES"},
}
-- How each rival's AI regards us: 0 = ALLIED, 1 = DECLARED_FRIEND.
local stateTowardUs = {[1] = 0, [3] = 1}

local function player(id, isMajor)
    local cities = playerCities[id]
    local units = {
        mk{GetType = function() return 0 end, GetX = function() return 10 end, GetY = function() return 11 end},
    }
    return mk{
        IsAlive = function() return true end,
        IsMajor = function() return isMajor end,
        IsBarbarian = function() return false end,
        IsTurnActive = function() return id == 0 end,
        GetTeam = function() return id end,
        GetScore = function() return 100 + id * 10 end,
        GetEra = function() return 1 end,
        GetCities = function() return mk{
            Members = members(cities),
            GetCapitalCity = function() return cities[1] end,
            GetCount = function() return #cities end,
            GetNextCapturedCity = function() return nil end,
            -- Rise and Fall: a city that flipped to us through loyalty
            GetNextRebelledCity = function() return cities[2] end,
        } end,
        GetUnits = function() return mk{Members = members(units)} end,
        GetTreasury = function() return mk{
            GetGoldBalance = function() return 500 + id end,
            GetGoldYield = function() return 35.5 end,
            GetTotalMaintenance = function() return 5.5 end,
        } end,
        GetTechs = function() return mk{
            GetResearchingTech = function() return 0 end,
            GetScienceYield = function() return 25.5 end,
            GetTurnsToResearch = function() return 3 end,
            GetResearchCost = function() return 25 end,
            GetResearchProgress = function() return 10 end,
            -- Mining is known; Pottery is in progress; the rest are locked.
            HasTech = function(_, idx) return idx == 1 end,
            CanResearch = function(_, idx) return idx == 0 or idx == 2 end,
            HasBoostBeenTriggered = function() return false end,
        } end,
        GetCulture = function() return mk{
            GetProgressingCivic = function() return 1 end,
            GetCultureYield = function() return 18.5 end,
            GetCurrentGovernment = function() return 0 end,
            GetTurnsLeftOnCurrentCivic = function() return 6 end,
            GetCultureCost = function() return 40 end,
            GetCulturalProgress = function() return 20 end,
            -- Code of Laws and Diplomatic Service are complete.
            HasCivic = function(_, idx) return idx == 0 or idx == 3 end,
            HasBoostBeenTriggered = function() return false end,
            GetNumPolicySlots = function() return 1 end,
            GetSlotPolicy = function() return 0 end,
            GetStaycationers = function() return 12 end,
            GetTouristsFrom = function() return 3 end,
            -- Gathering Storm
            IsDominantOver = function() return true end,
        } end,
        GetReligion = function() return mk{
            GetFaithBalance = function() return 12.5 end,
            GetFaithYield = function() return 2.5 end,
            GetReligionTypeCreated = function() return id == 1 and 0 or -1 end,
            GetReligionInMajorityOfCities = function() return -1 end,
            GetPantheon = function() return -1 end,
        } end,
        GetStats = function() return mk{
            GetMilitaryStrength = function() return 150 + id end,
            GetNumTechsResearched = function() return 8 end,
            GetNumCivicsCompleted = function() return 5 end,
            GetTourism = function() return 4 end,
            GetNumCitiesFollowingReligion = function() return 1 end,
            -- Gathering Storm: victory points
            GetScienceVictoryPoints = function() return 2 end,
            GetScienceVictoryPointsTotalNeeded = function() return 4 end,
            GetDiplomaticVictoryPoints = function() return 6 end,
        } end,
        GetInfluence = function() return mk{
            CanReceiveInfluence = function() return not isMajor end,
            GetSuzerain = function() return 0 end,
            GetTokensToGive = function() return 1 end,
            GetTokensReceived = function() return 3 end,
        } end,
        GetResources = function() return mk{
            IsResourceVisible = function() return true end,
            GetResourceAmount = function(_, idx) return idx + 2 end,
            -- Gathering Storm: strategic stockpiles
            GetResourceStockpileCap = function() return 50 end,
            GetResourceAccumulationPerTurn = function() return 4 end,
            GetUnitResourceDemandPerTurn = function() return 1 end,
            GetResourceImportPerTurn = function() return 2 end,
        } end,
        GetTrade = function() return mk{GetOutgoingRouteCapacity = function() return 2 end} end,
        GetGreatPeoplePoints = function() return mk{GetPointsTotal = function() return 9 end} end,
        GetAgendaTypes = function() return {0} end,
        GetDiplomaticAI = function() return mk{
            GetDiplomaticStateIndex = function() return stateTowardUs[id] or 3 end,
            GetDiplomaticModifiers = function() return {{Score = 5, Text = "First impression"}} end,
        } end,
        GetDiplomacy = function() return mk{
            HasMet = function() return true end,
            IsAtWarWith = function() return false end,
            GetVisibilityOn = function() return 1 end,
            HasDelegationAt = function() return true end,
            HasEmbassyAt = function() return false end,
            HasDefensivePact = function() return false end,
            IsDiplomaticActionValid = function(_, action) return action == "DIPLOACTION_DENOUNCE" end,
            CanDeclareWarOn = function() return true end,
            HasOpenBordersFrom = function() return false end,
            -- Rise and Fall: alliance types
            GetAllianceType = function() return 0 end,
            GetAllianceLevel = function() return 2 end,
            -- Gathering Storm
            GetGrievancesAgainst = function() return 14 end,
        } end,
        -- Rise and Fall
        GetGovernors = function() return governors end,
        -- Gathering Storm
        GetFavor = function() return 45 end,
    }
end

Players = {[0] = player(0, true), [1] = player(1, true), [2] = player(2, false), [3] = player(3, true)}

PlayerConfigurations = {}
for id, n in pairs(names) do
    PlayerConfigurations[id] = mk{
        GetCivilizationShortDescription = function() return n.civ end,
        GetLeaderName = function() return n.leader end,
        GetLeaderTypeName = function() return n.leaderType end,
        GetPlayerName = function() return n.civ end,
        GetHandicapTypeID = function() return GameInfo.Difficulties["DIFFICULTY_PRINCE"].Hash end,
    }
end

PlayersVisibility = {}
for id in pairs(names) do
    PlayersVisibility[id] = mk{
        IsRevealed = function() return true end,
        IsVisible = function() return true end,
    }
end

-- Map: 4x2, one owned tile with an improved resource --------------------------
local function plot(index, x, y)
    return mk{
        GetIndex = function() return index end,
        GetX = function() return x end,
        GetY = function() return y end,
        IsWater = function() return false end,
        GetOwner = function() return index == 0 and 0 or -1 end,
        GetResourceType = function() return index == 0 and 0 or -1 end,
        GetImprovementType = function() return index == 0 and 0 or -1 end,
        GetDistrictType = function() return -1 end,
        GetWonderType = function() return -1 end,
        IsImprovementPillaged = function() return false end,
    }
end
local plots = {}
for y = 0, 1 do for x = 0, 3 do plots[#plots + 1] = plot(#plots, x, y) end end
Map = mk{
    GetGridSize = function() return 4, 2 end,
    GetPlotCount = function() return #plots end,
    GetPlotByIndex = function(i) return plots[i + 1] end,
    GetPlot = function(x, y)
        if x < 0 or x > 3 or y < 0 or y > 1 then return nil end
        return plots[y * 4 + x + 1]
    end,
    GetPlotDistance = function(x1, y1, x2, y2) return math.max(math.abs(x1 - x2), math.abs(y1 - y2)) end,
    GetUnitsAt = function() return nil end,
    GetCityPlots = function() return mk{GetPurchasedPlots = function() return {0} end} end,
}

-- Game ----------------------------------------------------------------------
-- Gathering Storm: World Congress, in session with one resolution.
local congress = mk{
    IsInSession = function() return true end,
    GetMeetingStatus = function() return {TurnsLeft = 0} end,
    GetVotesandFavorCost = function() return {MaxVotes = 3, [0] = 0, [1] = 10, [2] = 30, [3] = 60} end,
    GetResolutions = function() return {{
        Type = GameInfo.Resolutions["WC_RES_LUXURY"].Hash,
        TargetType = "ResourceType",
        PossibleTargets = {"Wine", "Silk"},
    }} end,
    GetProposals = function() return {{
        SenderID = 1, TargetID = 0, Type = 2, Description = "Aid request",
    }} end,
}
-- Rise and Fall: era manager.
local eras = mk{
    GetCurrentEra = function() return 2 end,
    GetPlayerCurrentScore = function() return 12 end,
    GetPlayerDarkAgeThreshold = function() return 10 end,
    GetPlayerGoldenAgeThreshold = function() return 20 end,
    GetPlayerNumAllowedCommemorations = function() return 1 end,
    GetPlayerActiveCommemorations = function() return {0} end,
    GetPlayerCommemorateChoices = function() return {0, 1} end,
    HasHeroicGoldenAge = function() return false end,
    HasGoldenAge = function() return true end,
    HasDarkAge = function() return false end,
}
Game = mk{
    GetLocalPlayer = function() return 0 end,
    GetCurrentGameTurn = function() return 42 end,
    GetGameSpeedType = function() return 0 end,
    IsVictoryEnabled = function() return true end,
    GetEras = function() return eras end,
    GetWorldCongress = function() return congress end,
}
GameConfiguration = mk{
    GetValue = function() return 500 end,
    MakeHash = function() return 0 end,
}
Locale = mk{Lookup = function(value) return tostring(value) end}

-- Managers: accept and ignore -------------------------------------------------
local function dealItem(itemType)
    return mk{
        GetType = function() return itemType end,
        GetFromPlayerID = function() return 0 end,
        GetAmount = function() return 5 end,
        GetDuration = function() return 0 end,
        GetValueTypeID = function() return "" end,
        GetSubTypeID = function() return "" end,
        SetAmount = function() end,
        SetDuration = function() end,
        SetSubType = function() end,
        SetValueType = function() end,
    }
end
local dealItems = {}
local deal = mk{
    AddItemOfType = function(_, itemType)
        assert(itemType ~= nil, "AddItemOfType called with a nil item type")
        local item = dealItem(itemType)
        dealItems[#dealItems + 1] = item
        return item
    end,
    GetItemCount = function() return #dealItems end,
    Items = function()
        local i = 0
        return function() i = i + 1; return dealItems[i] end
    end,
}
DealManager = mk{
    GetWorkingDeal = function() return deal end,
    HasPendingDeal = function() return false end,
    ClearWorkingDeal = function() end,
    SendWorkingDeal = request(function() end),
}
DiplomacyManager = mk{
    FindOpenSessionID = function() return -1 end,
    RequestSession = request(function() end),
    AddResponse = function() end,
    CloseSession = function() end,
}
CityManager = mk{
    GetCity = function(owner, index) return playerCities[owner][index + 1] end,
    CanStartCommand = function(_, _, params)
        for k in pairs(params) do assert(k ~= nil) end
        return true
    end,
    RequestCommand = request(function() end),
}
UI = mk{
    RequestPlayerOperation = request(function(_, operation, params)
        assert(operation ~= nil, "RequestPlayerOperation called with a nil operation")
    end),
    RequestAction = request(function() end),
}
ContextPtr = mk{LookUpControl = function() return nil end}
LuaEvents = mk{DiplomacyActionView_ShowIngameUI = function() end}
Events = enum("Events", {
    HideLeaderScreen = function() end,
    WorldCongressStage1 = {Add = function() end, Remove = function() end},
})
"""


def run_lua(code: str, profile: Profile) -> tuple[list[str], dict[str, int]]:
    """Execute ``code`` against the fake game. Returns (printed lines, call counts).

    Raises ``lupa.LuaError`` on a Lua runtime error, as the game would abort
    the chunk and FireTuner would report it.
    """
    lua = lua51.LuaRuntime(unpack_returned_tuples=True)
    g = lua.globals()
    lines: list[str] = []
    g.print = lambda *values: lines.append("\t".join(str(v) for v in values))

    def lua_set(names) -> object:
        return lua.table_from({name: True for name in names})

    g.MISSING = lua_set(profile.missing_methods)
    g.MISSING_TABLES = lua_set(profile.missing_tables)
    g.MISSING_ROWS = lua_set(profile.missing_rows)
    g.MISSING_ENUMS = lua_set(profile.missing_enums)
    g.TRACKED = lua_set(EXPANSION_METHODS)
    lua.execute(STUB_LUA)
    lua.execute(code)
    return lines, dict(g.CALLS.items())


# ---------------------------------------------------------------------------
# Cases: every builder that touches an expansion-only API
# ---------------------------------------------------------------------------

_FAVOR = [{"type": "FAVOR", "amount": 5}]
_GOLD = [{"type": "GOLD", "amount": 10}]


@dataclass(frozen=True)
class Case:
    name: str
    build: Callable[[], str]
    # Expansion APIs the builder is expected to call when they exist. This is
    # what shows the stub world actually reaches the guarded call sites.
    reaches: frozenset[str] = field(default_factory=frozenset)


def _case(name: str, build: Callable[[], str], *reaches: str) -> Case:
    return Case(name, build, frozenset(reaches))


CASES = [
    _case("overview", lq.build_overview_query, "GetFavor", "GetEras"),
    _case(
        "rival_snapshot",
        lq.build_rival_snapshot_query,
        "GetScienceVictoryPoints",
        "GetDiplomaticVictoryPoints",
    ),
    _case(
        "diary_full",
        lq.build_diary_full_query,
        "GetEras",
        "GetFavor",
        "GetScienceVictoryPoints",
        "GetDiplomaticVictoryPoints",
        "GetCulturalIdentity",
        "GetGrievancesAgainst",
        "GetAllianceLevel",
        "GetAllianceType",
        "GetGovernors",
    ),
    _case("tech_civics", lq.build_tech_civics_query, "GetEras"),
    _case("cities", lq.build_cities_query, "GetCulturalIdentity"),
    _case(
        "city_capture_keep",
        lambda: lq.build_resolve_city_capture("keep"),
        "GetNextRebelledCity",
    ),
    _case(
        "city_capture_reject",
        lambda: lq.build_resolve_city_capture("reject"),
        "GetNextRebelledCity",
    ),
    _case(
        "diplomacy",
        lq.build_diplomacy_query,
        "GetGrievancesAgainst",
        "GetCulturalIdentity",
        "GetAllianceType",
        "GetAllianceLevel",
    ),
    _case(
        "form_alliance",
        lambda: lq.build_form_alliance(3, "RESEARCH"),
    ),
    _case("propose_trade_gold", lambda: lq.build_propose_trade(1, _GOLD, _GOLD)),
    _case("propose_trade_favor", lambda: lq.build_propose_trade(1, _FAVOR, _GOLD)),
    _case("test_trade_favor", lambda: lq.build_test_trade(1, _GOLD, _FAVOR)),
    _case("governors", lq.build_governors_query, "GetGovernors"),
    _case(
        "appoint_governor",
        lambda: lq.build_appoint_governor("GOVERNOR_THE_DEFENDER"),
        "GetGovernors",
    ),
    _case(
        "assign_governor",
        lambda: lq.build_assign_governor("GOVERNOR_THE_EDUCATOR", 65537),
    ),
    _case(
        "promote_governor",
        lambda: lq.build_promote_governor(
            "GOVERNOR_THE_EDUCATOR", "GOVERNOR_PROMOTION_EDUCATOR_RESEARCHER"
        ),
        "GetGovernors",
    ),
    _case("dedications", lq.build_dedications_query, "GetEras"),
    _case("choose_dedication", lambda: lq.build_choose_dedication(1), "GetEras"),
    _case(
        "world_congress", lq.build_world_congress_query, "GetWorldCongress", "GetFavor"
    ),
    _case("congress_vote", lambda: lq.build_congress_vote(1001, 1, 0, 2)),
    _case("congress_submit", lq.build_congress_submit),
    _case("register_wc_voter", lambda: lq.build_register_wc_voter(None)),
    _case(
        "empire_resources",
        lq.build_empire_resources_query,
        "GetResourceStockpileCap",
        "GetResourceAccumulationPerTurn",
        "GetUnitResourceDemandPerTurn",
        "GetResourceImportPerTurn",
    ),
    _case(
        "stockpile",
        lq.build_stockpile_query,
        "GetResourceStockpileCap",
        "GetResourceAccumulationPerTurn",
        "GetUnitResourceDemandPerTurn",
        "GetResourceImportPerTurn",
    ),
    _case(
        "victory_progress",
        lq.build_victory_progress_query,
        "GetScienceVictoryPoints",
        "GetScienceVictoryPointsTotalNeeded",
        "GetDiplomaticVictoryPoints",
        "IsDominantOver",
    ),
]

CASES_BY_NAME = {c.name: c for c in CASES}


def run_case(name: str, profile: Profile) -> tuple[list[str], dict[str, int]]:
    """Run one case. The sentinel must be the last line; it is stripped."""
    lines, calls = run_lua(CASES_BY_NAME[name].build(), profile)
    assert lines and lines[-1] == lq.SENTINEL, f"{name}: no sentinel, got {lines[-3:]}"
    return lines[:-1], calls


def main() -> None:
    out = {c.name: run_case(c.name, GATHERING_STORM)[0] for c in CASES}
    with open(sys.argv[1], "w", encoding="ascii", newline="\n") as f:
        json.dump(out, f, indent=1, ensure_ascii=True)
        f.write("\n")


if __name__ == "__main__":
    main()
