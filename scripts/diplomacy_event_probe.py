#!/usr/bin/env python
"""Record which game events mark a diplomacy screen opening and closing.

``end_turn`` notices an AI leader's screen through the diplomacy watcher
(``civ_mcp.lua.diplomacy_watch``): event handlers in the game's UI state that
set a flag GameCore can read. Which events the live game raises, and in what
order, for a proposal, a denouncement, a deal offer, a first meeting and a
declaration of war is what this probe records.

    python scripts/diplomacy_event_probe.py            # record until Ctrl-C
    python scripts/diplomacy_event_probe.py --summary  # digest of the log

Leave it running while turns are played until each kind of screen has come
up at least once, then send ``diplomacy_probe.log`` (or the ``--summary``
output). It installs the watcher and a recorder for every candidate event
during an active local turn. It checks the handlers on local turns and
reads only GameCore while other players move. It never answers or dismisses anything.

It connects like any other client: through the tuner broker when one is
running, so the MCP server can stay up. Without a broker, stop the MCP server
first, or use ``--print`` and paste the Lua into ``run_lua`` (context
"ingame"), then run with ``--no-install``.

Output, one line per event (``E``) and per change of the watcher's state
(``W``); ``#`` lines are notes:

    E 000042 T045 +0012.34 DiplomacyStatement [W=1 AV=0 DV=0] from=3 to=0 ...
    W 000042 T045 waiting=1 kind=first-meet other=3 sid=7 ...

``W=`` is the watcher's waiting flag when the event fired, ``AV=`` / ``DV=``
whether the leader screen (DiplomacyActionView) / the deal screen
(DiplomacyDealView) was visible at that moment (``?`` = could not tell).
The number after ``+`` is the game's clock in seconds.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from civ_mcp import lua as lq  # noqa: E402
from civ_mcp.lua.diplomacy_watch import PROBE_EVENTS, PROBE_LUA_EVENTS  # noqa: E402

DEFAULT_LOG = "diplomacy_probe.log"

# ---------------------------------------------------------------------------
# Line format
# ---------------------------------------------------------------------------

_FLAG_RE = re.compile(r"w(.)a(.)d(.)")


def format_event(e: lq.diplomacy_watch.ProbeEntry) -> str:
    m = _FLAG_RE.fullmatch(e.flags)
    flags = f"[W={m[1]} AV={m[2]} DV={m[3]}]" if m else f"[{e.flags}]"
    args = " ".join(e.args)
    return (
        f"E {e.seq:06d} T{e.turn:03d} +{e.clock:07.2f} {e.name} {flags} {args}".rstrip()
    )


def format_watch(s: lq.DiplomacyWatchState) -> str:
    if not s.installed:
        return f"W ------ T{s.game_turn:03d} absent me={s.local_player}"
    active = {True: "1", False: "0", None: "?"}[s.turn_active]
    return (
        f"W {s.seq:06d} T{s.game_turn:03d} waiting={int(s.waiting)} "
        f"kind={s.wkind or '-'} other={s.wother} sid={s.wsid} stype={s.stype or '-'} "
        f"lead={int(s.leader_shown)} scene={int(s.scene_open)} active={active} "
        f"reopened={int(s.reopened_in(s.game_turn))} me={s.local_player} "
        f"last={s.kind or '-'} fix={s.fixes}"
    )


def _watch_key(s: lq.DiplomacyWatchState) -> tuple:
    return (
        s.installed,
        s.waiting,
        s.wkind,
        s.wother,
        s.wsid,
        s.stype,
        s.leader_shown,
        s.scene_open,
        s.turn_active,
        s.reopened_in(s.game_turn),
        s.local_player,
        s.fixes,
    )


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


class Recorder:
    def __init__(self, log_path: Path | None, install: bool):
        self.log = log_path.open("a", encoding="utf-8") if log_path else None
        self.install_allowed = install
        self.since = 0
        self.epoch = ""
        self.last_watch: tuple | None = None
        self.lines: list[str] = []

    def out(self, line: str) -> None:
        print(line, flush=True)
        self.lines.append(line)
        if self.log:
            self.log.write(line + "\n")
            self.log.flush()

    async def install(self, conn) -> bool:
        # The watcher first: its handlers then run before the recorder's, so
        # the W= flag on each event is the watcher's state after that event.
        hooked = lq.parse_diplomacy_watch_install(
            await conn.execute_write(lq.build_diplomacy_watch_install())
        )
        probe = lq.parse_diplomacy_probe_install(
            await conn.execute_write(lq.build_diplomacy_probe_install())
        )
        if hooked is None or probe is None:
            self.out("# install FAILED: the game has no ExposedMembers table?")
            return False
        epoch, clock, rec_hooked, missing = probe
        self.out(f"# watcher hooked: {', '.join(hooked)}")
        self.out(
            f"# recorder {epoch}: {len(rec_hooked)} events hooked, clock {clock}"
            + (f"; not in this game: {', '.join(missing)}" if missing else "")
        )
        return True

    async def poll(self, conn) -> None:
        tail = lq.parse_diplomacy_probe_tail(
            await conn.execute_read(lq.build_diplomacy_probe_tail(self.since))
        )
        state = lq.parse_diplomacy_watch(
            await conn.execute_read(lq.build_diplomacy_watch_read())
        )
        if self.install_allowed and state is not None and state.turn_active is True:
            if (
                not tail.installed
                or not state.installed
                or "LIVE"
                not in await conn.execute_write(
                    lq.build_diplomacy_handlers_check(state.epoch, tail.epoch)
                )
            ):
                if not await self.install(conn):
                    return
                state = lq.parse_diplomacy_watch(
                    await conn.execute_read(lq.build_diplomacy_watch_read())
                )
                tail = lq.parse_diplomacy_probe_tail(
                    await conn.execute_read(lq.build_diplomacy_probe_tail(self.since))
                )
        if not tail.installed:
            return
        if tail.epoch != self.epoch:
            if self.epoch:
                self.out(f"# recorder restarted ({self.epoch} -> {tail.epoch})")
            self.epoch = tail.epoch
            self.last_watch = None
            if self.since:
                self.since = 0
                tail = lq.parse_diplomacy_probe_tail(
                    await conn.execute_read(lq.build_diplomacy_probe_tail(0))
                )
                if not tail.installed or tail.epoch != self.epoch:
                    return
        if tail.entries and tail.entries[0].seq > self.since + 1:
            self.out(
                f"# LOST events {self.since + 1}..{tail.entries[0].seq - 1} (buffer overrun)"
            )
        if tail.complete:
            for e in tail.entries:
                self.out(format_event(e))
            if tail.entries:
                self.since = tail.entries[-1].seq
        elif tail.entries:
            self.out("# a tail arrived damaged; asking again")
        if state is not None:
            key = _watch_key(state)
            if key != self.last_watch:
                self.last_watch = key
                self.out(format_watch(state))


async def record(args, lines: list[str]) -> None:
    from civ_mcp.connection import GameConnection

    rec = Recorder(None if args.no_log else Path(args.log), not args.no_install)
    rec.lines = lines
    rec.out(f"# diplomacy event probe started {time.strftime('%Y-%m-%d %H:%M:%S')}")
    conn = GameConnection()
    try:
        while True:
            try:
                await rec.poll(conn)
            except (ConnectionError, OSError, asyncio.TimeoutError) as e:
                rec.out(f"# connection problem ({type(e).__name__}: {e}); retrying")
                await asyncio.sleep(3.0)
            except Exception as e:  # a Lua error: report it and keep going
                rec.out(f"# error ({type(e).__name__}: {e})")
                await asyncio.sleep(1.0)
            await asyncio.sleep(args.interval)
    finally:
        try:
            await conn.disconnect()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

_E_RE = re.compile(r"^E (\d+) T(\d+) \+(-?[\d.]+) (\S+) \[([^\]]*)\] ?(.*)$")
_W_RE = re.compile(r"^W (\S+) T(\d+) (.*)$")

# Left out of a screen's sequence unless they concern its two players.
_NOISE = {
    "NotificationAdded",
    "RemotePlayerTurnBegin",
    "RemotePlayerTurnEnd",
    "EndTurnBlockingChanged",
}
_PLAYER_FILTERED = {
    "PlayerTurnActivated",
    "PlayerTurnDeactivated",
    "DiplomacyRelationshipChanged",
    "DiplomacyMeet",
    "DiplomacyDeclareWar",
    "DiplomacyMakePeace",
    "DiplomacyRefusePeace",
    "DiplomacyIncomingDeal",
    "DiplomacyDealEnacted",
}
_TURN_EVENTS = {
    "LocalPlayerTurnBegin",
    "LocalPlayerTurnEnd",
    "PlayerTurnActivated",
    "PlayerTurnDeactivated",
}
# How many events after the session closes still belong to the screen
_TRAIL = 12


@dataclass
class Ev:
    seq: int
    turn: int
    clock: float
    name: str
    flags: str
    args: list[str]
    recording: int = 0

    def kv(self) -> dict[str, str]:
        return dict(a.split("=", 1) for a in self.args if "=" in a)


@dataclass
class Screen:
    kind: str
    sid: str
    other: str
    opened_by: str
    turn: int
    start: float
    events: list[Ev] = field(default_factory=list)
    closed_at: float | None = None
    trail: int = 0
    done: bool = False
    watcher_set: bool = False
    watcher_cleared: bool = False


def classify(stype: str) -> str:
    """The same rule as the watcher's Lua."""
    if stype.startswith("FIRST_MEET"):
        return "first-meet"
    if stype.startswith("DECLARE_") and "WAR" in stype:
        return "war"
    if stype in ("MAKE_DEAL", "MAKE_DEMAND"):
        return "deal"
    return "statement"


