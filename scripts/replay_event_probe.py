#!/usr/bin/env python
"""Probe the replay capture against a live game.

Answers the questions the offline tests cannot:

  * does the snapshot Lua run in the real game, how long does it take and
    how large is a keyframe / a delta?
  * which game events actually hook, and do they fire for units the local
    player cannot see (needed for whole-map animation)?
  * do the handlers survive a save reload?

The game allows one tuner connection, so stop the MCP server first, or use
``--print`` and paste the Lua into the ``run_lua`` tool (context "ingame").

    python scripts/replay_event_probe.py snapshot      # time a keyframe + a delta
    python scripts/replay_event_probe.py install       # hook the events
    ...play one or two turns (end turn by hand)...
    python scripts/replay_event_probe.py report        # what fired, and where
    python scripts/replay_event_probe.py report --keep # same, without clearing

Run ``report`` again after loading a save: "not installed" means handlers do
not survive a reload (the capture re-installs them automatically).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from civ_mcp import lua as lq
from civ_mcp.connection import GameConnection
from civ_mcp.lua._helpers import SENTINEL
from civ_mcp.replay_capture import snapshot_to_record

# Position of (x, y) in each event's raw args, for the visibility check.
# These signatures are from the game's UI scripts and are what this probe is
# here to confirm; anything not listed is reported without a location.
_XY_ARGS = {
    "UnitMoved": (2, 3),
    "CityAddedToMap": (2, 3),
    "DistrictAddedToMap": (3, 4),
    "ImprovementAddedToMap": (0, 1),
    "WonderCompleted": (0, 1),
    "Combat": (1, 2),
}

# Per-tile visibility for the local player, so events can be classified as
# seen / unseen.
_VISIBILITY_LUA = """
local w, h = Map.GetGridSize()
local vis = PlayersVisibility[Game.GetLocalPlayer()]
print("GRID|" .. w .. "|" .. h)
for y = 0, h - 1 do
    local row = {}
    for x = 0, w - 1 do
        local idx = y * w + x
        row[#row + 1] = vis:IsVisible(idx) and "2" or (vis:IsRevealed(idx) and "1" or "0")
    end
    print("VIS|" .. table.concat(row))
end
print("{SENTINEL}")
""".replace("{SENTINEL}", SENTINEL)


async def _snapshot(conn: GameConnection) -> None:
    for label, reset in (("keyframe", True), ("delta (same turn)", False)):
        code = lq.build_replay_snapshot(reset=reset)
        t0 = time.perf_counter()
        lines = await conn.execute_write(code, timeout=30.0)
        ms = (time.perf_counter() - t0) * 1000
        snap = lq.parse_replay_snapshot(lines)
        if snap is None:
            print(f"{label}: FAILED — {len(lines)} lines, cut short or damaged. First:")
            for ln in lines[:5]:
                print("   ", ln[:200])
            continue
        record = snapshot_to_record(snap)
        size = len(json.dumps(record, separators=(",", ":")))
        counts = {k: len(v) for k, v in snap.set.items()}
        print(f"{label}: {ms:.0f} ms, {len(lines)} lines, {size / 1024:.1f} KB as JSON")
        print(f"    turn {snap.turn}, grid {snap.grid_w}x{snap.grid_h}, set: {counts}")
        if snap.is_key:
            missing = [k for k, v in snap.defs.items() if not v]
            print(
                f"    defs: {{{', '.join(f'{k}: {len(v)}' for k, v in snap.defs.items())}}}"
            )
            if missing:
                print(f"    EMPTY def tables (API differs?): {missing}")
            rivers = sum(1 for i in range(2, len(snap.static), 4) if snap.static[i] & 7)
            any_river = sum(
                1 for i in range(2, len(snap.static), 4) if snap.static[i] & 8
            )
            print(
                f"    river tiles: {any_river} flagged, {rivers} with edge detail"
                + ("  <- edge API unavailable" if any_river and not rivers else "")
            )
            colors = [v[6] for v in snap.set.get("players", {}).values()]
            if colors and all(c == -1 for c in colors):
                print("    player colours: unavailable (UI.GetPlayerColors)")
            for kind in ("units", "cities"):
                sample = next(iter(snap.set.get(kind, {}).items()), None)
                print(f"    sample {kind}: {sample}")
    print(
        "\nNote: this replaced the game's Lua-side previous state, so a running "
        "capture's next record will be a delta against it. Restart the MCP "
        "server (or ignore if replay is not enabled)."
    )


async def _install(conn: GameConnection) -> None:
    hooked = lq.parse_replay_events_install(
        await conn.execute_write(lq.build_replay_events_install())
    )
    wanted = set(lq.replay.EVENT_NAMES) | {"Combat"}
    print(f"hooked {len(hooked)} of {len(wanted)} events")
    missing = sorted(wanted - set(hooked))
    if missing:
        print("not available in this game:", ", ".join(missing))
    print("Now play a turn or two, then run: replay_event_probe.py report")


async def _report(conn: GameConnection, keep: bool) -> None:
    # A drain with no acknowledgement prints the buffer and discards nothing,
    # in the same length-bounded lines the capture uses.
    drained = lq.parse_replay_events_drain(
        await conn.execute_write(lq.build_replay_events_drain(), timeout=30.0)
    )
    if not drained.installed:
        print("not installed (never installed, or a game load discarded the handlers)")
        return
    if drained.complete and not keep:
        # Acknowledge what was just read so the game discards it.
        await conn.execute_write(
            lq.build_replay_events_drain(ack=drained.seq, epoch=drained.epoch),
            timeout=30.0,
        )
    vis_lines = await conn.execute_write(_VISIBILITY_LUA, timeout=15.0)
    rows = [ln[4:] for ln in vis_lines if ln.startswith("VIS|")]

    def visibility(x, y) -> str:
        if isinstance(x, int) and isinstance(y, int) and 0 <= y < len(rows):
            if 0 <= x < len(rows[y]):
                return ("hidden", "revealed", "visible")[int(rows[y][x])]
        return "n/a"

    by_name = Counter(e[2] for e in drained.events)
    arity = defaultdict(Counter)
    seen = defaultdict(Counter)
    sample = {}
    for e in drained.events:
        name, args = e[2], e[3:]
        arity[name][len(args)] += 1
        sample.setdefault(name, args)
        if name in _XY_ARGS:
            xi, yi = _XY_ARGS[name]
            if len(args) > max(xi, yi):
                seen[name][visibility(args[xi], args[yi])] += 1

    turns = sorted({e[1] for e in drained.events})
    print(
        f"{len(drained.events)} events over turns {turns[:1]}..{turns[-1:]}, "
        f"{drained.dropped} dropped (cap {lq.replay.EVENT_BUFFER_CAP})"
        + ("" if drained.complete else "  [OUTPUT TRUNCATED — buffer kept]")
    )
    for name, n in by_name.most_common():
        print(f"\n{name}: {n}   args per call: {dict(arity[name])}")
        print(f"    first: {sample[name]}")
        if name in seen:
            print(f"    tile visibility now (local player): {dict(seen[name])}")
    if seen:
        hidden = sum(c["hidden"] + c["revealed"] for c in seen.values())
        print(
            f"\n{hidden} located events were on tiles the local player cannot "
            "currently see. Above zero means events fire map-wide; zero over a "
            "few turns of AI movement means the game only reports what the "
            "local player sees, and unit paths must be inferred from snapshots."
        )
    silent = sorted((set(lq.replay.EVENT_NAMES) | {"Combat"}) - set(by_name))
    print(f"\nhooked but silent so far: {', '.join(silent)}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("mode", choices=("snapshot", "install", "report"))
    ap.add_argument("--keep", action="store_true", help="report without clearing")
    ap.add_argument(
        "--print",
        dest="print_lua",
        action="store_true",
        help="print the Lua for this mode instead of connecting",
    )
    args = ap.parse_args()

    if args.print_lua:
        code = {
            "snapshot": lq.build_replay_snapshot(reset=True),
            "install": lq.build_replay_events_install(),
            # Prints the buffer without discarding it; clearing needs the
            # seq and epoch this returns, so it cannot be a pasted one-liner.
            "report": lq.build_replay_events_drain(),
        }[args.mode]
        print(code)
        return

    async def run() -> None:
        conn = GameConnection()
        await conn.connect()
        try:
            if args.mode == "snapshot":
                await _snapshot(conn)
            elif args.mode == "install":
                await _install(conn)
            else:
                await _report(conn, args.keep)
        finally:
            await conn.disconnect()

    asyncio.run(run())


if __name__ == "__main__":
    main()
