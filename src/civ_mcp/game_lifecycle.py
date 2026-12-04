"""Game lifecycle — popup dismissal, save/load, raw Lua execution."""

from __future__ import annotations

import logging
import sys
from collections.abc import Mapping

from civ_mcp import lua as lq
from civ_mcp.connection import GameConnection
from civ_mcp.settings import env_flag, prune_old_saves_enabled

log = logging.getLogger(__name__)


async def advance_world_congress(conn: GameConnection) -> str:
    """Clear a stuck World Congress session so end_turn can proceed.

    end_turn deliberately refuses to auto-resolve
    ENDTURN_BLOCKING_WORLD_CONGRESS_SESSION so the agent votes first
    (get_world_congress + queue_wc_votes).  Once votes are submitted the
    session can still block: this is the "continue congress" button —
    LOOKED_AT_AVAILABLE + dismiss every WORLD_CONGRESS end-turn blocker +
    hide every congress screen.

    Distinct from dismiss_popup, which hides the same screens but does not
    dismiss the blocking notifications or mark the congress looked-at, so it
    cannot release a session blocker on its own.

    Call this after queue_wc_votes when end_turn reports
    "Blocker: World Congress Session".

    A human cannot leave the session without voting, so nothing is dismissed
    while the game is still waiting on the local player's vote.  Only that
    positive report refuses: a state that cannot be read falls through to the
    dismissal, since refusing on it would bring back the wedge this exists
    to clear.
    """
    try:
        state, detail = lq.parse_congress_vote_owed(
            await conn.execute_write(lq.build_congress_vote_owed_query())
        )
    except Exception as e:
        state, detail = "UNKNOWN", str(e)
    if state == "OWED":
        return (
            f"Cannot advance World Congress: the session is waiting for your "
            f"vote on {detail} resolution(s) and no votes have been submitted. "
            "Nothing was dismissed. Call get_world_congress() to review them, "
            "then queue_wc_votes(...) to cast and submit your votes, "
            "then end_turn()."
        )
    if state == "UNKNOWN":
        log.info("World Congress vote state unreadable (%s) — advancing", detail)

    try:
        lines = await conn.execute_write(lq.build_world_congress_dismiss())
    except Exception as e:
        log.debug("advance_world_congress failed: %s", e)
        return f"Error: could not advance World Congress ({e})"

    if not any(line.startswith("WC_DISMISSED|") for line in lines):
        return "World Congress advance ran but returned no status — retry end_turn()."

    dismissed, hidden = lq.parse_world_congress_dismiss(lines)
    if dismissed == 0 and hidden == 0:
        return (
            "No World Congress blocker found — nothing to advance. "
            "If end_turn is still blocked, call get_notifications() "
            "to see the actual blocker."
        )
    return (
        f"World Congress advanced: dismissed {dismissed} blocking "
        f"notification(s), hid {hidden} congress screen(s). "
        "Call end_turn() again."
    )