def parse_log(lines: list[str]) -> tuple[list[Ev], list[tuple[int, dict[str, str]]]]:
    """(events, watcher lines as (position among events, fields))."""
    events: list[Ev] = []
    watch: list[tuple[int, dict[str, str]]] = []
    recording = 0
    for line in lines:
        line = line.strip()
        if line.startswith(
            ("# diplomacy event probe started", "# recorder restarted", "# started")
        ):
            recording += 1
            continue
        m = _E_RE.match(line)
        if m:
            events.append(
                Ev(
                    int(m[1]),
                    int(m[2]),
                    float(m[3]),
                    m[4],
                    m[5],
                    m[6].split(),
                    recording,
                )
            )
            continue
        m = _W_RE.match(line)
        if m:
            fields = dict(a.split("=", 1) for a in m[3].split() if "=" in a)
            fields["recording"] = str(recording)
            watch.append((len(events), fields))
    return events, watch


def _concerns(ev: Ev, players: set[str]) -> bool:
    return any(a in players for a in ev.args[:2])


def build_screens(events: list[Ev], me: str) -> tuple[list[Screen], Counter]:
    screens: list[Screen] = []
    open_by_sid: dict[str, Screen] = {}
    outside: Counter = Counter()
    recording = None
    for ev in events:
        if ev.recording != recording:
            recording = ev.recording
            open_by_sid.clear()
            for s in screens:
                s.done = True
        live = [s for s in screens if not s.done]
        kv = ev.kv()
        if ev.name == "DiplomacyStatement" and kv.get("local") == "1":
            sid = kv.get("sid", "?")
            if sid not in open_by_sid:
                for s in live:  # a new screen ends the trail of a closed one
                    if s.closed_at is not None:
                        s.done = True
                other = kv.get("to") if kv.get("from") == me else kv.get("from", "?")
                init = kv.get("init", "?")
                screen = Screen(
                    kind=classify(kv.get("type", "")),
                    sid=sid,
                    other=other or "?",
                    opened_by="local player"
                    if init == me
                    else ("AI" if init != "?" else "?"),
                    turn=ev.turn,
                    start=ev.clock,
                )
                screens.append(screen)
                open_by_sid[sid] = screen
                live = [s for s in screens if not s.done]
        if not live:
            if ev.name not in _NOISE and ev.name not in _TURN_EVENTS:
                if not (ev.name in _PLAYER_FILTERED and not _concerns(ev, {me})):
                    outside[ev.name] += 1
            continue
        for s in live:
            if ev.name in _NOISE:
                continue
            if ev.name in _PLAYER_FILTERED and not _concerns(ev, {me, s.other}):
                continue
            s.events.append(ev)
            if s.closed_at is not None:
                s.trail += 1
                if ev.name == "L.DiplomacyActionView_ShowIngameUI" or s.trail >= _TRAIL:
                    s.done = True
            elif ev.name == "DiplomacySessionClosed" and kv.get("sid") == s.sid:
                s.closed_at = ev.clock
                open_by_sid.pop(s.sid, None)
    return screens, outside


