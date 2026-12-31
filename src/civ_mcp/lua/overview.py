"""Overview domain — Lua builders and parsers."""

from __future__ import annotations

from civ_mcp.lua._helpers import _LUA_COMPAT, SENTINEL, _int
from civ_mcp.lua.models import (
    AgentExtras,
    CityRow,
    DiarySnapshot,
    GameOverStatus,
    GameOverview,
    PlayerRow,
    ReligionInfo,
    RivalSnapshot,
    ScoreEntry,
)


def build_overview_query() -> str:
    return """
local id = Game.GetLocalPlayer()
local p = Players[id]
local cfg = PlayerConfigurations[id]
local tr = p:GetTreasury()
local te = p:GetTechs()
local cu = p:GetCulture()
local re = p:GetReligion()
local techIdx = te:GetResearchingTech()
local civicIdx = cu:GetProgressingCivic()
local techName = "None"
if techIdx >= 0 then techName = Locale.Lookup(GameInfo.Technologies[techIdx].Name) end
local civicName = "None"
if civicIdx >= 0 then civicName = Locale.Lookup(GameInfo.Civics[civicIdx].Name) end
local nCities = 0; local totalPop = 0; for i, c in p:GetCities():Members() do nCities = nCities + 1; totalPop = totalPop + c:GetPopulation() end
local nUnits = 0
local unitCounts = {}
local unitMaint = 0
for i, u in p:GetUnits():Members() do
    nUnits = nUnits + 1
    local entry = GameInfo.Units[u:GetType()]
    if entry then
        local shortName = Locale.Lookup(entry.Name)
        unitCounts[shortName] = (unitCounts[shortName] or 0) + 1
        unitMaint = unitMaint + (entry.Maintenance or 0)
    end
end
local myScore = p:GetScore()
local favor = 0
local favorPerTurn = 0
local pDiplo = p:GetDiplomacy()
-- Diplomatic Favor is only available in Gathering Storm.
if p.GetFavor then
    favor = p:GetFavor() or 0
    -- 1. Government tier bonus (govRow.Tier is a string like "GOVERNMENT_TIER_1")
    local govIdx = cu:GetCurrentGovernment()
    if govIdx >= 0 then
        local govRow = GameInfo.Governments[govIdx]
        if govRow and govRow.Tier then
            local n = tonumber(tostring(govRow.Tier):match("(%d+)$")) or 0
            favorPerTurn = favorPerTurn + math.max(1, n)
        end
    end
    -- 2. Alliances (level-based, +1 per alliance level)
    for i = 0, 62 do
        if i ~= id and Players[i] and Players[i]:IsAlive() and Players[i]:IsMajor() and pDiplo:HasMet(i) then
            local ok, ai = pcall(function() return Players[i]:GetDiplomaticAI() end)
            if ok and ai then
                local ok2, stateIdx = pcall(function() return ai:GetDiplomaticStateIndex(id) end)
                if ok2 and stateIdx then
                    local si = tonumber(stateIdx) or -1
                    if si == 0 then
                        local ok3, aLvl = pcall(function() return pDiplo:GetAllianceLevel(i) end)
                        favorPerTurn = favorPerTurn + (tonumber(ok3 and aLvl) or 1)
                    end
                end
            end
        end
    end
    -- 3. Suzerainties (+1 each)
    for i = 0, 62 do
        if Players[i] and Players[i]:IsAlive() then
            local ok, canRecv = pcall(function() return Players[i]:GetInfluence():CanReceiveInfluence() end)
            if ok and canRecv then
                local suzID = Players[i]:GetInfluence():GetSuzerain()
                if suzID == id then favorPerTurn = favorPerTurn + 1 end
            end
        end
    end
end
print(Game.GetCurrentGameTurn() .. "|" .. id .. "|" .. Locale.Lookup(cfg:GetCivilizationShortDescription()):gsub("|", "/") .. "|" .. Locale.Lookup(cfg:GetLeaderName()):gsub("|", "/") .. "|" .. string.format("%.1f", tr:GetGoldBalance()) .. "|" .. string.format("%.1f", tr:GetGoldYield() - tr:GetTotalMaintenance()) .. "|" .. string.format("%.1f", te:GetScienceYield()) .. "|" .. string.format("%.1f", cu:GetCultureYield()) .. "|" .. string.format("%.1f", re:GetFaithBalance()) .. "|" .. techName .. "|" .. civicName .. "|" .. nCities .. "|" .. nUnits .. "|" .. myScore .. "|" .. favor .. "|" .. favorPerTurn .. "|" .. totalPop .. "|" .. string.format("%.1f", tr:GetGoldYield()) .. "|" .. string.format("%.1f", tr:GetTotalMaintenance()))
for i = 0, 62 do
    if i ~= id and Players[i] and Players[i]:IsAlive() and Players[i]:IsMajor() and pDiplo:HasMet(i) then
        local oCfg = PlayerConfigurations[i]
        print("RANK|" .. i .. "|" .. Locale.Lookup(oCfg:GetCivilizationShortDescription()):gsub("|", "/") .. "|" .. Players[i]:GetScore())
    end
end
local pVis = PlayersVisibility[id]
local totalPlots = Map.GetPlotCount()
local revLand, totalLand = 0, 0
for i = 0, totalPlots - 1 do
    local plot = Map.GetPlotByIndex(i)
    if not plot:IsWater() then
        totalLand = totalLand + 1
        if pVis:IsRevealed(plot:GetX(), plot:GetY()) then revLand = revLand + 1 end
    end
end
print("EXPLORE|" .. revLand .. "|" .. totalLand)
local nMajors = 0
local nReligions = 0
for i = 0, 62 do
    if Players[i] and Players[i]:IsMajor() and Players[i]:IsAlive() then
        nMajors = nMajors + 1
        local rType = Players[i]:GetReligion():GetReligionTypeCreated()
        if rType >= 0 then
            nReligions = nReligions + 1
            if i == id or pDiplo:HasMet(i) then
                local rName = "Unknown"
                local rEntry = GameInfo.Religions[rType]
                if rEntry then rName = Locale.Lookup(rEntry.Name) end
                local oCfg = PlayerConfigurations[i]
                local civName = Locale.Lookup(oCfg:GetCivilizationShortDescription())
                print("REL|" .. i .. "|" .. civName .. "|" .. rName)
            end
        end
    end
end
local maxRel = math.floor(nMajors / 2) + 1
print("RELSLOTS|" .. nReligions .. "|" .. maxRel)
-- Era scores are unavailable in the base-game ruleset.
if Game.GetEras then
    local eraManager = Game.GetEras()
    local eraIdx = eraManager:GetCurrentEra()
    local eraEntry = GameInfo.Eras[eraIdx]
    local eraName = eraEntry and Locale.Lookup(eraEntry.Name) or "Unknown"
    local eraScore = eraManager:GetPlayerCurrentScore(id)
    local darkThresh = eraManager:GetPlayerDarkAgeThreshold(id)
    local goldenThresh = eraManager:GetPlayerGoldenAgeThreshold(id)
    print("ERA|" .. eraName .. "|" .. eraScore .. "|" .. darkThresh .. "|" .. goldenThresh)
end
local maxTurns = GameConfiguration.GetValue("GAME_MAX_TURNS") or 0
print("MAXTURNS|" .. maxTurns)
local diffName = "Unknown"
pcall(function()
    local diffHash = PlayerConfigurations[id]:GetHandicapTypeID()
    for d in GameInfo.Difficulties() do
        if GameConfiguration.MakeHash(d.DifficultyType) == diffHash then
            diffName = Locale.Lookup(d.Name)
            break
        end
    end
end)
print("DIFFICULTY|" .. diffName)
local ubParts = {}
for name, count in pairs(unitCounts) do
    table.insert(ubParts, name .. ":" .. count)
end
table.sort(ubParts, function(a, b)
    return tonumber(a:match(":(%d+)$")) > tonumber(b:match(":(%d+)$"))
end)
print("UNITBREAKDOWN|" .. table.concat(ubParts, ",") .. "|" .. unitMaint)
pcall(function()
    local gsIdx = Game.GetGameSpeedType()
    local gsRow = GameInfo.GameSpeeds[gsIdx]
    if gsRow then
        local gsName = Locale.Lookup(gsRow.Name)
        local gsMult = gsRow.CostMultiplier or 100
        print("SPEED|" .. gsRow.GameSpeedType .. "|" .. gsName .. "|" .. gsMult)
    end
end)
local vtypes = {"VICTORY_TECHNOLOGY", "VICTORY_CONQUEST", "VICTORY_CULTURE", "VICTORY_RELIGIOUS", "VICTORY_DIPLOMATIC"}
local vEnabled = {}
for _, vt in ipairs(vtypes) do
    local row = GameInfo.Victories[vt]
    if row then
        local ok, en = pcall(function() return Game.IsVictoryEnabled(row.Index) end)
        if ok and en then table.insert(vEnabled, vt) end
    end
end
if #vEnabled < #vtypes then
    print("VENABLED|" .. table.concat(vEnabled, ","))
end
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)


def build_gameover_check_gamecore() -> str:
    """GameCore: minimal game-over check that survives the defeat screen.

    Uses only Game.GetWinningTeam() and Players[] — no ContextPtr or UI
    lookups. Victory type is reported as Unknown (TestVictory may not work
    in GameCore). Better to detect the game-over with unknown type than
    miss it entirely.
    """
    return f"""