async def dismiss_popup(conn: GameConnection) -> str:
    """Dismiss any blocking popup or UI overlay in the game.

    Three-phase approach:
    1. Single batched InGame call that checks all known popup/overlay names
       and closes diplomacy screens (fast — one TCP roundtrip).
    2. Only if Phase 1 found nothing: scan individual Lua states for
       ExclusivePopupManager popups (disaster, wonder, era screens) that
       need Close() in their own state to release the engine event lock.
    3. Safety net: always fire ExclusivePopupManager Close LuaEvents to
       ensure BulkHide counters are decremented even if Phase 1 caught
       the popup by name (SetHide) without proper cleanup.
    """
    dismissed = []

    # Phase 1: Single batched InGame call — handles most cases in one roundtrip.
    # Covers: diplomacy screens, generic popups, world congress, boosts, etc.
    # NOTE: ExclusivePopupManager popups (NaturalDisaster, NaturalWonder,
    # WonderBuilt, EraComplete, RockBand, ProjectBuilt) are handled ONLY in
    # Phase 2 via Close() in their own Lua state.  Phase 1's SetHide() breaks
    # Phase 2's IsHidden check without releasing the PopupManager lock.
    popup_names = [
        "InGamePopup",
        "GenericPopup",
        "PopupDialog",
        "BoostUnlockedPopup",
        "GreatWorkShowcase",
    ]
    checks = []
    for name in popup_names:
        checks.append(
            f'do local c = ContextPtr:LookUpControl("/InGame/{name}") '
            f"if c and not c:IsHidden() then "
            f"  pcall(function() UIManager:DequeuePopup(c) end) "
            f"  pcall(function() Input.PopContext() end) "
            f"  c:SetHide(true) "
            f'  print("DISMISSED|{name}") '
            f"end end"
        )
    # World Congress screens close through their own handlers rather than the
    # generic dequeue + PopContext above: only WorldCongressPopup pushes an
    # input context, and WorldCongressBetweenTurns holds an engine event lock.
    checks.append("do " + lq.congress_screens_close_lua(report=True) + "end")
    # LeaderScene 3D model: SetHide does NOT clear the C++ 3D viewport.
    # Must fire Events.HideLeaderScreen() to unload the 3D leader model.
    checks.append(
        'do local ls = ContextPtr:LookUpControl("/InGame/LeaderScene") '
        "if ls and not ls:IsHidden() then "
        "  pcall(function() Events.HideLeaderScreen() end) "
        "  ls:SetHide(true) "
        '  print("DISMISSED|LeaderScene") '
        "end end"
    )
    # Diplomacy screens: report only, do NOT close sessions.
    # Force-closing sessions via DiplomacyManager.CloseSession() bypasses
    # the C++ engine's session lifecycle callbacks, leaving the AI diplomacy
    # subsystem in an inconsistent state that causes turn processing hangs
    # (confirmed across Games 1-5).  Use respond_to_diplomacy() instead.
    checks.append(
        'do local dv = ContextPtr:LookUpControl("/InGame/DiplomacyActionView") '
        "if dv and not dv:IsHidden() then "
        '  print("PENDING|DiplomacyActionView") '
        "end end"
    )
    # NOTE: DiplomacyDealView is NOT dismissed here — it represents an
    # incoming trade deal offer that the agent must accept/reject via
    # get_pending_trades + respond_to_trade.  Dismissing it silently kills
    # the offer (e.g. incoming delegations from other civs).
    checks.append(
        'do local ddv = ContextPtr:LookUpControl("/InGame/DiplomacyDealView") '
        "if ddv and not ddv:IsHidden() then "
        '  print("PENDING|DiplomacyDealView") '
        "end end"
    )
    # Camera reset for cinematic mode
    checks.append(
        "local mode = UI.GetInterfaceMode() "
        "if mode == InterfaceModeTypes.CINEMATIC then "
        '  pcall(function() UI.ClearTemporaryPlotVisibility("NaturalDisaster") end) '
        '  pcall(function() UI.ClearTemporaryPlotVisibility("NaturalWonder") end) '
        "  pcall(function() Events.StopAllCameraAnimations() end) "
        "  pcall(function() UILens.RestoreActiveLens() end) "
        "  UI.SetInterfaceMode(InterfaceModeTypes.SELECTION) "
        '  print("DISMISSED|cinematic_camera") '
        "end"
    )
    pending_deal = False
    pending_diplomacy = False
    try:
        lua = " ".join(checks) + f' print("{lq.SENTINEL}")'
        lines = await conn.execute_write(lua)
        for line in lines:
            if line.startswith("DISMISSED|"):
                dismissed.append(line.split("|", 1)[1])
            elif line.startswith("PENDING|"):
                if "DiplomacyDealView" in line:
                    pending_deal = True
                elif "DiplomacyActionView" in line:
                    pending_diplomacy = True
    except Exception as e:
        log.debug("Phase 1 dismiss failed: %s", e)

    # Pre-check: single InGame call to detect visible ExclusivePopupManager
    # popups.  Phase 2 scans ~30 Lua states individually (~450ms each = ~13.5s)
    # to find these.  This pre-check costs one round-trip (~500ms) and skips
    # Phase 2+3 entirely when no ExclusivePopups are active (>99% of calls).
    exclusive_popup_names = [
        "TechCivicCompletedPopup",
        "NaturalWonderPopup",
        "NaturalDisasterPopup",
        "WonderBuiltPopup",
        "EraCompletePopup",
        "HistoricMoments",
        "MomentPopup",
        "ProjectBuiltPopup",
        "RockBandPopup",
        "RockBandMoviePopup",
    ]
    any_exclusive_visible = False
    try:
        precheck_lua = (
            " ".join(
                f'do local c = ContextPtr:LookUpControl("/InGame/{n}") '
                f'if c and not c:IsHidden() then print("EXCL_VISIBLE") end end'
                for n in exclusive_popup_names
            )
            + f' print("{lq.SENTINEL}")'
        )
        precheck_lines = await conn.execute_write(precheck_lua)
        any_exclusive_visible = any("EXCL_VISIBLE" in l for l in precheck_lines)
    except Exception as e:
        log.debug("ExclusivePopup pre-check failed (will run Phase 2): %s", e)
        any_exclusive_visible = True  # fail-open: scan if pre-check errors

    if any_exclusive_visible:
        log.info("ExclusivePopup visible — running Phase 2 state scan")

        # Phase 2: Close ExclusivePopupManager popups in their own Lua states.
        # These need Close() in their OWN state to release the engine lock —
        # Phase 1's SetHide() does NOT release this lock.
        popup_keywords = ("Popup", "Wonder", "Moment", "Era", "Disaster")
        popup_states = {
            idx: n
            for idx, n in conn.lua_states.items()
            if any(kw in n for kw in popup_keywords)
        }
        log.debug("Phase 2 popup states: %s", popup_states)
        for state_idx, name in popup_states.items():
            # Loop to drain the ExclusivePopupManager's engine queue —
            # each Close() pops the next event, so we keep closing until
            # the popup stays hidden (max 20 to avoid infinite loops).
            for _drain in range(20):
                try:
                    lines = await conn.execute_in_state(
                        state_idx,
                        "pcall(function() if m_kQueuedPopups then m_kQueuedPopups = {} end end); "
                        "if not ContextPtr:IsHidden() then "
                        "  local ok = pcall(Close); "
                        "  if not ok then pcall(OnClose) end; "
                        '  print("DISMISSED") '
                        "end; "
                        'print("---END---")',
                    )
                    if any("DISMISSED" in l for l in lines):
                        dismissed.append(name)
                    else:
                        break  # popup stayed hidden, queue drained
                except Exception as e:
                    log.debug(
                        "Popup check failed for %s (state %d): %s",
                        name,
                        state_idx,
                        e,
                    )
                    break

        # Phase 3: Fallback — if InGame still sees visible ExclusivePopups,
        # probe state indexes to find and close them.  Handles cases where
        # lua_states from the handshake is incomplete (truncated LSQ).
        try:
            check_lua = (
                " ".join(
                    f'do local c = ContextPtr:LookUpControl("/InGame/{n}") '
                    f'if c and not c:IsHidden() then print("STILL_VISIBLE|{n}") end end'
                    for n in exclusive_popup_names
                )
                + f' print("{lq.SENTINEL}")'
            )
            still_visible = await conn.execute_write(check_lua)
            remaining = [
                l.split("|", 1)[1]
                for l in still_visible
                if l.startswith("STILL_VISIBLE|")
            ]
            if remaining:
                log.info(
                    "Phase 3: ExclusivePopups still visible after Phase 2: %s "
                    "(probing state indexes...)",
                    remaining,
                )
                for probe_idx in range(50, 200):
                    if probe_idx in popup_states:
                        continue
                    if not remaining:
                        break
                    try:
                        probe_lines = await conn.execute_in_state(
                            probe_idx,
                            'print(ContextPtr:GetID()); print("---END---")',
                            timeout=1.0,
                        )
                        state_name = probe_lines[0] if probe_lines else ""
                        if state_name not in remaining:
                            continue
                        close_lines = await conn.execute_in_state(
                            probe_idx,
                            "pcall(function() if m_kQueuedPopups then m_kQueuedPopups = {} end end); "
                            "local ok = pcall(Close); "
                            "if not ok then pcall(OnClose) end; "
                            "ContextPtr:SetHide(true); "
                            'print("DISMISSED"); '
                            'print("---END---")',
                            timeout=2.0,
                        )
                        if any("DISMISSED" in l for l in close_lines):
                            dismissed.append(f"{state_name} (probed state {probe_idx})")
                            remaining.remove(state_name)
                            conn.lua_states[probe_idx] = state_name
                            log.info(
                                "Phase 3: Dismissed %s at state %d",
                                state_name,
                                probe_idx,
                            )
                    except Exception:
                        pass
        except Exception as e:
            log.debug("Phase 3 probe failed: %s", e)

    # Final phase: dismiss Windows-level crash dialogs (Firaxis Crash
    # Reporter, Unhandled Exception).  These are Win32 dialogs that appear
    # on top of the game after EXCEPTION_ACCESS_VIOLATION crashes — the
    # game keeps running but Lua calls return degraded data until dismissed.
    from . import game_launcher

    crash_dismissed = await game_launcher.dismiss_crash_dialogs()
    dismissed.extend(crash_dismissed)

    if dismissed:
        msg = f"Dismissed: {', '.join(dismissed)}"
        if pending_diplomacy:
            msg += ". Also: diplomacy session active — use respond_to_diplomacy."
        if pending_deal:
            msg += " (incoming trade deal pending — use get_pending_trades)"
        return msg
    if pending_diplomacy:
        return "Diplomacy session active — use respond_to_diplomacy to handle it."
    if pending_deal:
        return "No popups to dismiss (incoming trade deal pending — use get_pending_trades)."
    return "No popups to dismiss."


