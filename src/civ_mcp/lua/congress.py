"""World Congress domain — Lua builders and parsers."""

from __future__ import annotations

from civ_mcp.lua._helpers import (
    SENTINEL,
    _bail,
    _require_feature,
    lua_int,
    raise_if_unsupported,
)
from civ_mcp.lua.models import CongressProposal, CongressResolution, WorldCongressStatus

# The regular session's voting stage, as WorldCongressPopup.lua CheckShouldOpen()
# tests it.  Stage 2 (special session) only carries discussion proposals,
# which no tool here can vote on.
_VOTING_STAGE = 'Game.GetCurrentTurnSegment() == DB.MakeHash("TURNSEG_WORLDCONGRESS_1")'

# InGame globals recording what this server did to the congress on a game
# turn.  The game keeps "already submitted" only in WorldCongressPopup's
# file-local m_HasAccepted, which OnAccept() sets and nothing outside that
# file can read, so a submit sent from here has to be remembered here.
_MARK_SUBMITTED = "__civmcp_wc_submitted_turn = Game.GetCurrentGameTurn()"
_MARK_CAST_FAILED = "__civmcp_wc_cast_failed_turn = Game.GetCurrentGameTurn()"


def build_world_congress_query() -> str:
    """Get World Congress status, resolutions, and proposals (InGame context)."""
    return f"""
{_require_feature("world_congress")}
local me = Game.GetLocalPlayer()
local pDiplo = Players[me]:GetDiplomacy()
local wc = Game.GetWorldCongress()
if not wc then {_bail("ERR:NO_WORLD_CONGRESS|World Congress not available yet")} end
local inSession = wc:IsInSession()
local meeting = wc:GetMeetingStatus()
local turnsLeft = meeting and meeting.TurnsLeft or -1
local favor = Players[me]:GetFavor()
local costs = wc:GetVotesandFavorCost()
local maxVotes = costs.MaxVotes or 5
local costStr = ""
for i = 0, maxVotes do
    if i > 0 then costStr = costStr .. "," end
    costStr = costStr .. tostring(costs[i] or 0)
end
print("WC_STATUS|" .. tostring(inSession) .. "|" .. turnsLeft .. "|" .. favor .. "|" .. maxVotes .. "|" .. costStr)
local ress = wc:GetResolutions()
if ress then
    for _, res in ipairs(ress) do
        local rType = res.Type
        local gRes = nil
        for row in GameInfo.Resolutions() do
            if row.Hash == rType then gRes = row end
        end
        local typeName = gRes and gRes.ResolutionType or ("HASH_" .. tostring(rType))
        local name = gRes and Locale.Lookup(gRes.Name) or "Unknown"
        local targetKind = gRes and (gRes.TargetKind or "") or ""
        local effectA = gRes and gRes.Effect1Description and Locale.Lookup(gRes.Effect1Description) or ""
        local effectB = gRes and gRes.Effect2Description and Locale.Lookup(gRes.Effect2Description) or ""
        local isPassed = "0"
        local winner = -1
        local chosen = ""
        if not inSession then
            isPassed = "1"
            winner = res.Winner or -1
            if res.ChosenThing then
                if res.TargetType == "PlayerType" then
                    local pid = tonumber(res.ChosenThing)
                    if pid and PlayerConfigurations[pid] and pDiplo:HasMet(pid) then
                        chosen = Locale.Lookup(PlayerConfigurations[pid]:GetCivilizationShortDescription())
                    else
                        chosen = "Unmet Player"
                    end
                else
                    chosen = Locale.Lookup(res.ChosenThing)
                end
            end
        end
        local targets = ""
        if res.PossibleTargets then
            local isPlayerType = (res.TargetType == "PlayerType")
            for ti, tgt in ipairs(res.PossibleTargets) do
                if ti > 1 then targets = targets .. "~" end
                local tName = ""
                local tId = tostring(ti - 1)  -- 0-based index as fallback ID
                if isPlayerType then
                    -- PlayerType: targets are player IDs (numbers)
                    local pid = tonumber(tgt)
                    tId = tostring(pid or (ti - 1))
                    if pid and PlayerConfigurations[pid] and pDiplo:HasMet(pid) then
                        tName = Locale.Lookup(PlayerConfigurations[pid]:GetCivilizationShortDescription())
                    else
                        tName = "Unmet Player"
                    end
                else
                    -- Other types (District, Yield, etc.): targets are LOC key strings
                    local ok, resolved = pcall(Locale.Lookup, tostring(tgt))
                    if ok and resolved then tName = resolved
                    else tName = tostring(tgt) end
                end
                targets = targets .. tId .. ":" .. tName
            end
        end
        effectA = effectA:gsub("|", "/"):gsub("~", "-")
        effectB = effectB:gsub("|", "/"):gsub("~", "-")
        name = name:gsub("|", "/"):gsub("~", "-")
        chosen = chosen:gsub("|", "/"):gsub("~", "-")
        print("WC_RES|" .. rType .. "|" .. typeName .. "|" .. name .. "|" .. targetKind .. "|" .. effectA .. "|" .. effectB .. "|" .. isPassed .. "|" .. winner .. "|" .. chosen .. "|" .. targets)
    end
end
if inSession then
    local props = wc:GetProposals()
    if props then
        for _, prop in ipairs(props) do
            local sid = prop.SenderID or -1
            local tid = prop.TargetID or -1
            local sName = sid >= 0 and Locale.Lookup(PlayerConfigurations[sid]:GetCivilizationShortDescription()) or "Unknown"
            local tName = tid >= 0 and Locale.Lookup(PlayerConfigurations[tid]:GetCivilizationShortDescription()) or "Unknown"
            local pType = prop.Type or 0
            local desc = prop.Description and Locale.Lookup(prop.Description) or ""
            desc = desc:gsub("|", "/"):gsub("~", "-")
            sName = sName:gsub("|", "/")
            tName = tName:gsub("|", "/")
            print("WC_PROP|" .. sid .. "|" .. sName .. "|" .. tid .. "|" .. tName .. "|" .. pType .. "|" .. desc)
        end
    end
end
print("{SENTINEL}")
"""