local winTeam = -1
pcall(function() winTeam = Game.GetWinningTeam() end)
if winTeam == nil then winTeam = -1 end -- a UI context answers nil, not -1, while nobody has won
local me = Game.GetLocalPlayer()
if winTeam < 0 then
    -- No formal winner yet — check for player elimination or turn limit.
    local meAlive = true
    pcall(function() meAlive = Players[me]:IsAlive() end)
    -- Check turn limit: Quick speed = 330, Standard = 500.
    -- Game.GetMaxTurns() returns 0 if no limit is set.
    local curTurn = Game.GetCurrentGameTurn()
    local maxTurns = 0
    pcall(function() maxTurns = Game.GetMaxTurns() end)
    if not meAlive then
        -- Player eliminated — all cities lost
        print("GAME_OVER|DEFEAT|Unknown|Elimination|dead|Unknown|-1")
        print("{SENTINEL}")
        return
    end
    if maxTurns > 0 and curTurn >= maxTurns then
        -- Turn limit reached — "Out of Time"
        print("GAME_OVER|DEFEAT|Unknown|TurnLimit|alive|Unknown|-1")
        print("{SENTINEL}")
        return
    end
    print("GAME_ACTIVE")
    print("{SENTINEL}")
    return
end
local winnerId = -1
local winnerName = "Unknown"
local winnerLeader = "Unknown"
for i = 0, 62 do
    local p = Players[i]
    if p and p:IsMajor() and p:IsAlive() and p:GetTeam() == winTeam then
        winnerId = i
        local cfg = PlayerConfigurations[i]
        pcall(function()
            winnerName = Locale.Lookup(cfg:GetCivilizationShortDescription())
            winnerLeader = Locale.Lookup(cfg:GetLeaderName())
        end)
        break
    end
end
local isDefeat = (winnerId ~= me)
local meAlive = true
pcall(function() meAlive = Players[me]:IsAlive() end)
print("GAME_OVER|" .. (isDefeat and "DEFEAT" or "VICTORY") .. "|" .. winnerName .. "|Unknown|" .. (meAlive and "alive" or "dead") .. "|" .. winnerLeader .. "|" .. tostring(winnerId))
print("{SENTINEL}")
"""


def build_gameover_check() -> str:
    """InGame: check if the game is over (EndGameMenu visible).

    Tries Game.TestVictory() first (direct engine query), then falls back to
    heuristic checks: religious majority, diplo VP >= 20 (scans all winning-team
    players), science VP >= needed, domination capitals, and culture tourism.
    Each check is pcall-wrapped so failures don't block detection.
    """
    return """
-- Primary check: GetWinningTeam is reliable regardless of UI state.
-- EndGameMenu control lookup can fail when blockers coexist with victory screen.
local winTeam = -1
pcall(function() winTeam = Game.GetWinningTeam() end)
if winTeam == nil then winTeam = -1 end -- a UI context answers nil, not -1, while nobody has won
local me = Game.GetLocalPlayer()
if winTeam < 0 then
    -- No formal winner — check EndGameMenu, elimination, and turn limit
    local egm = ContextPtr:LookUpControl("/InGame/EndGameMenu")
    if not egm or egm:IsHidden() then
        local meAlive = true
        pcall(function() meAlive = Players[me]:IsAlive() end)
        local curTurn = Game.GetCurrentGameTurn()
        local maxTurns = 0
        pcall(function() maxTurns = Game.GetMaxTurns() end)
        if not meAlive then
            print("GAME_OVER|DEFEAT|Unknown|Elimination|dead|Unknown|-1")
            print("{SENTINEL}")
            return
        end
        if maxTurns > 0 and curTurn >= maxTurns then
            print("GAME_OVER|DEFEAT|Unknown|TurnLimit|alive|Unknown|-1")
            print("{SENTINEL}")
            return
        end
        print("GAME_ACTIVE")
        print("{SENTINEL}")
        return
    end
end
local meAlive = Players[me]:IsAlive()
local winTeam = -1
pcall(function() winTeam = Game.GetWinningTeam() end)
if winTeam == nil then winTeam = -1 end -- a UI context answers nil, not -1, while nobody has won
local winnerId = -1
local winnerName = "Unknown"
local winnerLeader = "Unknown"
local victoryType = "Unknown"
if winTeam >= 0 then
    for i = 0, 62 do
        local p = Players[i]
        if p and p:IsMajor() and p:IsAlive() and p:GetTeam() == winTeam then
            winnerId = i
            local cfg = PlayerConfigurations[i]
            winnerName = Locale.Lookup(cfg:GetCivilizationShortDescription())
            winnerLeader = Locale.Lookup(cfg:GetLeaderName())
            break
        end
    end
end
if winnerId >= 0 then
    local wp = Players[winnerId]
    -- Try each GameInfo.Victories row with Game.TestVictory first (direct engine query)
    pcall(function()
        for row in GameInfo.Victories() do
            if Game.TestVictory(row.Index) then
                victoryType = row.VictoryType
                break
            end
        end
    end)
    -- Fallback heuristics if TestVictory didn't work (can be stale on EndGameMenu)
    if victoryType == "Unknown" then
        -- Religious: winner's religion is majority in all (or nearly all) major civs
        pcall(function()
            local relCreated = wp:GetReligion():GetReligionTypeCreated()
            if relCreated >= 0 then
                local totalM, convM = 0, 0
                for i = 0, 62 do
                    local q = Players[i]
                    if q and q:IsMajor() and q:IsAlive() then
                        totalM = totalM + 1
                        if q:GetReligion():GetReligionInMajorityOfCities() == relCreated then convM = convM + 1 end
                    end
                end
                if convM >= totalM - 1 then victoryType = "VICTORY_RELIGIOUS" end
            end
        end)
    end
    if victoryType == "Unknown" then
        -- Diplomatic: any player with 20+ diplo VP (check all, not just winner — GetStats may fail on winner)
        pcall(function()
            for i = 0, 62 do
                local q = Players[i]
                if q and q:IsMajor() and q:IsAlive() and q:GetTeam() == winTeam then
                    local ok, dvp = pcall(function() return q:GetStats():GetDiplomaticVictoryPoints() end)
                    if ok and dvp and dvp >= 20 then victoryType = "VICTORY_DIPLOMATIC" end
                end
            end
        end)
    end
    if victoryType == "Unknown" then
        -- Science: completed space projects
        pcall(function()
            local ok, svp = pcall(function() return wp:GetStats():GetScienceVictoryPoints() end)
            local ok2, needed = pcall(function() return wp:GetStats():GetScienceVictoryPointsTotalNeeded() end)
            if ok and ok2 and svp and needed and svp >= needed then victoryType = "VICTORY_TECHNOLOGY" end
        end)
    end
    if victoryType == "Unknown" then
        -- Domination: owns all original capitals
        pcall(function()
            local caps, owned = 0, 0
            for i = 0, 62 do
                local q = Players[i]
                if q and q:IsMajor() and q:IsAlive() and i ~= winnerId then
                    caps = caps + 1
                    local oCap = q:GetCities():GetOriginalCapital()
                    if oCap and oCap:GetOwner() == winnerId then owned = owned + 1 end
                end
            end
            if caps > 0 and owned >= caps then victoryType = "VICTORY_CONQUEST" end
        end)
    end
    if victoryType == "Unknown" then
        -- Culture: winner's visiting tourists exceed all others' domestic tourists
        pcall(function()
            local dominated = true
            local checked = 0
            for i = 0, 62 do
                local q = Players[i]
                if q and q:IsMajor() and q:IsAlive() and i ~= winnerId then
                    local okS, stay = pcall(function() return q:GetCulture():GetStaycationers() end)
                    local okV, visit = pcall(function() return wp:GetCulture():GetTouristsFrom(i) end)
                    if okS and okV and stay and visit then
                        checked = checked + 1
                        if visit < stay then
                            dominated = false
                            break
                        end
                    end
                end
            end
            if checked > 0 and dominated then victoryType = "VICTORY_CULTURE" end
        end)
    end
    if victoryType == "Unknown" then
        -- Score: turn limit reached without any other victory condition
        victoryType = "VICTORY_SCORE"
    end