def _step(ev: Ev, me: str) -> str:
    """One line of a sequence, without the ids that differ between screens."""
    kv = ev.kv()
    if ev.name == "DiplomacyStatement":
        way = "me->them" if kv.get("from") == me else "them->me"
        detail = (
            f"{way} type={kv.get('type')} sub={kv.get('sub')} "
            f"resp={kv.get('resp')} deal={kv.get('deal')}"
        )
    elif ev.name == "DiplomacySessionClosed":
        detail = ""
    elif ev.name in _PLAYER_FILTERED:
        detail = " ".join("me" if a == me else a for a in ev.args[:4])
    else:
        detail = " ".join(a for a in ev.args[:4] if not a.startswith("LEADER_"))
    return f"{ev.name} [{ev.flags}] {detail}".rstrip()


def summarize(lines: list[str]) -> str:
    events, watch = parse_log(lines)
    out: list[str] = []
    if not events:
        return "No events in the log."
    me = next((f["me"] for _, f in watch if "me" in f), "0")
    screens, outside = build_screens(events, me)

    # Did the watcher's flag follow each screen?
    index = {id(ev): i for i, ev in enumerate(events)}
    for s in screens:
        lo = index[id(s.events[0])]
        hi = index[id(s.events[-1])] + 1
        for ev in s.events:
            if ev.kv().get("sid") != s.sid:
                continue
            if ev.name == "DiplomacyStatement" and "W=1" in ev.flags.split():
                s.watcher_set = True
            if ev.name == "DiplomacySessionClosed" and "W=0" in ev.flags.split():
                s.watcher_cleared = True
        for pos, f in watch:
            if f["recording"] != str(s.events[0].recording):
                continue
            if lo < pos <= hi and f.get("waiting") == "1" and f.get("sid") == s.sid:
                s.watcher_set = True
            if s.watcher_set and lo < pos <= hi and f.get("waiting") == "0":
                s.watcher_cleared = True

    out.append(
        f"{len(events)} events, turns {events[0].turn}-{events[-1].turn}, "
        f"local player {me}, {len(screens)} diplomacy screen(s)"
    )
    kinds = Counter(s.kind for s in screens)
    wanted = ("statement", "deal", "first-meet", "war")
    out.append(
        "screens by kind: "
        + ", ".join(f"{k}={kinds.get(k, 0)}" for k in wanted)
        + "   (statement = proposals, denouncements, warnings, greetings)"
    )
    stypes = Counter(s.events[0].kv().get("type", "?") for s in screens if s.events)
    if stypes:
        out.append(
            "first statement types: "
            + ", ".join(f"{k} x{v}" for k, v in sorted(stypes.items()))
        )

    for kind in wanted:
        group = [s for s in screens if s.kind == kind]
        if not group:
            out.append(f"\n== {kind}: NOT OBSERVED ==")
            continue
        out.append(f"\n== {kind}: {len(group)} screen(s) ==")
        by_sig: dict[tuple, list[Screen]] = {}
        for s in group:
            by_sig.setdefault(tuple(_step(e, me) for e in s.events), []).append(s)
        for n, (sig, same) in enumerate(by_sig.items(), 1):
            s = same[0]
            took = (
                f"{s.closed_at - s.start:.1f}s open"
                if s.closed_at is not None
                else "NEVER CLOSED in this log"
            )
            flag = (
                ("set" if s.watcher_set else "NOT SET")
                + ", "
                + ("cleared" if s.watcher_cleared else "NOT CLEARED")
            )
            out.append(
                f" sequence {n}, seen {len(same)}x. Example: T{s.turn}, player {s.other}, "
                f"session {s.sid}, opened by {s.opened_by}, {took}; watcher flag {flag}"
            )
            for ev, step in zip(s.events, sig):
                out.append(f"   +{ev.clock - s.start:6.2f}s  {step}")

    # The local turn: does it open again in the same game turn?
    out.append("\n== local turn ==")
    last_end: Ev | None = None
    advance = reopen = 0
    notes: list[str] = []
    for ev in events:
        local_open = ev.name == "LocalPlayerTurnBegin" or (
            ev.name == "PlayerTurnActivated" and ev.args[:1] == [me]
        )
        local_close = ev.name == "LocalPlayerTurnEnd" or (
            ev.name == "PlayerTurnDeactivated" and ev.args[:1] == [me]
        )
        if local_close:
            last_end = ev
        elif local_open and last_end is not None and last_end.recording == ev.recording:
            if ev.turn == last_end.turn:
                reopen += 1
                notes.append(
                    f" REOPENED in T{ev.turn}: {last_end.name} #{last_end.seq} then "
                    f"{ev.name} #{ev.seq} ({' '.join(ev.args)}), "
                    f"{ev.clock - last_end.clock:.1f}s later"
                )
            else:
                advance += 1
            last_end = None
    out.append(
        f" closed then opened in the next game turn (normal advance): {advance}; "
        f"closed then opened in the SAME game turn (reopened): {reopen}"
    )
    out.extend(notes[:20])
    reopened_flag = sum(1 for _, f in watch if f.get("reopened") == "1")
    out.append(f" watcher lines with reopened=1: {reopened_flag}")

    counts = Counter(ev.name for ev in events)
    out.append("\n== event counts ==")
    out.append(" " + ", ".join(f"{k} {v}" for k, v in counts.most_common()))
    candidates = list(PROBE_EVENTS) + [f"L.{n}" for n in PROBE_LUA_EVENTS]
    never = [n for n in candidates if n not in counts]
    out.append(" never fired: " + (", ".join(never) or "none"))
    if outside:
        out.append(
            " diplomacy events outside any screen: "
            + ", ".join(f"{k} {v}" for k, v in outside.most_common())
        )
    return "\n".join(out)