# ------------------------------------------------------------------
# Save / Load
# ------------------------------------------------------------------


# Saves this server process has asked the game to write: normalised name ->
# time of the first request. Cleanup only treats a 0_MCP_* file as its own
# if it is listed here and has been modified since, so a same-named save
# left by an earlier run that we failed to overwrite is not ours.
_saves_requested: dict[str, float] = {}
_MTIME_SLACK_SECONDS = 2.0  # some filesystems keep coarse timestamps


def _written_by_this_process(path: str) -> bool:
    import os

    name = os.path.splitext(os.path.basename(path))[0]
    requested = _saves_requested.get(os.path.normcase(name))
    if requested is None:
        return False
    try:
        return os.path.getmtime(path) >= requested - _MTIME_SLACK_SECONDS
    except OSError:
        return False


async def save_game(conn: GameConnection, name: str) -> str:
    """Create a named save. Used for MCP per-turn autosaves."""
    import os
    import time

    _saves_requested.setdefault(os.path.normcase(name), time.time())
    lines = await conn.execute_write(
        f"local gf = {{}}; "
        f"gf.Name = {lq.lua_str(name)}; "
        f"gf.Location = SaveLocations.LOCAL_STORAGE; "
        f"gf.Type = SaveTypes.SINGLE_PLAYER; "
        f"gf.IsAutosave = false; "
        f"gf.IsQuicksave = false; "
        f"Network.SaveGame(gf); "
        f"print({lq.lua_str('OK|' + name)}); "
        f'print("{lq.SENTINEL}")'
    )
    if any("OK|" in l for l in lines):
        return f"Saved: {name}"
    return f"Save may have failed: {' '.join(lines)}"