def parse_world_congress_response(lines: list[str]) -> WorldCongressStatus:
    """Parse WC_STATUS / WC_RES / WC_PROP lines into WorldCongressStatus."""
    raise_if_unsupported(lines)
    status = WorldCongressStatus(
        is_in_session=False,
        turns_until_next=-1,
        favor=0,
        max_votes=5,
        favor_costs=[],
        resolutions=[],
        proposals=[],
    )
    for line in lines:
        if line.startswith("WC_STATUS|"):
            parts = line.split("|")
            status.is_in_session = parts[1] == "true"
            status.turns_until_next = int(parts[2])
            status.favor = int(parts[3])
            status.max_votes = int(parts[4])
            if len(parts) > 5 and parts[5]:
                status.favor_costs = [int(x) for x in parts[5].split(",")]
        elif line.startswith("WC_RES|"):
            parts = line.split("|")
            targets = parts[10].split("~") if len(parts) > 10 and parts[10] else []
            status.resolutions.append(
                CongressResolution(
                    resolution_type=parts[2],
                    resolution_hash=int(parts[1]),
                    name=parts[3],
                    target_kind=parts[4],
                    effect_a=parts[5],
                    effect_b=parts[6],
                    possible_targets=targets,
                    is_passed=parts[7] == "1",
                    winner=int(parts[8]),
                    chosen_thing=parts[9],
                )
            )
        elif line.startswith("WC_PROP|"):
            parts = line.split("|")
            status.proposals.append(
                CongressProposal(
                    sender_id=int(parts[1]),
                    sender_name=parts[2],
                    target_id=int(parts[3]),
                    target_name=parts[4],
                    proposal_type=int(parts[5]),
                    description=parts[6] if len(parts) > 6 else "",
                )
            )
    return status


def build_congress_vote(
    resolution_hash: int, option: int, target_index: int, num_votes: int
) -> str:
    """Vote on a World Congress resolution (InGame context).

    option: 1=A, 2=B
    target_index: 0-based index into PossibleTargets
    num_votes: total votes to commit (A.votes + B.votes = this value, allocated to chosen option)
    """
    return f"""
{_require_feature("world_congress")}
local me = Game.GetLocalPlayer()
local kParams = {{}}
kParams[PlayerOperations.PARAM_RESOLUTION_TYPE] = {resolution_hash}
kParams[PlayerOperations.PARAM_WORLD_CONGRESS_VOTES] = {num_votes}
kParams[PlayerOperations.PARAM_RESOLUTION_OPTION] = {option}
kParams[PlayerOperations.PARAM_RESOLUTION_SELECTION] = {target_index}
UI.RequestPlayerOperation(me, PlayerOperations.WORLD_CONGRESS_RESOLUTION_VOTE, kParams)
print("OK:VOTED|res:{resolution_hash}|option:{option}|target:{target_index}|votes:{num_votes}")
print("{SENTINEL}")
"""