# ---------------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--summary",
        nargs="?",
        const=DEFAULT_LOG,
        metavar="LOG",
        help="print, per kind of screen, the event sequence from open to close "
        f"(reads LOG, default {DEFAULT_LOG}); does not connect to the game",
    )
    ap.add_argument("--log", default=DEFAULT_LOG, help="file the lines are appended to")
    ap.add_argument("--no-log", action="store_true", help="print only")
    ap.add_argument("--interval", type=float, default=1.0, help="seconds between reads")
    ap.add_argument(
        "--no-install",
        action="store_true",
        help="read only (GameCore); the Lua was installed some other way",
    )
    ap.add_argument(
        "--print",
        action="store_true",
        dest="print_lua",
        help="print the install Lua (for run_lua, context ingame) and exit",
    )
    args = ap.parse_args()

    if args.print_lua:
        print(lq.build_diplomacy_watch_install())
        print("-- ---- second call ----")
        print(lq.build_diplomacy_probe_install())
        return
    if args.summary:
        path = Path(args.summary)
        if not path.exists():
            sys.exit(f"No log at {path}")
        print(summarize(path.read_text(encoding="utf-8").splitlines()))
        return
    lines: list[str] = []
    try:
        asyncio.run(record(args, lines))
    except KeyboardInterrupt:
        pass
    print("\n" + summarize(lines))


if __name__ == "__main__":
    main()