def cleanup_old_autosaves(keep: int = 5) -> None:
    """Delete MCP autosaves older than the most recent `keep` saves.

    Only saves written by this server process are counted and deleted, so
    0_MCP_* saves left by earlier runs are never touched. With
    CIV_MCP_PRUNE_OLD_SAVES=1 every 0_MCP_* save in the directory is in
    scope instead (the benchmark harness sets this to keep disk use flat).
    """
    import glob
    import os

    from .game_launcher import SINGLE_SAVE_DIR

    pattern = os.path.join(SINGLE_SAVE_DIR, "0_MCP_*.Civ6Save")
    saves = glob.glob(pattern)
    if not prune_old_saves_enabled():
        saves = [s for s in saves if _written_by_this_process(s)]
    if len(saves) <= keep:
        return
    saves.sort(key=os.path.getmtime, reverse=True)
    for old in saves[keep:]:
        try:
            os.remove(old)
            log.debug("Deleted old MCP autosave: %s", old)
        except OSError as e:
            log.debug("Failed to delete %s: %s", old, e)


def clear_mcp_autosaves() -> int | None:
    """Delete every 0_MCP_* save, whichever run wrote it. Returns the count.

    Used by benchmark auto-boot so the main menu's "Continue Game" cannot
    resume a previous run. Does nothing and returns None unless
    CIV_MCP_PRUNE_OLD_SAVES=1.
    """
    import glob
    import os

    from .game_launcher import SINGLE_SAVE_DIR

    if not prune_old_saves_enabled():
        return None
    stale = glob.glob(os.path.join(SINGLE_SAVE_DIR, "0_MCP_*.Civ6Save"))
    for f in stale:
        try:
            os.remove(f)
        except OSError:
            pass
    return len(stale)