# The World Congress LuaContexts under /InGame, as declared in Gathering
# Storm's InGame.xml, each with the Lua that closes it the way the screen's
# own script does.  Results and proposals are stages of WorldCongressPopup,
# not contexts of their own.
#
# Hiding a context from outside skips the cleanup its own handler does, and
# that handler then no-ops because the context is no longer visible:
#   WorldCongressPopup         ClosePopup() pairs UIManager:DequeuePopup with
#                              Input.PopContext() for the InputContext.Popup
#                              that ShowPopup() pushed.
#   WorldCongressBetweenTurns  OnHide() releases the engine event reference
#                              taken on LocalPlayerTurnEnd before dequeuing.
#   WorldCongressIntro         OnClose() is DequeuePopup plus a LuaEvent that
#                              opens WorldCongressPopup.  It pushes no input
#                              context and holds no lock, so dequeue alone.
_CONGRESS_SCREEN_CLOSE: dict[str, str] = {
    "WorldCongressPopup": "LuaEvents.DiplomacyActionView_HideCongress()",
    "WorldCongressIntro": "UIManager:DequeuePopup(c)",
    "WorldCongressBetweenTurns": (
        "LuaEvents.WorldCongressPopup_HideWorldCongressBetweenTurns()"
    ),
}

WORLD_CONGRESS_CONTEXTS: tuple[str, ...] = tuple(_CONGRESS_SCREEN_CLOSE)


def congress_screens_close_lua(counter: str = "hidden", report: bool = False) -> str:
    """Lua fragment closing every visible World Congress screen (InGame context).

    Counts the screens closed into the local `counter`.  With `report`, also
    prints DISMISSED|<context> for each one.

    A screen still showing after its own close path ran is dequeued and
    hidden directly, so the outcome does not depend on that path.
    """
    parts = [f"local {counter} = 0; "]
    for name, close in _CONGRESS_SCREEN_CLOSE.items():
        announce = f'print("DISMISSED|{name}"); ' if report else ""
        parts.append(
            f'do local c = ContextPtr:LookUpControl("/InGame/{name}"); '
            "if c and not c:IsHidden() then "
            f"pcall(function() {close} end); "
            "if not c:IsHidden() then "
            "pcall(function() UIManager:DequeuePopup(c) end); "
            "c:SetHide(true) "
            "end; "
            f"{counter} = {counter} + 1; "
            f"{announce}"
            "end end; "
        )
    return "".join(parts)


def build_world_congress_dismiss(only_type: str | None = None) -> str:
    """Clear World Congress end-turn blockers (InGame context).

    Replicates the game UI's "continue/pass" button: mark the congress as
    looked-at, dismiss the blocking notifications, and hide every congress
    screen.

    Args:
        only_type: Dismiss just this blocking type (e.g.
            ENDTURN_BLOCKING_WORLD_CONGRESS_LOOK). None dismisses every
            WORLD_CONGRESS blocker.

    Prints: WC_DISMISSED|<notifications dismissed>|<screens hidden>
    """
    if only_type:
        match = (
            f"if bt and bt == EndTurnBlockingTypes.{only_type} then "
            "  NotificationManager.Dismiss(me, nid); dismissed = dismissed + 1 "
            "end "
        )
    else:
        match = (
            "if bt and bt ~= 0 then "
            "  for k, v in pairs(EndTurnBlockingTypes) do "
            '    if v == bt and k:find("WORLD_CONGRESS") then '
            "      NotificationManager.Dismiss(me, nid); "
            "      dismissed = dismissed + 1; "
            "      break "
            "    end "
            "  end "
            "end "
        )
    return (
        "local me = Game.GetLocalPlayer(); "
        "pcall(function() UI.RequestPlayerOperation("
        "me, PlayerOperations.WORLD_CONGRESS_LOOKED_AT_AVAILABLE, {}) end); "
        "local dismissed = 0; "
        "local list = NotificationManager.GetList(me); "
        "if list then "
        "  for _, nid in ipairs(list) do "
        "    pcall(function() "
        "      local e = NotificationManager.Find(me, nid); "
        "      if e and not e:IsDismissed() then "
        "        local bt = e:GetEndTurnBlocking(); "
        f"        {match}"
        "      end "
        "    end) "
        "  end "
        "end; "
        + congress_screens_close_lua()
        + 'print("WC_DISMISSED|" .. dismissed .. "|" .. hidden); '
        f'print("{SENTINEL}")'
    )