end
-- Emit per-player VP data so Python can cross-check victory type
-- (EndGameMenu APIs for tourism/staycationers are unreliable)
pcall(function()
    for i = 0, 62 do
        local q = Players[i]
        if q and q:IsMajor() and q:IsAlive() then
            local tourism, stay, sciVP, sciNeeded, diploVP = 0, 0, 0, 50, 0
            pcall(function() tourism = q:GetStats():GetTourism() end)
            pcall(function() stay = q:GetCulture():GetStaycationers() end)
            pcall(function() sciVP = q:GetStats():GetScienceVictoryPoints() end)
            pcall(function() sciNeeded = q:GetStats():GetScienceVictoryPointsTotalNeeded() end)
            pcall(function() diploVP = q:GetStats():GetDiplomaticVictoryPoints() end)
            print("VP_DATA|" .. i .. "|" .. tourism .. "|" .. stay .. "|" .. sciVP .. "|" .. sciNeeded .. "|" .. diploVP)
        end
    end
end)
local isDefeat = winTeam >= 0 and Players[me]:GetTeam() ~= winTeam
local result = isDefeat and "DEFEAT" or "VICTORY"
print("GAME_OVER|" .. result .. "|" .. winnerName .. "|" .. victoryType .. "|" .. (meAlive and "alive" or "dead") .. "|" .. winnerLeader .. "|" .. winnerId)
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)


def _infer_victory_from_vp_data(vp_data: dict[int, dict], winner_id: int) -> str | None:
    """Infer victory type from per-player VP data when Lua detection fails.

    Returns a VICTORY_* string or None if Score is genuine.
    """
    winner = vp_data.get(winner_id)
    if not winner:
        return None

    # Science: winner completed all space projects
    if winner["sci_vp"] > 0 and winner["sci_vp"] >= winner["sci_needed"]:
        return "VICTORY_TECHNOLOGY"

    # Diplomatic: 20+ DVP
    if winner["diplo_vp"] >= 20:
        return "VICTORY_DIPLOMATIC"

    # Culture: winner's tourism exceeds all rivals' staycationers
    rivals = {pid: d for pid, d in vp_data.items() if pid != winner_id}
    if winner["tourism"] > 0 and rivals:
        max_rival_stay = max(r["stay"] for r in rivals.values())
        if winner["tourism"] > max_rival_stay:
            return "VICTORY_CULTURE"

    return None


def parse_gameover_response(lines: list[str]) -> GameOverStatus | None:
    """Parse game-over check response. Returns None if game is still active."""
    game_over_line = None
    vp_data: dict[int, dict] = {}

    for line in lines:
        if line == "GAME_ACTIVE":
            return None
        if line.startswith("GAME_OVER|"):
            game_over_line = line
        elif line.startswith("VP_DATA|"):
            parts = line.split("|")
            if len(parts) >= 7:
                pid = int(parts[1])
                vp_data[pid] = {
                    "tourism": int(parts[2]),
                    "stay": int(parts[3]),
                    "sci_vp": int(parts[4]),
                    "sci_needed": int(parts[5]),
                    "diplo_vp": int(parts[6]),
                }

    if not game_over_line:
        return None

    parts = game_over_line.split("|")
    victory_type = parts[3] if len(parts) > 3 else "Unknown"
    winner_name = parts[2] if len(parts) > 2 else "Unknown"

    # Cross-check: if Lua reported Score but VP data suggests otherwise
    winner_id = (
        int(parts[6]) if len(parts) > 6 and parts[6].lstrip("-").isdigit() else -1
    )
    if victory_type == "VICTORY_SCORE" and vp_data and winner_id >= 0:
        corrected = _infer_victory_from_vp_data(vp_data, winner_id)
        if corrected:
            victory_type = corrected

    return GameOverStatus(
        is_game_over=True,
        is_defeat=parts[1] == "DEFEAT",
        winner_name=winner_name,
        winner_leader=parts[5] if len(parts) > 5 else "Unknown",
        victory_type=victory_type,
        player_alive=parts[4] == "alive" if len(parts) > 4 else True,
    )


def parse_overview_response(lines: list[str]) -> GameOverview:
    if not lines:
        raise ValueError("Empty overview response")
    parts = lines[0].split("|")
    if len(parts) < 14:
        raise ValueError(
            f"Overview response has {len(parts)} fields, expected >=14: {lines[0]}"
        )
    rankings: list[ScoreEntry] = []
    explored_land = 0
    total_land = 0
    religions_founded = 0
    religions_max = 0
    our_religion: str | None = None
    founded_religions: list[ReligionInfo] = []
    era_name = ""
    era_score = 0
    era_dark_threshold = 0
    era_golden_threshold = 0
    max_turns = 0
    difficulty = ""
    unit_breakdown: dict[str, int] | None = None
    unit_maintenance = 0
    game_speed = ""
    game_speed_name = ""
    speed_cost_multiplier = 100
    enabled_victories: set[str] = set()
    player_id_parsed = int(parts[1])
    for line in lines[1:]:
        if line.startswith("RANK|"):
            rp = line.split("|")
            if len(rp) >= 4:
                rankings.append(
                    ScoreEntry(
                        player_id=int(rp[1]),
                        civ_name=rp[2],
                        score=int(rp[3]),
                    )
                )
        elif line.startswith("EXPLORE|"):
            ep = line.split("|")
            if len(ep) >= 3:
                explored_land = int(ep[1])
                total_land = int(ep[2])
        elif line.startswith("REL|"):
            rp = line.split("|")
            if len(rp) >= 4:
                ri = ReligionInfo(
                    player_id=int(rp[1]),
                    civ_name=rp[2],
                    religion_name=rp[3],
                )
                founded_religions.append(ri)
                if int(rp[1]) == player_id_parsed:
                    our_religion = rp[3]
        elif line.startswith("RELSLOTS|"):
            rp = line.split("|")
            if len(rp) >= 3:
                religions_founded = int(rp[1])
                religions_max = int(rp[2])
        elif line.startswith("ERA|"):
            ep = line.split("|")
            if len(ep) >= 5:
                era_name = ep[1]
                era_score = int(ep[2])
                era_dark_threshold = int(ep[3])
                era_golden_threshold = int(ep[4])
        elif line.startswith("MAXTURNS|"):
            ep = line.split("|")
            if len(ep) >= 2:
                max_turns = int(ep[1])
        elif line.startswith("DIFFICULTY|"):
            difficulty = line.split("|", 1)[1]
        elif line.startswith("SPEED|"):
            sp = line.split("|")
            if len(sp) >= 4:
                game_speed = sp[1]
                game_speed_name = sp[2]
                try:
                    speed_cost_multiplier = int(sp[3])
                except ValueError:
                    pass
        elif line.startswith("VENABLED|"):
            enabled_victories = set(line.split("|", 1)[1].split(","))
        elif line.startswith("UNITBREAKDOWN|"):
            bp = line.split("|")
            if len(bp) >= 3:
                unit_breakdown = {}
                for pair in bp[1].split(","):
                    if ":" in pair:
                        name, count = pair.rsplit(":", 1)
                        try:
                            unit_breakdown[name] = int(count)
                        except ValueError:
                            pass
                try:
                    unit_maintenance = int(bp[2])
                except ValueError:
                    pass
    return GameOverview(
        turn=int(parts[0]),
        player_id=int(parts[1]),
        civ_name=parts[2],
        leader_name=parts[3],
        gold=float(parts[4]),
        gold_per_turn=float(parts[5]),
        science_yield=float(parts[6]),
        culture_yield=float(parts[7]),
        faith=float(parts[8]),
        current_research=parts[9],
        current_civic=parts[10],
        num_cities=int(parts[11]),
        num_units=int(parts[12]),
        score=int(parts[13]) if len(parts) > 13 else 0,
        diplomatic_favor=int(parts[14]) if len(parts) > 14 else 0,
        favor_per_turn=_int(parts[15]) if len(parts) > 15 else 0,
        total_population=int(parts[16]) if len(parts) > 16 else 0,
        gold_income=float(parts[17]) if len(parts) > 17 else 0.0,
        total_maintenance=float(parts[18]) if len(parts) > 18 else 0.0,
        unit_maintenance=unit_maintenance,
        unit_breakdown=unit_breakdown,
        explored_land=explored_land,
        total_land=total_land,
        rankings=rankings if rankings else None,
        religions_founded=religions_founded,
        religions_max=religions_max,
        our_religion=our_religion,
        founded_religions=founded_religions if founded_religions else None,
        era_name=era_name,
        era_score=era_score,
        era_dark_threshold=era_dark_threshold,
        era_golden_threshold=era_golden_threshold,
        max_turns=max_turns,
        difficulty=difficulty,
        game_speed=game_speed,
        game_speed_name=game_speed_name,
        speed_cost_multiplier=speed_cost_multiplier,
        enabled_victories=enabled_victories,
    )