async def list_saves(conn: GameConnection) -> str:
    """List available saves (normal + autosave).

    Uses filesystem scan (reliable — finds all save types including
    autosaves and quicksaves). Falls back to Lua query if filesystem
    scan finds nothing.
    """
    result = _list_saves_filesystem()
    if "No saves found" not in result:
        return result

    # Fallback: Lua-based query (may miss autosaves/quicksaves)
    lua_result = await _list_saves_lua(conn)
    if lua_result is not None:
        return lua_result
    return result


async def _list_saves_lua(conn: GameConnection) -> str | None:
    """Try Lua-based save enumeration. Returns None on failure."""
    try:
        await conn.execute_write(
            f"if not ExposedMembers then ExposedMembers = {{}} end; "
            f"ExposedMembers.MCPSaveList = nil; "
            f"ExposedMembers.MCPSaveQueryDone = false; "
            f"local function OnResults(fileList, qid) "
            f"  ExposedMembers.MCPSaveList = fileList; "
            f"  ExposedMembers.MCPSaveQueryDone = true; "
            f"  UI.CloseFileListQuery(qid); "
            f"  LuaEvents.FileListQueryResults.Remove(OnResults); "
            f"end; "
            f"LuaEvents.FileListQueryResults.Add(OnResults); "
            f"local opts = SaveLocationOptions.NORMAL + SaveLocationOptions.AUTOSAVE + SaveLocationOptions.QUICKSAVE + SaveLocationOptions.LOAD_METADATA; "
            f"UI.QuerySaveGameList(SaveLocations.LOCAL_STORAGE, SaveTypes.SINGLE_PLAYER, opts); "
            f'print("QUERY_SENT"); '
            f'print("{lq.SENTINEL}")'
        )

        import asyncio

        for _ in range(20):
            await asyncio.sleep(0.25)
            check_lines = await conn.execute_write(
                f"if ExposedMembers.MCPSaveQueryDone then "
                f"  local fl = ExposedMembers.MCPSaveList; "
                f"  if fl and #fl > 0 then "
                f'    print("COUNT|" .. #fl); '
                f"    for i, s in ipairs(fl) do "
                f'      if i <= 20 then print("SAVE|" .. i .. "|" .. tostring(s.Name)) end '
                f"    end "
                f'  else print("EMPTY") end '
                f'else print("PENDING") end; '
                f'print("{lq.SENTINEL}")'
            )
            if any(l.startswith("COUNT|") or l == "EMPTY" for l in check_lines):
                results = [l for l in check_lines if l.startswith("SAVE|")]
                if not results:
                    return None  # empty — fall through to filesystem
                lines_out = ["Available saves (use load_save with the index number):"]
                for r in results:
                    parts = r.split("|", 2)
                    idx = parts[1]
                    name = parts[2] if len(parts) > 2 else "?"
                    lines_out.append(f"  {idx}. {name}")
                return "\n".join(lines_out)
    except Exception:
        pass
    return None  # timed out or error — fall through to filesystem


