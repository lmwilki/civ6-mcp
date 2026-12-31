"""Read-only turn checks shared by end_turn and the co-pilot daemon.

Everything here only reads the game: what blocks ending the turn, how close
a rival is to winning, and the empire warnings a human would pick up from
the screen. ``end_turn`` reports them after a turn; the co-pilot shows them
without ending anything.

Each check has two layers. ``*_findings`` reads the game and returns
``Finding`` objects: what was found, as facts. ``agent_message`` words a
finding for an agent, and ``check_*`` return those words as the
``TurnEvent`` list ``end_turn`` has always reported. The co-pilot takes the
findings and words them for a player instead.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from civ_mcp import lua as lq

if TYPE_CHECKING:
    from civ_mcp.game_state import GameState

log = logging.getLogger(__name__)


async def read_end_turn_blockers(
    gs: GameState, *, strict: bool = False
) -> list[tuple[str, str]]:
    """What the game says blocks ending the turn: (blocking type, message).

    One InGame read of the notification list. Nothing is dismissed or
    resolved; an empty list means the turn can end.
    """
    lines = await gs.conn.execute_write(lq.build_end_turn_blocking_query())
    blockers = lq.parse_end_turn_blocking(lines)
    if strict and not blockers and "NONE" not in lines:
        raise ValueError("Incomplete blocker reply")
    return blockers


@dataclass
class Finding:
    """One thing a turn check found, as facts and not yet as words.

    ``kind`` names it and decides which keys ``facts`` holds:

        loyalty_crisis      city, loyalty, per_turn, turns_left
        loyalty_warning     city, loyalty, per_turn
        resource_cap        resource, amount, cap, net
        deficit             gold, per_turn, turns_left
        idle_trade          idle, active, capacity
        science_rank        science, rank, of, leader, leader_science
        military_gap        civ, theirs, ours
        religious_imminent  civ, religion, total
        religious_threat    civ, religion, count, total
        diplomatic_imminent civ, points          (20 or more: has won)
        diplomatic_close    civ, points          (18 or 19)
        diplomatic_threat   civ, points          (15 to 17)
        diplomatic_race     civ, points          (10 to 14)
        science_imminent    civ, done, needed
        science_race        civ, done, needed
    """

    kind: str
    priority: int  # 1 = critical, 2 = important, 3 = info
    category: str  # the TurnEvent category
    facts: dict[str, Any] = field(default_factory=dict)


def agent_message(f: Finding) -> str:
    """A finding in the words end_turn reports to an agent. Do not reword:
    agents and their transcripts know these strings."""
    d = f.facts
    k = f.kind
    if k == "loyalty_crisis":
        return (
            f"LOYALTY CRISIS: {d['city']} losing {d['per_turn']:+.1f}/t "
            f"(loyalty {d['loyalty']:.0f}) — will rebel in ~{d['turns_left']} turns!"
        )
    if k == "loyalty_warning":
        return (
            f"LOYALTY WARNING: {d['city']} at {d['loyalty']:.0f} loyalty "
            f"({d['per_turn']:+.1f}/t)"
        )
    if k == "resource_cap":
        return (
            f"RESOURCE CAP: {d['resource']} {d['amount']}/{d['cap']} ({d['net']:+d}/t) "
            f"— excess is wasted. Trade surplus or spend it."
        )
    if k == "deficit":
        return (
            f"DEFICIT: Gold {d['per_turn']:+.0f}/t with {d['gold']:.0f} in treasury "
            f"— bankrupt in ~{d['turns_left']} turns."
        )
    if k == "idle_trade":
        return (
            f"IDLE TRADE ROUTE: {d['idle']} unused route "
            f"{'capacity' if d['idle'] == 1 else 'capacities'} "
            f"({d['active']}/{d['capacity']} active). Build a Trader or assign an idle one."
        )
    if k == "science_rank":
        return (
            f"SCOREBOARD: Your science ({d['science']:.1f}/t) ranks "
            f"{d['rank']} of {d['of']}. "
            f"Leader: {d['leader']} at {d['leader_science']:.1f}/t."
        )
    if k == "military_gap":
        return (
            f"MILITARY WARNING: {d['civ']} has {d['theirs']} military "
            f"({d['theirs'] / d['ours']:.1f}x ours at {d['ours']})."
        )
    if k == "religious_imminent":
        return (
            f"!!! RELIGIOUS VICTORY IMMINENT: {d['civ']}'s {d['religion']} is "
            f"majority in ALL {d['total']} civilizations!"
        )
    if k == "religious_threat":
        return (
            f"!! RELIGIOUS VICTORY THREAT: {d['civ']}'s {d['religion']} is "
            f"majority in {d['count']}/{d['total']} civilizations!"
        )
    if k == "diplomatic_imminent":
        return (
            f"!!! DIPLOMATIC VICTORY IMMINENT: {d['civ']} has {d['points']}/20 DVP "
            "— wins immediately, does NOT wait for World Congress!"
        )
    if k == "diplomatic_close":
        return (
            f"!! DIPLOMATIC VICTORY THREAT: {d['civ']} has {d['points']}/20 DVP "
            "— wins IMMEDIATELY at 20, does not wait for WC. Must strip DVP at "
            "next World Congress BEFORE they reach 20."
        )
    if k == "diplomatic_threat":
        return f"!! DIPLOMATIC VICTORY THREAT: {d['civ']} has {d['points']}/20 DVP!"
    if k == "diplomatic_race":
        return f"Diplomatic race: {d['civ']} has {d['points']}/20 DVP."
    if k == "science_imminent":
        return (
            f"!! SCIENCE VICTORY IMMINENT: {d['civ']} has "
            f"{d['done']}/{d['needed']} space race projects!"
        )
    if k == "science_race":
        return (
            f"Science race: {d['civ']} has {d['done']}/{d['needed']} "
            "space race projects."
        )
    raise ValueError(f"unknown finding kind {k!r}")


def _event(f: Finding) -> lq.TurnEvent:
    return lq.TurnEvent(
        priority=f.priority, category=f.category, message=agent_message(f)
    )


async def victory_proximity_findings(
    gs: GameState, *, strict: bool = False
) -> list[Finding]:
    """Lightweight per-turn check for foreign victory threats, as facts."""
    found: list[Finding] = []
    lines = await gs.conn.execute_write(lq.build_victory_proximity_query())
    if strict and "VICTORY_END" not in lines:
        raise ValueError("Incomplete victory reply")
    enabled: set[str] = set()
    for line in lines:
        if line.startswith("VENABLED|"):
            enabled.add(line.split("|", 1)[1])
    for line in lines:
        if line.startswith("REL_THREAT|"):
            if enabled and "VICTORY_RELIGIOUS" not in enabled:
                continue
            parts = line.split("|")
            if len(parts) >= 4:
                civ_name, rel_name = parts[1], parts[2]
                count, total = int(parts[3]), int(parts[4])
                if count >= total:
                    found.append(
                        Finding(
                            "religious_imminent",
                            1,
                            "victory",
                            {"civ": civ_name, "religion": rel_name, "total": total},
                        )
                    )
                elif count >= total - 1:
                    found.append(
                        Finding(
                            "religious_threat",
                            1,
                            "victory",
                            {
                                "civ": civ_name,
                                "religion": rel_name,
                                "count": count,
                                "total": total,
                            },
                        )
                    )
        elif line.startswith("DIPLO_THREAT|"):
            if enabled and "VICTORY_DIPLOMATIC" not in enabled:
                continue
            parts = line.split("|")
            if len(parts) >= 3:
                dvp = int(parts[2])
                facts = {"civ": parts[1], "points": dvp}
                if dvp >= 20:
                    found.append(Finding("diplomatic_imminent", 1, "victory", facts))
                elif dvp >= 18:
                    found.append(Finding("diplomatic_close", 1, "victory", facts))
                elif dvp >= 15:
                    found.append(Finding("diplomatic_threat", 1, "victory", facts))
                else:
                    found.append(Finding("diplomatic_race", 2, "victory", facts))
        elif line.startswith("SCI_THREAT|"):
            if enabled and "VICTORY_TECHNOLOGY" not in enabled:
                continue
            parts = line.split("|")
            if len(parts) >= 4:
                vp, needed = int(parts[2]), int(parts[3])
                facts = {"civ": parts[1], "done": vp, "needed": needed}
                if vp >= needed - 1:
                    found.append(Finding("science_imminent", 1, "victory", facts))
                elif vp >= 1:
                    found.append(Finding("science_race", 2, "victory", facts))
    return found


async def check_victory_proximity(gs: GameState) -> list[lq.TurnEvent]:
    """Lightweight per-turn check for foreign victory threats."""
    return [_event(f) for f in await victory_proximity_findings(gs)]


@dataclass
class WarningReport:
    findings: list[Finding] = field(default_factory=list)
    overview: lq.GameOverview | None = None
    trade_ok: bool = False
    rivals_ok: bool | None = None  # None between five-turn comparisons


async def empire_warning_findings(
    gs: GameState,
    snap: lq.TurnSnapshot | None,
) -> WarningReport:
    """The empire warnings as facts, and the overview they were read from.

    The overview is None when its query failed; the warnings that need it
    are then left out, as before.
    """
    report = WarningReport()
    found = report.findings

    # --- Loyalty crisis (from snapshot cities) ---
    if snap:
        for cs in snap.cities.values():
            if cs.loyalty_per_turn < -5:
                turns_left = (
                    int(cs.loyalty / abs(cs.loyalty_per_turn))
                    if cs.loyalty_per_turn < 0
                    else 99
                )
                found.append(
                    Finding(
                        "loyalty_crisis",
                        1,
                        "city",
                        {
                            "city": cs.name,
                            "loyalty": cs.loyalty,
                            "per_turn": cs.loyalty_per_turn,
                            "turns_left": turns_left,
                        },
                    )
                )
            elif cs.loyalty < 30 and cs.loyalty_per_turn < 0:
                found.append(
                    Finding(
                        "loyalty_warning",
                        2,
                        "city",
                        {
                            "city": cs.name,
                            "loyalty": cs.loyalty,
                            "per_turn": cs.loyalty_per_turn,
                        },
                    )
                )

    # --- Resource cap (from snapshot stockpiles) ---
    if snap:
        for s in snap.stockpiles:
            net = s.per_turn - s.demand + s.imported
            if s.cap > 0 and s.amount >= s.cap and net > 0:
                found.append(
                    Finding(
                        "resource_cap",
                        3,
                        "economy",
                        {
                            "resource": s.name,
                            "amount": s.amount,
                            "cap": s.cap,
                            "net": net,
                        },
                    )
                )

    # --- Gold deficit (quick overview query) ---
    try:
        ov_lines = await gs.conn.execute_write(lq.build_overview_query())
        overview = lq.parse_overview_response(ov_lines)
    except Exception:
        log.debug("Overview query for warnings failed", exc_info=True)
        overview = None

    report.overview = overview
    if overview:
        if (
            overview.gold_per_turn < 0
            and overview.gold < abs(overview.gold_per_turn) * 20
        ):
            turns_to_zero = (
                int(overview.gold / abs(overview.gold_per_turn))
                if overview.gold_per_turn < 0
                else 99
            )
            found.append(
                Finding(
                    "deficit",
                    2,
                    "economy",
                    {
                        "gold": overview.gold,
                        "per_turn": overview.gold_per_turn,
                        "turns_left": turns_to_zero,
                    },
                )
            )

    # --- Idle trade routes (lightweight Lua query) ---
    try:
        tr_lines = await gs.conn.execute_write(lq.build_trade_capacity_check())
        for line in tr_lines:
            if line.startswith("TRCAP|"):
                parts = line.split("|")
                cap, active = int(parts[1]), int(parts[2])
                report.trade_ok = True
                idle = cap - active
                if idle > 0:
                    found.append(
                        Finding(
                            "idle_trade",
                            2,
                            "economy",
                            {"idle": idle, "active": active, "capacity": cap},
                        )
                    )
                break
    except Exception:
        log.debug("Trade capacity check failed", exc_info=True)

    # --- Scoreboard + military disparity (rival snapshot, every 5 turns) ---
    turn = snap.turn if snap else 0
    if turn > 0 and turn % 5 == 0:
        report.rivals_ok = False
        try:
            rival_lines = await gs.conn.execute_write(lq.build_rival_snapshot_query())
            rivals = lq.parse_rival_snapshot_response(rival_lines)
            report.rivals_ok = len(rivals) == len(rival_lines)
            if rivals and overview:
                our_sci = overview.science_yield
                # Compute science rankings
                all_sci = [(r.name, r.sci) for r in rivals] + [("You", our_sci)]
                all_sci.sort(key=lambda x: x[1], reverse=True)
                our_rank = next(i + 1 for i, (n, _) in enumerate(all_sci) if n == "You")
                leader_name, leader_sci = all_sci[0]
                if our_rank > 1 and len(all_sci) > 2:
                    found.append(
                        Finding(
                            "science_rank",
                            2,
                            "scoreboard",
                            {
                                "science": our_sci,
                                "rank": our_rank,
                                "of": len(all_sci),
                                "leader": leader_name,
                                "leader_science": leader_sci,
                            },
                        )
                    )

                # Military disparity
                our_mil_lines = await gs.conn.execute_read(
                    "local me = Game.GetLocalPlayer(); "
                    "print(Players[me]:GetStats():GetMilitaryStrength()); "
                    'print("---END---")'
                )
                our_mil = int(float(our_mil_lines[0]))
                if our_mil > 0:
                    for r in rivals:
                        if r.mil >= our_mil * 2:
                            found.append(
                                Finding(
                                    "military_gap",
                                    2,
                                    "military",
                                    {"civ": r.name, "theirs": r.mil, "ours": our_mil},
                                )
                            )
        except Exception:
            report.rivals_ok = False
            log.debug("Rival snapshot for warnings failed", exc_info=True)

    return report


async def check_empire_warnings(
    gs: GameState,
    snap: lq.TurnSnapshot | None,
) -> tuple[list[lq.TurnEvent], int | None]:
    """Lightweight alerts that compensate for the Sensorium Effect.

    Surfaces information a human player would notice via passive visual cues:
    scoreboard position, idle trade routes, resource caps, loyalty crises,
    military imbalance, and gold deficits.

    Returns (events, score) where score is the current game score if available.
    """
    report = await empire_warning_findings(gs, snap)
    return [_event(f) for f in report.findings], (
        report.overview.score if report.overview else None
    )