def build_rival_snapshot_query() -> str:
    """Lightweight per-rival stats for diary power curves. InGame context.

    Output: one RIVAL| line per met major civ (excluding self).
    Format: RIVAL|pid|name|score|cities|pop|sci|cul|gold|mil|techs|civics|faith|sciVP|diploVP|resources
    resources: comma-separated RESOURCE:amount pairs for non-zero stockpiles, e.g. IRON:5,HORSES:2
    """
    return (
        _LUA_COMPAT + " "
        "local me = Game.GetLocalPlayer() "
        "local pDiplo = Players[me]:GetDiplomacy() "
        "for i = 0, 62 do "
        "  if i ~= me and Players[i] and Players[i]:IsMajor() and Players[i]:IsAlive() and pDiplo:HasMet(i) then "
        "    local cfg = PlayerConfigurations[i] "
        "    local name = Locale.Lookup(cfg:GetCivilizationShortDescription()) "
        "    local p = Players[i] "
        "    local score = p:GetScore() "
        "    local nCities, totalPop = 0, 0 "
        "    for _, c in p:GetCities():Members() do nCities = nCities + 1; totalPop = totalPop + c:GetPopulation() end "
        "    local sci = p:GetTechs():GetScienceYield() "
        "    local cul = p:GetCulture():GetCultureYield() "
        "    local gold = p:GetTreasury():GetGoldYield() - p:GetTreasury():GetTotalMaintenance() "
        "    local st = p:GetStats() "
        "    local mil = st:GetMilitaryStrength() "
        "    local techs = st:GetNumTechsResearched() "
        "    local civics = st:GetNumCivicsCompleted() "
        '    local sciVP = civmcpCall(0, st, "GetScienceVictoryPoints") '
        '    local diploVP = civmcpCall(0, st, "GetDiplomaticVictoryPoints") '
        "    local faith = 0 "
        "    pcall(function() faith = p:GetReligion():GetFaithBalance() end) "
        '    local resStr = "" '
        "    local pRes = p:GetResources() "
        "    for row in GameInfo.Resources() do "
        '      if row.ResourceClassType == "RESOURCECLASS_STRATEGIC" then '
        "        local amt = 0 "
        "        pcall(function() amt = pRes:GetResourceAmount(row.Index) end) "
        "        if amt and amt > 0 then "
        '          local rName = row.ResourceType:gsub("RESOURCE_", "") '
        '          resStr = resStr .. (resStr ~= "" and "," or "") .. rName .. ":" .. amt '
        "        end "
        "      end "
        "    end "
        '    print("RIVAL|" .. i .. "|" .. name .. "|" .. score .. "|" .. nCities .. "|" .. totalPop '
        '      .. "|" .. string.format("%.1f", sci) .. "|" .. string.format("%.1f", cul) '
        '      .. "|" .. string.format("%.1f", gold) .. "|" .. mil .. "|" .. techs .. "|" .. civics '
        '      .. "|" .. string.format("%.1f", faith) .. "|" .. sciVP .. "|" .. diploVP .. "|" .. resStr) '
        "  end "
        "end "
        f'print("{SENTINEL}")'
    )


def parse_rival_snapshot_response(lines: list[str]) -> list[RivalSnapshot]:
    """Parse RIVAL| lines from build_rival_snapshot_query."""
    rivals = []
    for line in lines:
        if not line.startswith("RIVAL|"):
            continue
        p = line.split("|")
        if len(p) < 15:
            continue
        stockpiles = {}
        if len(p) > 15 and p[15]:
            for pair in p[15].split(","):
                if ":" in pair:
                    k, v = pair.split(":", 1)
                    try:
                        stockpiles[k] = int(v)
                    except ValueError:
                        pass
        rivals.append(
            RivalSnapshot(
                id=int(p[1]),
                name=p[2],
                score=_int(p[3]),
                cities=_int(p[4]),
                pop=_int(p[5]),
                sci=round(float(p[6]), 1),
                cul=round(float(p[7]), 1),
                gold=round(float(p[8]), 1),
                mil=_int(p[9]),
                techs=_int(p[10]),
                civics=_int(p[11]),
                faith=round(float(p[12]), 1),
                sci_vp=_int(p[13]),
                diplo_vp=_int(p[14]),
                stockpiles=stockpiles,
            )
        )
    return rivals


# ------------------------------------------------------------------
# Diary full snapshot — one row per player per turn + city detail
# ------------------------------------------------------------------