def parse_world_congress_dismiss(lines: list[str]) -> tuple[int, int]:
    """Parse build_world_congress_dismiss output -> (dismissed, hidden)."""
    for line in lines:
        if line.startswith("WC_DISMISSED|"):
            parts = line.split("|")
            if len(parts) >= 3:
                try:
                    return int(parts[1]), int(parts[2])
                except ValueError:
                    return (0, 0)
    return (0, 0)


def build_congress_submit() -> str:
    """Submit all World Congress votes and resume turn processing (InGame context).

    Mirrors WorldCongressPopup.lua OnAccept(): submit votes then ACTION_ENDTURN
    to resume turn-segment processing after the WC stage.
    """
    return (
        _require_feature("world_congress")
        + " local me = Game.GetLocalPlayer(); "
        + congress_screens_close_lua()
        + "UI.RequestPlayerOperation(me, PlayerOperations.WORLD_CONGRESS_SUBMIT_TURN, {}); "
        # Sent before the session opens, the submit is not this session's.
        "pcall(function() local wc = Game.GetWorldCongress(); "
        f"if wc and wc:IsInSession() and {_VOTING_STAGE} "
        f"then {_MARK_SUBMITTED} end end); "
        "UI.RequestAction(ActionTypes.ACTION_ENDTURN); "
        'print("OK:CONGRESS_SUBMITTED"); '
        f'print("{SENTINEL}")'
    )