def _list_saves_filesystem() -> str:
    """Scan the save directory on disk (always works)."""
    import glob
    import os

    from .game_launcher import SAVE_DIR

    save_base = os.path.dirname(SAVE_DIR)  # .../Saves/Single
    all_saves: list[tuple[float, str]] = []

    # Autosaves
    for f in glob.glob(os.path.join(SAVE_DIR, "*.Civ6Save")):
        all_saves.append((os.path.getmtime(f), os.path.basename(f)))

    # Normal saves (parent directory)
    for f in glob.glob(os.path.join(save_base, "*.Civ6Save")):
        all_saves.append((os.path.getmtime(f), os.path.basename(f)))

    all_saves.sort(reverse=True)  # newest first
    if not all_saves:
        return "No saves found on filesystem."

    lines = ["Available saves (filesystem scan, sorted by date):"]
    for i, (_mtime, name) in enumerate(all_saves[:25], 1):
        lines.append(f"  {i}. {name.replace('.Civ6Save', '')}")
    return "\n".join(lines)


async def load_save(conn: GameConnection, save_index: int) -> str:
    """Load a save by index from the most recent list_saves() query.

    The game will reload — the FireTuner connection stays alive but
    all Lua state is wiped. Wait a few seconds after calling this.
    """
    lines = await conn.execute_write(
        f"if not ExposedMembers or not ExposedMembers.MCPSaveList then "
        f'  print("ERR:NO_SAVE_LIST"); print("{lq.SENTINEL}"); return '
        f"end; "
        f"local fl = ExposedMembers.MCPSaveList; "
        f"local idx = {lq.lua_int(save_index, 'save_index')}; "
        f"if idx < 1 or idx > #fl then "
        f'  print("ERR:INDEX_OUT_OF_RANGE|" .. #fl); print("{lq.SENTINEL}"); return '
        f"end; "
        f"local save = fl[idx]; "
        f'print("LOADING|" .. tostring(save.Name)); '
        f'print("{lq.SENTINEL}"); '
        f"Network.LeaveGame(); "
        f"Network.LoadGame(save, ServerType.SERVER_TYPE_NONE)"
    )
    for line in lines:
        if line.startswith("ERR:NO_SAVE_LIST"):
            return "Error: No save list cached. Call list_saves() first."
        if line.startswith("ERR:INDEX_OUT_OF_RANGE"):
            count = line.split("|")[1] if "|" in line else "?"
            return f"Error: Index {save_index} out of range (1-{count}). Call list_saves() to see available saves."
        if line.startswith("LOADING|"):
            name = line.split("|", 1)[1]
            return f"Loading save: {name}. Game will reload — wait ~10 seconds then call get_game_overview to verify."
    return "Load command sent. Wait for game to reload."


def lua_load_enabled(
    platform: str | None = None, environ: Mapping[str, str] | None = None
) -> bool:
    """Whether load_game_save() may try Network.LoadGame before menu navigation.

    Always true on Windows and macOS. On Linux it is true unless
    CIV_MCP_LINUX_SKIP_LUA_LOAD is set, which restores the behaviour of going
    straight to OCR menu navigation (see load_game_save for why).
    """
    platform = sys.platform if platform is None else platform
    return not (
        platform == "linux" and env_flag("CIV_MCP_LINUX_SKIP_LUA_LOAD", environ)
    )