def build_diary_full_query() -> str:
    """Single InGame round-trip: full per-turn snapshot for diary JSONL.

    Emits per-player lines (all alive major civs, omniscient):
        PLAYER|pid|civ|leader|score|cities|pop|sci|cul|gold|goldPT|
              faith|faithPT|favor|favorPT|mil|techsN|civicsN|
              districts|wonders|greatWorks|territory|improvements|
              gov|tourism|stay|relCities|sciVP|diploVP|
              era|eraScore|age|curResearch|curCivic|pantheon|religion|
              explorePct
        PTECHS|pid|TECH1,TECH2,...
        PCIVICS|pid|CIVIC1,CIVIC2,...
        PPOLICIES|pid|POLICY1,POLICY2,...
        PBELIEFS|pid|BELIEF1,BELIEF2,...
        PLUXURIES|pid|TYPE:N,TYPE:N,...
        PSTOCKPILES|pid|TYPE:N,TYPE:N,...
        PUNITS|pid|total|mil|civ|sup|TYPE:N,TYPE:N,...
        PCITY|pid|cityId|name|pop|food|prod|gold|sci|cul|faith|
              housing|am|amNeed|districts|producing|loyalty|loyaltyPT

    Agent-only (local player):
        ADIPLO|rivalName|stateIdx|allianceType|allianceLevel|grievances
        ACS|suzerainties|envoysAvail|name:N,name:N,...
        AGOV|govType|city|established|promo1,promo2,...
        ATRADE|capacity|active|domestic|international
        AGPPTS|className:points,...
        ---END---
    """
    return (
        # --- Setup ---
        _LUA_COMPAT + " "
        "local me = Game.GetLocalPlayer() "
        # The era manager is Rise and Fall+; the base game only has a
        # per-player era. Later eraManager uses are pcall-wrapped.
        "local eraManager = nil "
        "local eraIdx = -1 "
        'if civmcpHas(Game, "GetEras") then '
        "  eraManager = Game.GetEras() "
        "  eraIdx = eraManager:GetCurrentEra() "
        "else "
        '  eraIdx = civmcpCall(-1, Players[me], "GetEra") '
        "end "
        "local eraEntry = GameInfo.Eras[eraIdx] "
        'local eraType = eraEntry and eraEntry.EraType or "UNKNOWN" '
        # Pre-compute territory, improvement, and exploration counts per player
        # (single map scan — also counts revealed land tiles per player)
        "local ownerTerritory = {} "
        "local ownerImprove = {} "
        "local ownerRevealed = {} "
        "local totalLand = 0 "
        # Build alive-major player list + visibility handles once
        "local aliveMajors = {} "
        "local aliveVis = {} "
        "for i = 0, 62 do "
        "  if Players[i] and Players[i]:IsMajor() and Players[i]:IsAlive() then "
        "    aliveMajors[#aliveMajors+1] = i "
        "    aliveVis[i] = PlayersVisibility[i] "
        "  end "
        "end "
        "for idx = 0, Map.GetPlotCount() - 1 do "
        "  local plot = Map.GetPlotByIndex(idx) "
        "  local owner = plot:GetOwner() "
        "  if owner >= 0 and owner < 63 then "
        "    ownerTerritory[owner] = (ownerTerritory[owner] or 0) + 1 "
        "    if plot:GetImprovementType() >= 0 then "
        "      ownerImprove[owner] = (ownerImprove[owner] or 0) + 1 "
        "    end "
        "  end "
        "  if not plot:IsWater() then "
        "    totalLand = totalLand + 1 "
        "    local px, py = plot:GetX(), plot:GetY() "
        "    for _, pid in ipairs(aliveMajors) do "
        "      if aliveVis[pid]:IsRevealed(px, py) then "
        "        ownerRevealed[pid] = (ownerRevealed[pid] or 0) + 1 "
        "      end "
        "    end "
        "  end "
        "end "
        # Hash name lookup for production
        "local hashName = {} "
        "for u in GameInfo.Units() do hashName[u.Hash] = u.UnitType end "
        "for b in GameInfo.Buildings() do hashName[b.Hash] = b.BuildingType end "
        "for d in GameInfo.Districts() do hashName[d.Hash] = d.DistrictType end "
        "for pr in GameInfo.Projects() do hashName[pr.Hash] = pr.ProjectType end "
        # === Player loop (omniscient — all alive major civs) ===
        "for i = 0, 62 do "
        "if Players[i] and Players[i]:IsMajor() and Players[i]:IsAlive() then "
        "  local p = Players[i] "
        "  local cfg = PlayerConfigurations[i] "
        "  local civName = Locale.Lookup(cfg:GetCivilizationShortDescription()) "
        "  local leaderName = Locale.Lookup(cfg:GetLeaderName()) "
        # Basic stats
        "  local sScore = p:GetScore() "
        "  local nCities, totalPop = 0, 0 "
        "  for _, c in p:GetCities():Members() do "
        "    nCities = nCities + 1; totalPop = totalPop + c:GetPopulation() "
        "  end "
        "  local sci = p:GetTechs():GetScienceYield() "
        "  local cul = p:GetCulture():GetCultureYield() "
        "  local tr = p:GetTreasury() "
        "  local goldBal = tr:GetGoldBalance() "
        "  local goldPT = tr:GetGoldYield() - tr:GetTotalMaintenance() "
        "  local faithBal = 0 "
        "  pcall(function() faithBal = p:GetReligion():GetFaithBalance() end) "
        "  local faithPT = 0 "
        "  pcall(function() faithPT = p:GetReligion():GetFaithYield() end) "
        "  local favor = 0 "
        "  pcall(function() favor = p:GetFavor() end) "
        "  local favorPT = 0 "
        # Military & victory stats
        "  local st = p:GetStats() "
        "  local mil = st:GetMilitaryStrength() "
        "  local techsN = st:GetNumTechsResearched() "
        "  local civicsN = st:GetNumCivicsCompleted() "
        '  local sciVP = civmcpCall(0, st, "GetScienceVictoryPoints") '
        '  local diploVP = civmcpCall(0, st, "GetDiplomaticVictoryPoints") '
        "  local tourism = st:GetTourism() "
        "  local relCities = st:GetNumCitiesFollowingReligion() "
        "  local stay = 0 "
        "  pcall(function() stay = p:GetCulture():GetStaycationers() end) "
        # Government
        "  local cu = p:GetCulture() "
        '  local govType = "NONE" '
        "  local govIdx = cu:GetCurrentGovernment() "
        "  if govIdx >= 0 then "
        "    local govRow = GameInfo.Governments[govIdx] "
        '    if govRow then govType = govRow.GovernmentType or "NONE" end '
        "  end "
        # Age (per player)
        '  local age = "NORMAL" '
        "  pcall(function() "
        '    if eraManager:HasHeroicAge(i) then age = "HEROIC" '
        '    elseif eraManager:HasGoldenAge(i) then age = "GOLDEN" '
        '    elseif eraManager:HasDarkAge(i) then age = "DARK" end '
        "  end) "
        # Era score (per player)
        "  local eraScore = 0 "
        "  pcall(function() eraScore = eraManager:GetPlayerCurrentScore(i) end) "
        # Current research/civic (type keys)
        '  local curResearch = "NONE" '
        "  local techIdx = p:GetTechs():GetResearchingTech() "
        "  if techIdx >= 0 then "
        "    local tRow = GameInfo.Technologies[techIdx] "
        "    if tRow then curResearch = tRow.TechnologyType end "
        "  end "
        '  local curCivic = "NONE" '
        "  local civicIdx = cu:GetProgressingCivic() "
        "  if civicIdx >= 0 then "
        "    local cRow = GameInfo.Civics[civicIdx] "
        "    if cRow then curCivic = cRow.CivicType end "
        "  end "
        # Pantheon / Religion (type keys)
        '  local pantheon = "NONE" '
        "  local panIdx = p:GetReligion():GetPantheon() "
        "  if panIdx >= 0 then "
        "    local bRow = GameInfo.Beliefs[panIdx] "
        "    if bRow then pantheon = bRow.BeliefType end "
        "  end "
        '  local religion = "NONE" '
        "  local relType = p:GetReligion():GetReligionTypeCreated() "
        "  if relType >= 0 then "
        "    local rRow = GameInfo.Religions[relType] "
        "    if rRow then religion = rRow.ReligionType end "
        "  end "
        # Infrastructure (iterate cities)
        "  local districtCount, wonderCount, greatWorkCount = 0, 0, 0 "
        "  for _, c in p:GetCities():Members() do "
        "    for _, d in c:GetDistricts():Members() do "
        "      local dInfo = GameInfo.Districts[d:GetType()] "
        '      if dInfo and dInfo.DistrictType ~= "DISTRICT_CITY_CENTER" then '
        "        districtCount = districtCount + 1 "
        "      end "
        "    end "
        "    local blds = c:GetBuildings() "
        "    for bldg in GameInfo.Buildings() do "
        "      if blds:HasBuilding(bldg.Index) then "
        "        if bldg.IsWonder then wonderCount = wonderCount + 1 end "
        "        local nSlots = blds:GetNumGreatWorkSlots(bldg.Index) "
        "        if nSlots and nSlots > 0 then "
        "          for s = 0, nSlots - 1 do "
        "            if blds:GetGreatWorkInSlot(bldg.Index, s) >= 0 then "
        "              greatWorkCount = greatWorkCount + 1 "
        "            end "
        "          end "
        "        end "
        "      end "
        "    end "
        "  end "
        # Territory + improvements from pre-computed map scan
        "  local territory = ownerTerritory[i] or 0 "
        "  local improvementCount = ownerImprove[i] or 0 "
        # Favor per turn (agent only — complex computation; Gathering Storm only)
        '  if i == me and civmcpHas(p, "GetFavor") then '
        "    local pDiplo = p:GetDiplomacy() "
        # Government tier (Tier is a string like "GOVERNMENT_TIER_1")
        "    if govIdx >= 0 then "
        "      local govRow = GameInfo.Governments[govIdx] "
        "      if govRow and govRow.Tier then "
        "        local n = tonumber(tostring(govRow.Tier):match('(%d+)$')) or 0 "
        "        favorPT = favorPT + math.max(1, n) "
        "      end "
        "    end "
        # Alliances (level-based, +1 per alliance level)
        "    for j = 0, 62 do "
        "      if j ~= i and Players[j] and Players[j]:IsAlive() "
        "        and Players[j]:IsMajor() and pDiplo:HasMet(j) then "
        "        local ok, ai = pcall(function() "
        "          return Players[j]:GetDiplomaticAI() end) "
        "        if ok and ai then "
        "          local ok2, si = pcall(function() "
        "            return ai:GetDiplomaticStateIndex(i) end) "
        "          if ok2 and si then "
        "            si = tonumber(si) or -1 "
        "            if si == 0 then "
        "              local ok3, aLvl = pcall(function() "
        "                return pDiplo:GetAllianceLevel(j) end) "
        "              favorPT = favorPT + (tonumber(ok3 and aLvl) or 1) "
        "            end "
        "          end "
        "        end "
        "      end "
        "    end "
        # Suzerainties (+1 each)
        "    for j = 0, 62 do "
        "      if Players[j] and Players[j]:IsAlive() then "
        "        local ok, canRecv = pcall(function() "
        "          return Players[j]:GetInfluence():CanReceiveInfluence() end) "
        "        if ok and canRecv then "
        "          local suzID = Players[j]:GetInfluence():GetSuzerain() "
        "          if suzID == i then favorPT = favorPT + 1 end "
        "        end "
        "      end "
        "    end "
        "  end "
        # --- PLAYER line ---
        "  local explorePct = totalLand > 0 "
        "    and math.floor(100 * (ownerRevealed[i] or 0) / totalLand) or 0 "
        '  print("PLAYER|" .. i '
        '    .. "|" .. civName .. "|" .. leaderName '
        '    .. "|" .. sScore .. "|" .. nCities .. "|" .. totalPop '
        '    .. "|" .. string.format("%.1f", sci) '
        '    .. "|" .. string.format("%.1f", cul) '
        '    .. "|" .. string.format("%.1f", goldBal) '
        '    .. "|" .. string.format("%.1f", goldPT) '
        '    .. "|" .. string.format("%.1f", faithBal) '
        '    .. "|" .. string.format("%.1f", faithPT) '
        '    .. "|" .. favor .. "|" .. favorPT '
        '    .. "|" .. mil .. "|" .. techsN .. "|" .. civicsN '
        '    .. "|" .. districtCount .. "|" .. wonderCount '
        '    .. "|" .. greatWorkCount '
        '    .. "|" .. territory .. "|" .. improvementCount '
        '    .. "|" .. govType .. "|" .. tourism '
        '    .. "|" .. stay .. "|" .. relCities '
        '    .. "|" .. sciVP .. "|" .. diploVP '
        '    .. "|" .. eraType .. "|" .. eraScore .. "|" .. age '
        '    .. "|" .. curResearch .. "|" .. curCivic '
        '    .. "|" .. pantheon .. "|" .. religion '
        '    .. "|" .. explorePct) '
        # --- PTECHS ---
        '  local techStr = "" '
        "  for row in GameInfo.Technologies() do "
        "    if p:GetTechs():HasTech(row.Index) then "
        '      techStr = techStr .. (techStr ~= "" and "," or "") '
        "        .. row.TechnologyType "
        "    end "
        "  end "
        '  print("PTECHS|" .. i .. "|" .. techStr) '
        # --- PCIVICS ---
        '  local civicStr = "" '
        "  for row in GameInfo.Civics() do "
        "    if cu:HasCivic(row.Index) then "
        '      civicStr = civicStr .. (civicStr ~= "" and "," or "") '
        "        .. row.CivicType "
        "    end "
        "  end "
        '  print("PCIVICS|" .. i .. "|" .. civicStr) '
        # --- PPOLICIES ---
        '  local polStr = "" '
        "  local nPSlots = cu:GetNumPolicySlots() "
        "  if nPSlots and nPSlots > 0 then "
        "    for s = 0, nPSlots - 1 do "
        "      local pIdx = cu:GetSlotPolicy(s) "
        "      if pIdx >= 0 then "
        "        local pRow = GameInfo.Policies[pIdx] "
        "        if pRow then "
        '          polStr = polStr .. (polStr ~= "" and "," or "") '
        "            .. pRow.PolicyType "
        "        end "
        "      end "
        "    end "
        "  end "
        '  print("PPOLICIES|" .. i .. "|" .. polStr) '
        # --- PBELIEFS ---
        '  local beliefStr = "" '
        "  if relType >= 0 then "
        "    for b = 0, 20 do "
        "      local bIdx = -1 "
        "      pcall(function() bIdx = p:GetReligion():GetBelief(b) end) "
        "      if bIdx and bIdx >= 0 then "
        "        local bRow = GameInfo.Beliefs[bIdx] "
        "        if bRow then "
        '          beliefStr = beliefStr .. (beliefStr ~= "" and "," or "") '
        "            .. bRow.BeliefType "
        "        end "
        "      end "
        "    end "
        "  end "
        '  print("PBELIEFS|" .. i .. "|" .. beliefStr) '
        # --- PLUXURIES ---
        '  local luxStr = "" '
        "  local pRes = p:GetResources() "
        "  for row in GameInfo.Resources() do "
        '    if row.ResourceClassType == "RESOURCECLASS_LUXURY" then '
        "      local amt = 0 "
        "      pcall(function() amt = pRes:GetResourceAmount(row.Index) end) "
        "      if amt and amt > 0 then "
        '        local rShort = string.gsub(row.ResourceType, "RESOURCE_", "") '
        '        luxStr = luxStr .. (luxStr ~= "" and "," or "") '
        '          .. rShort .. ":" .. amt '
        "      end "
        "    end "
        "  end "
        '  print("PLUXURIES|" .. i .. "|" .. luxStr) '
        # --- PSTOCKPILES ---
        '  local stockStr = "" '
        "  for row in GameInfo.Resources() do "
        '    if row.ResourceClassType == "RESOURCECLASS_STRATEGIC" then '
        "      local amt = 0 "
        "      pcall(function() amt = pRes:GetResourceAmount(row.Index) end) "
        "      if amt and amt > 0 then "
        '        local rShort = string.gsub(row.ResourceType, "RESOURCE_", "") '
        '        stockStr = stockStr .. (stockStr ~= "" and "," or "") '
        '          .. rShort .. ":" .. amt '
        "      end "
        "    end "
        "  end "
        '  print("PSTOCKPILES|" .. i .. "|" .. stockStr) '
        # --- PUNITS ---
        "  local nTotal, nMil, nCiv, nSup = 0, 0, 0, 0 "
        "  local comp = {} "
        "  for _, u in p:GetUnits():Members() do "
        "    if u:GetX() ~= -9999 then "
        "      local entry = GameInfo.Units[u:GetType()] "
        "      if entry then "
        '        local ut = string.gsub(entry.UnitType or "UNKNOWN", "UNIT_", "") '
        "        comp[ut] = (comp[ut] or 0) + 1 "
        "        nTotal = nTotal + 1 "
        '        local fc = entry.FormationClass or "" '
        '        if fc == "FORMATION_CLASS_LAND_COMBAT" '
        '          or fc == "FORMATION_CLASS_NAVAL" then '
        "          nMil = nMil + 1 "
        '        elseif fc == "FORMATION_CLASS_CIVILIAN" then '
        "          nCiv = nCiv + 1 "
        '        elseif fc == "FORMATION_CLASS_SUPPORT" then '
        "          nSup = nSup + 1 "
        "        else nMil = nMil + 1 end "
        "      end "
        "    end "
        "  end "
        '  local compStr = "" '
        "  for k, v in pairs(comp) do "
        '    compStr = compStr .. (compStr ~= "" and "," or "") '
        '      .. k .. ":" .. v '
        "  end "
        '  print("PUNITS|" .. i .. "|" .. nTotal .. "|" .. nMil '
        '    .. "|" .. nCiv .. "|" .. nSup .. "|" .. compStr) '
        # --- PCITY per city ---
        "  for _, c in p:GetCities():Members() do "
        "    local cID = c:GetID() "
        "    local cName = Locale.Lookup(c:GetName()) "
        "    local cPop = c:GetPopulation() "
        "    local g = c:GetGrowth() "
        # Production
        '    local producing = "NONE" '
        "    pcall(function() "
        "      local bq = c:GetBuildQueue() "
        "      if bq:GetSize() > 0 then "
        "        local h = bq:GetCurrentProductionTypeHash() "
        '        producing = hashName[h] or "UNKNOWN" '
        "      end "
        "    end) "
        # Districts in this city
        '    local dStr = "" '
        "    for _, d in c:GetDistricts():Members() do "
        "      local dInfo = GameInfo.Districts[d:GetType()] "
        "      if dInfo then "
        '        local short = string.gsub(dInfo.DistrictType, "DISTRICT_", "") '
        '        dStr = dStr .. (dStr ~= "" and "," or "") .. short '
        "      end "
        "    end "
        # Loyalty
        "    local loyalty, loyaltyPT = 100.0, 0.0 "
        "    pcall(function() "
        "      local ci = c:GetCulturalIdentity() "
        "      loyalty = ci:GetLoyalty() "
        "      loyaltyPT = ci:GetLoyaltyPerTurn() "
        "    end) "
        # Amenities needed
        "    local amNeed = 0 "
        "    pcall(function() amNeed = g:GetAmenitiesNeeded() end) "
        "    local amTotal = amNeed + g:GetAmenities() "
        # Print PCITY
        '    print("PCITY|" .. i .. "|" .. cID '
        '      .. "|" .. cName .. "|" .. cPop '
        '      .. "|" .. string.format("%.1f", c:GetYield(0)) '
        '      .. "|" .. string.format("%.1f", c:GetYield(1)) '
        '      .. "|" .. string.format("%.1f", c:GetYield(2)) '
        '      .. "|" .. string.format("%.1f", c:GetYield(3)) '
        '      .. "|" .. string.format("%.1f", c:GetYield(4)) '
        '      .. "|" .. string.format("%.1f", c:GetYield(5)) '
        '      .. "|" .. string.format("%.1f", g:GetHousing()) '
        '      .. "|" .. amTotal .. "|" .. amNeed '
        '      .. "|" .. dStr .. "|" .. producing '
        '      .. "|" .. string.format("%.1f", loyalty) '
        '      .. "|" .. string.format("%.1f", loyaltyPT)) '
        "  end "
        "end "
        "end "
        # === Agent-only section ===
        # Diplomacy per rival (met majors only)
        "local pDiplo = Players[me]:GetDiplomacy() "
        "for i = 0, 62 do "
        "  if i ~= me and Players[i] and Players[i]:IsAlive() "
        "    and Players[i]:IsMajor() and pDiplo:HasMet(i) then "
        "    local cfg = PlayerConfigurations[i] "
        "    local name = Locale.Lookup(cfg:GetCivilizationShortDescription()) "
        "    local stateIdx = -1 "
        "    pcall(function() "
        "      stateIdx = Players[i]:GetDiplomaticAI():GetDiplomaticStateIndex(me) "
        "    end) "
        "    local grievances = 0 "
        "    pcall(function() grievances = pDiplo:GetGrievancesAgainst(i) end) "
        '    local allianceType = "none" '
        "    local allianceLevel = 0 "
        "    if stateIdx == 0 then "
        "      pcall(function() allianceLevel = pDiplo:GetAllianceLevel(i) end) "
        "      pcall(function() "
        "        local aType = pDiplo:GetAllianceType(i) "
        "        if aType and aType >= 0 then "
        "          local aRow = GameInfo.Alliances[aType] "
        "          if aRow then allianceType = aRow.AllianceType end "
        "        end "
        "      end) "
        "    end "
        '    print("ADIPLO|" .. name .. "|" .. stateIdx '
        '      .. "|" .. allianceType .. "|" .. allianceLevel '
        '      .. "|" .. grievances) '
        "  end "
        "end "
        # City-state envoys
        "local suzCount = 0 "
        "local envoysAvail = 0 "
        "pcall(function() "
        "  envoysAvail = Players[me]:GetInfluence():GetTokensToGive() "
        "end) "
        'local envoyStr = "" '
        "for i = 0, 62 do "
        "  if i ~= me and Players[i] and Players[i]:IsAlive() "
        "    and not Players[i]:IsMajor() and not Players[i]:IsBarbarian() then "
        "    local csInf = Players[i]:GetInfluence() "
        "    local envoys = 0 "
        "    pcall(function() envoys = csInf:GetTokensReceived(me) end) "
        "    local suzID = -1 "
        "    pcall(function() suzID = csInf:GetSuzerain() end) "
        "    if suzID == me then suzCount = suzCount + 1 end "
        "    if envoys > 0 then "
        "      local csName = Locale.Lookup("
        "        PlayerConfigurations[i]:GetCivilizationShortDescription()) "
        "      local suffix = (suzID == me) and '*' or '' "
        '      envoyStr = envoyStr .. (envoyStr ~= "" and "," or "") '
        '        .. csName .. suffix .. ":" .. envoys '
        "    end "
        "  end "
        "end "
        'print("ACS|" .. suzCount .. "|" .. envoysAvail .. "|" .. envoyStr) '
        # Governors
        'local pGovs = civmcpCall(nil, Players[me], "GetGovernors") '
        'if pGovs and civmcpHas(GameInfo, "Governors") then '
        "  for gRow in GameInfo.Governors() do "
        "    local ok, hasGov = pcall(function() "
        "      return pGovs:HasGovernor(gRow.Hash) end) "
        "    if ok and hasGov then "
        "      local gov = pGovs:GetGovernor(gRow.Hash) "
        '      local gType = string.gsub(gRow.GovernorType, "GOVERNOR_", "") '
        '      local cityName = "NONE" '
        "      local established = false "
        "      pcall(function() "
        "        local cObj = gov:GetAssignedCity() "
        "        if cObj then "
        "          cityName = Locale.Lookup(cObj:GetName()) "
        "          established = gov:IsEstablished() "
        "        end "
        "      end) "
        '      local promoStr = "" '
        "      for pRow in GameInfo.GovernorPromotions() do "
        "        pcall(function() "
        "          if gov:HasPromotion(pRow.Hash) then "
        "            local short = string.gsub("
        '              pRow.GovernorPromotionType, "GOVERNOR_PROMOTION_", "") '
        '            promoStr = promoStr .. (promoStr ~= "" and "," or "") '
        "              .. short "
        "          end "
        "        end) "
        "      end "
        '      print("AGOV|" .. gType .. "|" .. cityName '
        '        .. "|" .. tostring(established) .. "|" .. promoStr) '
        "    end "
        "  end "
        "end "
        # Trade routes — must iterate cities, player-level GetOutgoingRoutes() is nil
        "local trCap, trActive, trDom, trIntl = 0, 0, 0, 0 "
        "pcall(function() "
        "  trCap = Players[me]:GetTrade():GetOutgoingRouteCapacity() or 0 "
        "end) "
        "local trSeen = {} "
        "for _, city in Players[me]:GetCities():Members() do "
        "  pcall(function() "
        "    local routes = city:GetTrade():GetOutgoingRoutes() "
        "    if not routes then return end "
        "    for _, r in ipairs(routes) do "
        "      local key = r.TraderUnitID "
        "        .. '_' .. r.DestinationCityPlayer "
        "        .. '_' .. r.DestinationCityID "
        "      if not trSeen[key] then "
        "        trSeen[key] = true "
        "        trActive = trActive + 1 "
        "        if r.DestinationCityPlayer == me then "
        "          trDom = trDom + 1 "
        "        else trIntl = trIntl + 1 end "
        "      end "
        "    end "
        "  end) "
        "end "
        'print("ATRADE|" .. trCap .. "|" .. trActive '
        '  .. "|" .. trDom .. "|" .. trIntl) '
        # Great people points
        'local gpStr = "" '
        "local pGP = Players[me]:GetGreatPeoplePoints() "
        "if pGP then "
        "  for cls in GameInfo.GreatPersonClasses() do "
        "    local pts = 0 "
        "    pcall(function() pts = pGP:GetPointsTotal(cls.Index) end) "
        "    if pts and pts > 0 then "
        "      local cName = Locale.Lookup(cls.Name) "
        '      gpStr = gpStr .. (gpStr ~= "" and "," or "") '
        '        .. cName .. ":" .. pts '
        "    end "
        "  end "
        "end "
        'print("AGPPTS|" .. gpStr) '
        f'print("{SENTINEL}")'
    )