def build_register_wc_voter(votes: list[dict] | None = None) -> str:
    """Register a one-shot Events.WorldCongressStage1 handler (InGame context).

    The handler fires during WC turn-segment processing (inside ACTION_ENDTURN),
    casts votes using the player's diplomatic favor, and submits.

    Args:
        votes: Optional list of agent preferences, each dict with keys:
            hash (int) — resolution type hash
            option (int) — 1 for A, 2 for B
            target (int) — player ID for PlayerType resolutions, or raw value
                           for non-player targets. The handler resolves this
                           to the correct 0-based index at runtime.
            votes (int) — max votes to allocate
            If None, handler uses default strategy: spread favor evenly,
            option A, target 0.
    """
    # Build the Lua table literal for agent vote preferences
    if votes:
        entries = []
        if not isinstance(votes, list):
            raise ValueError("votes must be a JSON list of objects")
        for v in votes:
            if not isinstance(v, dict):
                raise ValueError(f"Invalid vote entry {v!r}: expected an object")
            # These come from agent-supplied JSON, so the tool schema has not
            # checked their types — coerce before they reach Lua.
            h = lua_int(v.get("hash", v.get("resolution_hash", 0)), "hash")
            o = lua_int(v.get("option", 1), "option")
            t = lua_int(v.get("target", v.get("target_index", 0)), "target")
            n = lua_int(v.get("votes", v.get("num_votes", 5)), "votes")
            entries.append(f'["{h}"] = {{o={o}, t={t}, v={n}}}')
        prefs_lua = "{" + ", ".join(entries) + "}"
    else:
        prefs_lua = "nil"

    return f"""
{_require_feature("world_congress")}
-- Clean up any stale handler
if __civmcp_wc_handler then
    pcall(function() Events.WorldCongressStage1.Remove(__civmcp_wc_handler) end)
    __civmcp_wc_handler = nil
end

__civmcp_wc_votes = {prefs_lua}

local function handler()
    local me = Game.GetLocalPlayer()
    local wc = Game.GetWorldCongress()
    if not wc or not wc:IsInSession() then return end

    local favor = Players[me]:GetFavor()
    local costs = wc:GetVotesandFavorCost()
    local maxV = costs.MaxVotes or 5
    local ress = wc:GetResolutions()
    if not ress or #ress == 0 then
        UI.RequestPlayerOperation(me, PlayerOperations.WORLD_CONGRESS_SUBMIT_TURN, {{}})
        {_MARK_SUBMITTED}
        __civmcp_wc_votes = nil
        pcall(function() Events.WorldCongressStage1.Remove(__civmcp_wc_handler) end)
        __civmcp_wc_handler = nil
        return
    end

    local prefs = __civmcp_wc_votes
    local nRes = #ress

    for ri, res in ipairs(ress) do
        local rHash = res.Type
        local pref = prefs and prefs[tostring(rHash)]
        local option = pref and pref.o or 1
        local maxWanted = pref and pref.v or maxV

        -- Resolve target: pref.t is a player ID (for PlayerType) or raw value
        -- Find the matching 0-based index in PossibleTargets
        local targetIdx = 0
        if pref and pref.t and res.PossibleTargets then
            local isPlayerType = (res.TargetType == "PlayerType")
            for ti, tgt in ipairs(res.PossibleTargets) do
                if isPlayerType then
                    if tonumber(tgt) == pref.t then targetIdx = ti - 1 end
                else
                    if tostring(tgt) == tostring(pref.t) then targetIdx = ti - 1 end
                end
            end
        end

        local votesForThis = 1
        local costForThis = 0

        -- costs[i] is CUMULATIVE cost for (i+1) total votes
        -- So for v total votes, total cost = costs[v-1]
        if prefs then
            for v = 2, math.min(maxWanted, maxV) do
                local totalCost = costs[v - 1] or 99999
                if totalCost <= favor then
                    costForThis = totalCost
                    votesForThis = v
                else break end
            end
        else
            local resLeft = nRes - ri
            local budgetPerRes = math.floor(favor / (resLeft + 1))
            for v = 2, maxV do
                local totalCost = costs[v - 1] or 99999
                if totalCost <= budgetPerRes then
                    costForThis = totalCost
                    votesForThis = v
                else break end
            end
        end

        favor = favor - costForThis

        local kParams = {{}}
        kParams[PlayerOperations.PARAM_RESOLUTION_TYPE] = rHash
        kParams[PlayerOperations.PARAM_WORLD_CONGRESS_VOTES] = votesForThis
        kParams[PlayerOperations.PARAM_RESOLUTION_OPTION] = option
        kParams[PlayerOperations.PARAM_RESOLUTION_SELECTION] = targetIdx
        UI.RequestPlayerOperation(me, PlayerOperations.WORLD_CONGRESS_RESOLUTION_VOTE, kParams)
    end

    UI.RequestPlayerOperation(me, PlayerOperations.WORLD_CONGRESS_SUBMIT_TURN, {{}})
    {_MARK_SUBMITTED}

    __civmcp_wc_votes = nil
    pcall(function() Events.WorldCongressStage1.Remove(__civmcp_wc_handler) end)
    __civmcp_wc_handler = nil
end

-- WorldCongressStage1 has already fired for a session in its voting stage,
-- so a handler registered now would sit until the next congress.  Cast now.
local voting, submitted = false, false
pcall(function()
    local wc = Game.GetWorldCongress()
    voting = (wc and wc:IsInSession() and {_VOTING_STAGE}
        and Players[Game.GetLocalPlayer()]:IsTurnActive()) and true or false
    submitted = __civmcp_wc_submitted_turn == Game.GetCurrentGameTurn()
end)
if voting and submitted then
    __civmcp_wc_votes = nil
    print("ERR:WC_ALREADY_SUBMITTED|Votes for this session were already submitted. Call end_turn().")
elseif voting then
    __civmcp_wc_handler = handler
    local ok, err = pcall(handler)
    if ok and __civmcp_wc_handler == nil then
        print("OK:WC_VOTES_CAST|World Congress is already in session: votes cast and submitted now. Call end_turn().")
    else
        __civmcp_wc_handler = nil
        __civmcp_wc_votes = nil
        {_MARK_CAST_FAILED}
        print("ERR:WC_VOTE_FAILED|" .. tostring(err or "session did not accept the votes"))
    end
else
    __civmcp_wc_handler = handler
    Events.WorldCongressStage1.Add(handler)
    print("OK:WC_VOTER_REGISTERED")
end
print("{SENTINEL}")
"""