def _load_marker_alive(lines: list[str]) -> bool:
    """True if the Lua state that requested the load is still answering.

    ``lines`` is the read-back of the marker the load callback sets. Seeing
    it again means the game never left the session it was asked to leave.
    """
    return "MARKER|FOUND" in lines


async def _lua_load_left_session(
    conn: GameConnection, polls: int = 12, interval: float = 0.5
) -> bool:
    """After a load request, did the game leave the current session?

    Returns False only if the requesting Lua state kept answering for the
    whole window (LeaveGame/LoadGame did nothing at all). An error, a timeout
    or a fresh Lua state all count as having left. This cannot tell a load in
    progress from a game that dropped to the main menu without loading: both
    simply have no InGame state.
    """
    import asyncio

    for _ in range(polls):
        await asyncio.sleep(interval)
        try:
            lines = await conn.execute_write(
                'print("MARKER|" .. tostring('
                "ExposedMembers and ExposedMembers.MCPLoadResult)); "
                f'print("{lq.SENTINEL}")',
                timeout=2.0,
            )
        except Exception:
            return True
        if not _load_marker_alive(lines):
            return True
    return False


async def _request_lua_load(conn: GameConnection, name: str) -> str | None:
    """Ask the running game to find ``name`` in its save list and load it.

    Returns "FOUND" (Network.LeaveGame + Network.LoadGame were called),
    "NOT_FOUND", or None if the query could not run or never answered —
    which is what happens at the main menu, where there is no InGame state.
    """
    import asyncio

    from .game_launcher import SAVE_EXT

    # The save list has been seen to report names both bare and with the
    # extension, so accept either.
    bare = lq.lua_str(name)
    with_ext = lq.lua_str(name + SAVE_EXT)
    try:
        await conn.execute_write(
            f"if not ExposedMembers then ExposedMembers = {{}} end; "
            f"ExposedMembers.MCPLoadResult = nil; "
            f"ExposedMembers.MCPLoadDone = false; "
            f"local function OnResults(fileList, qid) "
            f"  UI.CloseFileListQuery(qid); "
            f"  LuaEvents.FileListQueryResults.Remove(OnResults); "
            f"  for i, s in ipairs(fileList) do "
            f"    if s.Name == {bare} or s.Name == {with_ext} then "
            f'      ExposedMembers.MCPLoadResult = "FOUND"; '
            f"      ExposedMembers.MCPLoadDone = true; "
            f"      Network.LeaveGame(); "
            f"      Network.LoadGame(s, ServerType.SERVER_TYPE_NONE); "
            f"      return "
            f"    end "
            f"  end; "
            f'  ExposedMembers.MCPLoadResult = "NOT_FOUND"; '
            f"  ExposedMembers.MCPLoadDone = true; "
            f"end; "
            f"LuaEvents.FileListQueryResults.Add(OnResults); "
            f"local opts = SaveLocationOptions.NORMAL + SaveLocationOptions.AUTOSAVE "
            f"  + SaveLocationOptions.QUICKSAVE + SaveLocationOptions.LOAD_METADATA; "
            f"UI.QuerySaveGameList(SaveLocations.LOCAL_STORAGE, SaveTypes.SINGLE_PLAYER, opts); "
            f'print("QUERY_SENT"); '
            f'print("{lq.SENTINEL}")'
        )

        for _ in range(20):
            await asyncio.sleep(0.25)
            check = await conn.execute_write(
                f"if ExposedMembers.MCPLoadDone then "
                f'  print("RESULT|" .. tostring(ExposedMembers.MCPLoadResult)) '
                f'else print("PENDING") end; '
                f'print("{lq.SENTINEL}")'
            )
            for line in check:
                if line == "RESULT|FOUND":
                    return "FOUND"
                if line == "RESULT|NOT_FOUND":
                    return "NOT_FOUND"
    except Exception:
        log.debug("Lua load_game_save failed", exc_info=True)
    return None