def _parse_kv_pairs(s: str) -> dict[str, int]:
    """Parse 'KEY:N,KEY:N,...' into {KEY: N, ...}."""
    result: dict[str, int] = {}
    if not s:
        return result
    for pair in s.split(","):
        if ":" in pair:
            k, v = pair.split(":", 1)
            try:
                result[k] = _int(v)
            except ValueError:
                pass
    return result


def parse_diary_full_response(lines: list[str]) -> DiarySnapshot:
    """Parse tagged lines from build_diary_full_query into a DiarySnapshot."""
    players: list[PlayerRow] = []
    cities: list[CityRow] = []
    agent = AgentExtras()
    player_map: dict[int, PlayerRow] = {}

    for line in lines:
        if line.startswith("PLAYER|"):
            p = line.split("|")
            if len(p) < 36:
                continue
            pid = int(p[1])
            row = PlayerRow(
                pid=pid,
                civ=p[2],
                leader=p[3],
                is_agent=False,  # set by server.py based on local player
                score=_int(p[4]),
                cities=_int(p[5]),
                pop=_int(p[6]),
                science=round(float(p[7]), 1),
                culture=round(float(p[8]), 1),
                gold=round(float(p[9]), 1),
                gold_per_turn=round(float(p[10]), 1),
                faith=round(float(p[11]), 1),
                faith_per_turn=round(float(p[12]), 1),
                favor=_int(p[13]),
                favor_per_turn=_int(p[14]),
                military=_int(p[15]),
                techs_completed=_int(p[16]),
                civics_completed=_int(p[17]),
                districts=_int(p[18]),
                wonders=_int(p[19]),
                great_works=_int(p[20]),
                territory=_int(p[21]),
                improvements=_int(p[22]),
                government=p[23],
                tourism=_int(p[24]),
                staycationers=_int(p[25]),
                religion_cities=_int(p[26]),
                sci_vp=_int(p[27]),
                diplo_vp=_int(p[28]),
                era=p[29],
                era_score=_int(p[30]),
                age=p[31],
                current_research=p[32],
                current_civic=p[33],
                pantheon=p[34],
                religion=p[35],
                exploration_pct=_int(p[36]) if len(p) > 36 else 0,
            )
            players.append(row)
            player_map[pid] = row

        elif line.startswith("PTECHS|"):
            p = line.split("|", 3)
            if len(p) >= 3:
                pid = int(p[1])
                if pid in player_map:
                    techs = [t for t in p[2].split(",") if t]
                    player_map[pid].techs = techs
                    player_map[pid].techs_completed = len(techs)

        elif line.startswith("PCIVICS|"):
            p = line.split("|", 3)
            if len(p) >= 3:
                pid = int(p[1])
                if pid in player_map:
                    civics = [c for c in p[2].split(",") if c]
                    player_map[pid].civics = civics
                    player_map[pid].civics_completed = len(civics)

        elif line.startswith("PPOLICIES|"):
            p = line.split("|", 3)
            if len(p) >= 3:
                pid = int(p[1])
                if pid in player_map:
                    player_map[pid].policies = [pol for pol in p[2].split(",") if pol]

        elif line.startswith("PBELIEFS|"):
            p = line.split("|", 3)
            if len(p) >= 3:
                pid = int(p[1])
                if pid in player_map:
                    player_map[pid].religion_beliefs = [b for b in p[2].split(",") if b]

        elif line.startswith("PLUXURIES|"):
            p = line.split("|", 3)
            if len(p) >= 3:
                pid = int(p[1])
                if pid in player_map:
                    player_map[pid].luxuries = _parse_kv_pairs(p[2])

        elif line.startswith("PSTOCKPILES|"):
            p = line.split("|", 3)
            if len(p) >= 3:
                pid = int(p[1])
                if pid in player_map:
                    player_map[pid].stockpiles = _parse_kv_pairs(p[2])

        elif line.startswith("PUNITS|"):
            p = line.split("|")
            if len(p) >= 7:
                pid = int(p[1])
                if pid in player_map:
                    player_map[pid].units_total = _int(p[2])
                    player_map[pid].units_military = _int(p[3])
                    player_map[pid].units_civilian = _int(p[4])
                    player_map[pid].units_support = _int(p[5])
                    player_map[pid].unit_composition = _parse_kv_pairs(p[6])

        elif line.startswith("PCITY|"):
            p = line.split("|")
            if len(p) >= 18:
                cities.append(
                    CityRow(
                        pid=int(p[1]),
                        city_id=int(p[2]),
                        city=p[3],
                        pop=_int(p[4]),
                        food=round(float(p[5]), 1),
                        production=round(float(p[6]), 1),
                        gold=round(float(p[7]), 1),
                        science=round(float(p[8]), 1),
                        culture=round(float(p[9]), 1),
                        faith=round(float(p[10]), 1),
                        housing=round(float(p[11]), 1),
                        amenities=_int(p[12]),
                        amenities_needed=_int(p[13]),
                        districts=p[14],
                        producing=p[15],
                        loyalty=round(float(p[16]), 1),
                        loyalty_per_turn=round(float(p[17]), 1),
                    )
                )

        # --- Agent-only lines ---
        elif line.startswith("ADIPLO|"):
            p = line.split("|")
            if len(p) >= 6:
                agent.diplo_states[p[1]] = {
                    "state": _int(p[2]),
                    "alliance": p[3] if p[3] != "none" else None,
                    "alliance_level": _int(p[4]),
                    "grievances": _int(p[5]),
                }

        elif line.startswith("ACS|"):
            p = line.split("|")
            if len(p) >= 4:
                agent.suzerainties = _int(p[1])
                agent.envoys_available = _int(p[2])
                agent.envoys_sent = _parse_kv_pairs(p[3])

        elif line.startswith("AGOV|"):
            p = line.split("|")
            if len(p) >= 5:
                agent.governors.append(
                    {
                        "type": p[1],
                        "city": p[2],
                        "established": p[3] == "true",
                        "promotions": [pr for pr in p[4].split(",") if pr],
                    }
                )

        elif line.startswith("ATRADE|"):
            p = line.split("|")
            if len(p) >= 5:
                agent.trade_capacity = _int(p[1])
                agent.trade_active = _int(p[2])
                agent.trade_domestic = _int(p[3])
                agent.trade_international = _int(p[4])

        elif line.startswith("AGPPTS|"):
            agent.gp_points = _parse_kv_pairs(line[7:])

    return DiarySnapshot(players=players, cities=cities, agent=agent)