def build_congress_votes_handled_query() -> str:
    """Report whether the agent's votes are queued or already in (InGame context).

    Votes submitted on this game turn count: queue_wc_votes votes directly
    on a session already in its voting stage and leaves no handler behind.

    Prints: HANDLER_SET or NO_HANDLER
    """
    return (
        "print((__civmcp_wc_handler "
        "or __civmcp_wc_submitted_turn == Game.GetCurrentGameTurn()) "
        'and "HANDLER_SET" or "NO_HANDLER"); '
        f'print("{SENTINEL}")'
    )


def build_congress_vote_owed_query() -> str:
    """Report whether the game is waiting on the local player's vote (InGame context).

    Read-only.  Mirrors how Gathering Storm's own UI decides the player still
    has to vote, using only what is readable from outside WorldCongressPopup:

      voting stage    Game.GetCurrentTurnSegment() is TURNSEG_WORLDCONGRESS_1
                      (CheckShouldOpen), the congress is in session, and the
                      local player's turn in that segment is still active.
                      OnAccept() ends it with SUBMIT_TURN + ACTION_ENDTURN.
      still blocking  the "Resume Congress" end-turn blocker is undismissed.
      has choices     GetResolutions(me) has a number-keyed entry
                      (PopulateResolutions / HasChoices).  With none the
                      popup submits by itself in SetPhase().
      not submitted   no submit was sent from this server on this game turn.

    Prints: WC_VOTE|OWED|<resolutions> when every one of those holds,
            WC_VOTE|CLEAR|<which one did not>, or
            WC_VOTE|UNKNOWN|<why the state could not be read>
    """
    return f"""
local function probe()
    local me = Game.GetLocalPlayer()
    if not me or me < 0 then return "UNKNOWN|no local player" end
    local wc = Game.GetWorldCongress()
    if not wc then return "UNKNOWN|no world congress" end
    if not ({_VOTING_STAGE}) then return "CLEAR|not in the voting stage" end
    if not wc:IsInSession() then return "CLEAR|not in session" end
    if not Players[me]:IsTurnActive() then return "CLEAR|turn not active" end
    local turn = Game.GetCurrentGameTurn()
    if __civmcp_wc_submitted_turn == turn then return "CLEAR|votes submitted" end
    if __civmcp_wc_cast_failed_turn == turn then return "UNKNOWN|vote cast failed" end
    local session = EndTurnBlockingTypes.ENDTURN_BLOCKING_WORLD_CONGRESS_SESSION
    if not session then return "UNKNOWN|no session blocker type" end
    local blocking = false
    for _, nid in ipairs(NotificationManager.GetList(me) or {{}}) do
        local e = NotificationManager.Find(me, nid)
        if e and not e:IsDismissed() and e:GetEndTurnBlocking() == session then
            blocking = true
        end
    end
    if not blocking then return "CLEAR|no session blocker" end
    local n = 0
    for i in pairs(wc:GetResolutions(me)) do
        if type(i) == "number" then n = n + 1 end
    end
    if n == 0 then return "CLEAR|no resolutions" end
    return "OWED|" .. n
end
local ok, res = pcall(probe)
print("WC_VOTE|" .. (ok and res or "UNKNOWN|probe failed"))
print("{SENTINEL}")
"""


def parse_congress_vote_owed(lines: list[str]) -> tuple[str, str]:
    """Parse build_congress_vote_owed_query output -> (state, detail).

    state is "OWED", "CLEAR" or "UNKNOWN".  Anything that is not a
    well-formed OWED or CLEAR line is UNKNOWN, so a caller that refuses only
    on OWED lets an unreadable state through.
    """
    for line in lines:
        if not line.startswith("WC_VOTE|"):
            continue
        parts = line.split("|", 2)
        if len(parts) < 3:
            return "UNKNOWN", "malformed status"
        state, detail = parts[1], parts[2]
        if state == "CLEAR":
            return state, detail
        if state == "OWED" and detail.isdigit() and int(detail) > 0:
            return state, detail
        if state == "UNKNOWN":
            return state, detail
        return "UNKNOWN", "malformed status"
    return "UNKNOWN", "no status"