async def load_game_save(conn: GameConnection, save_name: str) -> str:
    """Load a save by name — no list_saves() prerequisite.

    ``save_name`` may be given with or without the ``.Civ6Save`` extension.

    Two-tier approach:
    1. Lua: query save list, find by name, load in one async operation.
       Needs a game in progress; there is no InGame Lua state at the main
       menu, so from there this tier is skipped.
    2. Filesystem: verify file exists, then OCR menu navigation — directly
       from the main menu, or after killing and relaunching the game if one
       is in progress (slow, but does not depend on the Lua save list).

    Linux: the Lua tier was disabled outright in 81f5a4e after benchmark
    runs saw it report FOUND and the game then not load the save. Issue #16
    reports the opposite on another Linux install: the save list returned
    names with the extension, so the match never succeeded and
    Network.LoadGame was never reached; matching with the extension loaded
    the save. Neither observation has been reproduced since. So on Linux
    the Lua tier is tried, but if the game is still in the old session
    afterwards it falls back to tier 2, and CIV_MCP_LINUX_SKIP_LUA_LOAD=1
    (set by the benchmark harness) skips it as before.
    """
    from .game_launcher import SAVE_EXT, bare_save_name, save_name_error

    save_name = bare_save_name(save_name)
    if error := save_name_error(save_name):
        return error
    on_linux = sys.platform == "linux"

    if lua_load_enabled():
        # Tier 1: Lua query-match-load
        status = await _request_lua_load(conn, save_name)
        if status == "FOUND" and not on_linux:
            return (
                f"Loading save: {save_name}. Game will reload — "
                f"wait ~10 seconds then call get_game_overview to verify."
            )
        if status == "FOUND":
            if await _lua_load_left_session(conn):
                return (
                    f"Load requested for save: {save_name}. The game left the "
                    f"current session — wait ~10 seconds then call "
                    f"get_game_overview to verify. If the game is at the main "
                    f'menu instead, call load_save_from_menu("{save_name}").'
                )
            log.warning(
                "Linux: Lua load of '%s' had no effect, using OCR nav", save_name
            )
        else:
            log.info("Lua query did not load '%s', trying filesystem", save_name)
    else:
        log.info(
            "Linux: Lua load skipped (CIV_MCP_LINUX_SKIP_LUA_LOAD), "
            "using OCR nav for '%s'",
            save_name,
        )

    # Tier 2: Filesystem verify + OCR menu load
    import os

    from .game_launcher import SAVE_DIR, SINGLE_SAVE_DIR

    auto_path = os.path.join(SAVE_DIR, f"{save_name}{SAVE_EXT}")
    single_path = os.path.join(SINGLE_SAVE_DIR, f"{save_name}{SAVE_EXT}")

    if not os.path.exists(auto_path) and not os.path.exists(single_path):
        return (
            f"Error: Save '{save_name}' not found in Lua query or on filesystem. "
            f"Check the name and try list_saves() to see available saves."
        )

    # File exists but the Lua tier did not load it — use OCR menu navigation.
    # If we're at the main menu (no GameCore), navigate directly without
    # restarting. In-game this kills and relaunches the game.
    from . import game_launcher

    if conn.gamecore_index is None:
        log.info("At main menu — loading '%s' via OCR menu nav", save_name)
        return await game_launcher.load_save_from_menu(save_name)
    else:
        log.info("In-game — restart_and_load for '%s'", save_name)
        return await game_launcher.restart_and_load(save_name)


async def execute_lua(
    conn: GameConnection, code: str, context: str = "gamecore"
) -> str:
    """Escape hatch: run arbitrary Lua code."""
    if context == "ingame":
        lines = await conn.execute_write(code)
    elif context.isdigit():
        lines = await conn.execute_in_state(int(context), code)
    else:
        lines = await conn.execute_read(code)
    return "\n".join(lines) if lines else "(no output)"
