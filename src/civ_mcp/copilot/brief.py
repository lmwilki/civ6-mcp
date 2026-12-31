"""The turn brief: what the co-pilot shows without being asked.

A brief is a short ranked list of cards. Each card is built from one short,
read-only query, and each query is timed. A query that fails leaves its
card marked ``unavailable`` and the rest of the brief intact.

Card status:
    attention    something here needs the player
    quiet        checked, nothing to do
    unavailable  the query failed this time
    stub         not built yet; the card says so plainly
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from civ_mcp import lua as lq
from civ_mcp import turn_checks
from civ_mcp.copilot import fog, queries

if TYPE_CHECKING:
    from civ_mcp.game_state import GameState

log = logging.getLogger(__name__)

# A city "finishing soon" and research "about to complete" mean this or fewer.
SOON_TURNS = 2
# Hostile units this close to a city (in tiles) go on the threats card.
THREAT_RADIUS = 5
BARBARIAN_PLAYER = 63
# More idle cities than this are listed in one row instead of one each.
MAX_IDLE_ROWS = 3

ATTENTION = "attention"
QUIET = "quiet"
UNAVAILABLE = "unavailable"
STUB = "stub"

# Display order. Blockers first: they are what stands between the player
# and the next turn.
CARD_ORDER = ("blockers", "threats", "cities", "research", "trade", "empire", "victory")
CARD_TITLES = {
    "blockers": "Before you can end the turn",
    "threats": "Hostile units near your cities",
    "cities": "City production",
    "research": "Research and civics",
    "trade": "Trade routes",
    "empire": "Empire warnings",
    "victory": "Victory watch",
}

# The game's own blocker types, in words a player would use.
BLOCKER_LABELS = {
    "ENDTURN_BLOCKING_PRODUCTION": "A city needs something to build",
    "ENDTURN_BLOCKING_RESEARCH": "Choose a technology to research",
    "ENDTURN_BLOCKING_CIVIC": "Choose a civic to develop",
    "ENDTURN_BLOCKING_UNITS": "A unit still needs orders",
    "ENDTURN_BLOCKING_STACKED_UNITS": "Two units are stacked on one tile",
    "ENDTURN_BLOCKING_UNIT_PROMOTION": "A unit can be promoted",
    "ENDTURN_BLOCKING_UNIT_NEEDS_ORDERS": "A unit still needs orders",
    "ENDTURN_BLOCKING_FILL_CIVIC_SLOT": "A policy slot is empty",
    "ENDTURN_BLOCKING_CONSIDER_GOVERNMENT_CHANGE": "A new government is available",
    "ENDTURN_BLOCKING_GOVERNOR_APPOINTMENT": "You have a governor title to spend",
    "ENDTURN_BLOCKING_GOVERNOR_IDLE": "A governor has no city",
    "ENDTURN_BLOCKING_PANTHEON": "Choose a pantheon",
    "ENDTURN_BLOCKING_RELIGION": "Found your religion",
    "ENDTURN_BLOCKING_BELIEF": "Choose a belief",
    "ENDTURN_BLOCKING_GIVE_INFLUENCE_TOKEN": "You have an envoy to send",
    "ENDTURN_BLOCKING_CLAIM_GREAT_PERSON": "A Great Person is ready to recruit",
    "ENDTURN_BLOCKING_SPY_CHOOSE_ESCAPE_ROUTE": "A spy needs an escape route",
    "ENDTURN_BLOCKING_SPY_CHOOSE_DRAGNET_PRIORITY": "A spy needs a counterspy target",
    "ENDTURN_BLOCKING_SPY_KILLED": "A spy was lost",
    "ENDTURN_BLOCKING_ARTIFACT": "Choose which artifact to keep",
    "ENDTURN_BLOCKING_CITY_RANGE_ATTACK": "A city can fire at an enemy",
    "ENDTURN_BLOCKING_DEDICATION": "Choose a dedication for the new era",
    "ENDTURN_BLOCKING_COMMEMORATION": "Choose a dedication for the new era",
    "ENDTURN_BLOCKING_WORLD_CONGRESS_LOOK": "World Congress results to read",
    "ENDTURN_BLOCKING_WORLD_CONGRESS_SESSION": "World Congress is waiting for your votes",
    "ENDTURN_BLOCKING_DIPLOMACY_SESSION": "A leader is waiting to talk",
    "ENDTURN_BLOCKING_PILLAGE_ROAD": "A unit can pillage a road",
    "ENDTURN_BLOCKING_RAZE_CITY": "Decide what to do with a captured city",
    "ENDTURN_BLOCKING_REBELLION": "A city is in revolt",
}


@dataclass
class BriefItem:
    text: str
    detail: str = ""
    tone: str = "info"  # "bad" | "warn" | "info"
    # What the row is about, so the page can draw the matching glyph:
    # production, science, culture, military, trade, loyalty, diplomacy,
    # victory, or "" for none in particular.
    icon: str = ""
    x: int | None = None  # a tile the page can mark on the map
    y: int | None = None


@dataclass
class BriefCard:
    id: str
    title: str
    status: str
    summary: str = ""
    items: list[BriefItem] = field(default_factory=list)
    note: str = ""  # what this card does not cover yet


@dataclass
class QueryTiming:
    query: str
    ms: int
    ok: bool
    error: str = ""


@dataclass
class Threat:
    x: int
    y: int
    unit: str
    owner: str
    hp: int
    max_hp: int
    city: str
    distance: int


@dataclass
class Brief:
    turn: int = 0
    era: str = ""
    civ: str = ""
    leader: str = ""
    civ_type: str = ""
    turn_active: bool = True
    cards: list[BriefCard] = field(default_factory=list)
    threats: list[Threat] = field(default_factory=list)  # also drawn on the map
    # Your cities, capital first then largest: name, x, y, population,
    # capital, producing ("" when idle), turns_left (-1 when idle).
    cities: list[dict[str, Any]] = field(default_factory=list)
    # The empire's totals this turn, for the "at a glance" block; None when
    # the overview could not be read. Keys: science, culture, gold,
    # gold_per_turn, faith, favor, favor_per_turn, cities, population, score.
    glance: dict[str, Any] | None = None
    timings: list[QueryTiming] = field(default_factory=list)
    gathered_at: float = 0.0

    def card(self, card_id: str) -> BriefCard | None:
        return next((c for c in self.cards if c.id == card_id), None)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {many or word + 's'}"


# Which domain glyph a blocker gets, by a word in its type name.
_BLOCKER_ICONS = (
    ("PRODUCTION", "production"),
    ("RESEARCH", "science"),
    ("CIVIC", "culture"),
    ("GOVERNMENT", "culture"),
    ("UNIT", "military"),
    ("CITY_RANGE_ATTACK", "military"),
    ("PILLAGE", "military"),
    ("RAZE", "military"),
    ("WORLD_CONGRESS", "diplomacy"),
    ("DIPLOMACY", "diplomacy"),
    ("INFLUENCE", "diplomacy"),
    ("REBELLION", "loyalty"),
)


def blocker_icon(blocking_type: str) -> str:
    return next((icon for word, icon in _BLOCKER_ICONS if word in blocking_type), "")


def blocker_label(blocking_type: str, message: str = "") -> str:
    """A blocker in the player's words.

    Types this table does not know fall back to the game's own notification
    text, then to the type name.
    """
    known = BLOCKER_LABELS.get(blocking_type)
    if known:
        return known
    if message.strip():
        return message.strip()
    words = blocking_type.removeprefix("ENDTURN_BLOCKING_").replace("_", " ")
    return words.capitalize() or "Something is blocking the turn"


def hex_distance(x1: int, y1: int, x2: int, y2: int, width: int = 0) -> int:
    """Tiles between two plots (odd-row offset grid, wrapping east-west)."""

    def cube(x: int, y: int) -> tuple[int, int]:
        return x - (y - (y & 1)) // 2, y

    best = None
    for shift in (0, width, -width) if width else (0,):
        q1, r1 = cube(x1, y1)
        q2, r2 = cube(x2 + shift, y2)
        dq, dr = q1 - q2, r1 - r2
        d = max(abs(dq), abs(dr), abs(dq + dr))
        best = d if best is None else min(best, d)
    return best or 0


def _unit_name(unit_type: str) -> str:
    return unit_type.removeprefix("UNIT_").replace("_", " ").title()


# --- cards from parsed data (pure) -----------------------------------------


def blockers_card(blockers: list[tuple[str, str]]) -> BriefCard:
    card = BriefCard("blockers", CARD_TITLES["blockers"], QUIET)
    if not blockers:
        card.summary = "Nothing is blocking the turn."
        return card
    card.status = ATTENTION
    card.summary = plural(len(blockers), "thing") + " to deal with"
    for blocking_type, message in blockers:
        card.items.append(
            BriefItem(
                blocker_label(blocking_type, message),
                tone="bad",
                icon=blocker_icon(blocking_type),
            )
        )
    return card


def cities_card(empire: queries.EmpireBrief) -> BriefCard:
    card = BriefCard("cities", CARD_TITLES["cities"], QUIET)
    idle = [c for c in empire.cities if not c.producing]
    soon = [c for c in empire.cities if c.producing and 0 <= c.turns_left <= SOON_TURNS]
    if len(idle) > MAX_IDLE_ROWS:
        # A long list of names is not glanceable: one row, names beneath.
        card.items.append(
            BriefItem(
                f"{len(idle)} cities are building nothing",
                ", ".join(c.name for c in idle),
                tone="bad",
                icon="production",
            )
        )
    else:
        for c in idle:
            card.items.append(
                BriefItem(
                    f"{c.name} is building nothing",
                    tone="bad",
                    icon="production",
                    x=c.x,
                    y=c.y,
                )
            )
    for c in sorted(soon, key=lambda c: c.turns_left):
        when = "this turn" if c.turns_left <= 1 else f"in {c.turns_left} turns"
        card.items.append(
            BriefItem(
                f"{c.name} finishes {c.producing} {when}",
                icon="production",
                x=c.x,
                y=c.y,
            )
        )
    if card.items:
        card.status = ATTENTION
        parts = []
        if idle:
            parts.append(plural(len(idle), "city", "cities") + " idle")
        if soon:
            parts.append(f"{len(soon)} finishing soon")
        card.summary = ", ".join(parts)
    elif empire.cities:
        card.summary = (
            f"{plural(len(empire.cities), 'city', 'cities')} building, "
            "none finishing within two turns."
        )
    else:
        card.summary = "You have no cities yet."
    return card


def research_card(empire: queries.EmpireBrief) -> BriefCard:
    card = BriefCard("research", CARD_TITLES["research"], QUIET)
    running = []
    for kind, icon, name, turns in (
        ("technology", "science", empire.research, empire.research_turns),
        ("civic", "culture", empire.civic, empire.civic_turns),
    ):
        if not name:
            card.items.append(BriefItem(f"No {kind} chosen", tone="bad", icon=icon))
        elif 0 <= turns <= SOON_TURNS:
            when = "this turn" if turns <= 1 else f"in {turns} turns"
            card.items.append(BriefItem(f"{name} completes {when}", icon=icon))
            running.append(f"{name}, {plural(turns, 'turn')}")
        else:
            running.append(f"{name}, {plural(turns, 'turn')}" if turns >= 0 else name)
    card.summary = " · ".join(running) or "Nothing is being researched."
    if card.items:
        card.status = ATTENTION
    return card


def threats_from_scan(
    scan: list[lq.ThreatInfo], empire: queries.EmpireBrief, map_width: int = 0
) -> list[Threat]:
    """Hostile units in view within THREAT_RADIUS tiles of one of your cities.

    The scan only reports units on tiles the player can see right now.
    "Hostile" is barbarians and anyone you are at war with.
    """
    hostile = set(empire.at_war_with) | {BARBARIAN_PLAYER}
    out: list[Threat] = []
    for t in scan:
        if t.owner_id not in hostile or not empire.cities:
            continue
        city = min(
            empire.cities,
            key=lambda c: hex_distance(c.x, c.y, t.x, t.y, map_width),
        )
        distance = hex_distance(city.x, city.y, t.x, t.y, map_width)
        if distance <= THREAT_RADIUS:
            out.append(
                Threat(
                    t.x,
                    t.y,
                    _unit_name(t.unit_type),
                    t.owner_name,
                    t.hp,
                    t.max_hp,
                    city.name,
                    distance,
                )
            )
    out.sort(key=lambda t: t.distance)
    return out


def threats_card(threats: list[Threat]) -> BriefCard:
    card = BriefCard("threats", CARD_TITLES["threats"], QUIET)
    if not threats:
        card.summary = (
            f"No hostile units in sight within {THREAT_RADIUS} tiles of a city."
        )
        return card
    card.status = ATTENTION
    card.summary = plural(len(threats), "hostile unit") + " in sight"
    for t in threats:
        where = (
            f"next to {t.city}"
            if t.distance <= 1
            else f"{t.distance} tiles from {t.city}"
        )
        hurt = f"{t.hp}/{t.max_hp} HP" if t.hp < t.max_hp else ""
        card.items.append(
            BriefItem(
                f"{t.owner} {t.unit} {where}",
                hurt,
                tone="bad" if t.distance <= 2 else "warn",
                icon="military",
                x=t.x,
                y=t.y,
            )
        )
    return card


def _number(value: float) -> str:
    """12, 12.5, 1,250: no trailing .0 and no sign."""
    value = abs(value)
    return f"{value:,.0f}" if value >= 1000 or value == int(value) else f"{value:,.1f}"


def player_message(f: turn_checks.Finding) -> tuple[str, str]:
    """A finding in a player's words: (what is happening, what to do or "").

    The same facts ``turn_checks.agent_message`` words for an agent, said
    calmly: sentence case, no capitals for emphasis, no exclamation marks,
    no instructions to call tools.
    """
    d = f.facts
    k = f.kind
    if k == "loyalty_crisis":
        return (
            f"{d['city']} is losing {_number(d['per_turn'])} loyalty a turn and is "
            f"down to {d['loyalty']:.0f}. It revolts in about "
            f"{plural(d['turns_left'], 'turn')}.",
            "A governor or a garrison there would steady it.",
        )
    if k == "loyalty_warning":
        return (
            f"{d['city']} is down to {d['loyalty']:.0f} loyalty and still falling, "
            f"{_number(d['per_turn'])} a turn.",
            "",
        )
    if k == "resource_cap":
        return (
            f"{d['resource'].capitalize()} is full at {d['cap']}, so the "
            f"{d['net']} a turn you gain is going to waste.",
            "Spend some or trade it away.",
        )
    if k == "deficit":
        return (
            f"You are losing {_number(d['per_turn'])} gold a turn with "
            f"{_number(d['gold'])} in the treasury. It runs out in about "
            f"{plural(d['turns_left'], 'turn')}.",
            "",
        )
    if k == "idle_trade":
        return (
            f"{plural(d['idle'], 'trade route slot')} unused",
            "Send an idle Trader, or build one.",
        )
    if k == "science_rank":
        return (
            f"Your science, {_number(d['science'])} a turn, ranks {d['rank']} of "
            f"{d['of']}. {d['leader']} leads with {_number(d['leader_science'])}.",
            "",
        )
    if k == "military_gap":
        return (
            f"{d['civ']}'s army is {d['theirs'] / d['ours']:.1f} times the strength "
            f"of yours ({d['theirs']:,} to {d['ours']:,}).",
            "",
        )
    if k == "religious_imminent":
        return (
            f"{d['civ']}'s {d['religion']} is now the majority religion in all "
            f"{d['total']} civilizations, which wins a religious victory.",
            "",
        )
    if k == "religious_threat":
        return (
            f"{d['civ']}'s {d['religion']} is the majority religion in {d['count']} "
            f"of {d['total']} civilizations, one short of a religious victory.",
            "",
        )
    if k == "diplomatic_imminent":
        return (
            f"{d['civ']} has {d['points']} of 20 diplomatic victory points, "
            "enough to win.",
            "",
        )
    if k == "diplomatic_close":
        return (
            f"{d['civ']} has {d['points']} of 20 diplomatic victory points and "
            "wins the moment it reaches 20.",
            "Vote to take points off it at the next World Congress.",
        )
    if k in ("diplomatic_threat", "diplomatic_race"):
        return (
            f"{d['civ']} has {d['points']} of 20 diplomatic victory points.",
            "",
        )
    if k == "science_imminent" and d["done"] >= d["needed"]:
        return f"{d['civ']} has finished all {d['needed']} space race projects.", ""
    if k == "science_imminent":
        return (
            f"{d['civ']} has finished {d['done']} of {d['needed']} space race "
            "projects, one short of a science victory.",
            "",
        )
    if k == "science_race":
        return (
            f"{d['civ']} has finished {d['done']} of {d['needed']} space race "
            "projects.",
            "",
        )
    raise ValueError(f"unknown finding kind {k!r}")


# Which glyph a finding's row gets.
_FINDING_ICONS = {
    "loyalty_crisis": "loyalty",
    "loyalty_warning": "loyalty",
    "resource_cap": "production",
    "deficit": "trade",
    "idle_trade": "trade",
    "science_rank": "science",
    "military_gap": "military",
}


def _tone(priority: int) -> str:
    return {1: "bad", 2: "warn"}.get(priority, "info")


def _finding_item(f: turn_checks.Finding, icon: str = "") -> BriefItem:
    text, advice = player_message(f)
    return BriefItem(
        text,
        advice,
        tone=_tone(f.priority),
        icon=icon or _FINDING_ICONS.get(f.kind, ""),
    )


def trade_card(findings: list[turn_checks.Finding]) -> BriefCard:
    card = BriefCard(
        "trade",
        CARD_TITLES["trade"],
        QUIET,
        note="Routes about to finish are not tracked yet, only unused capacity.",
    )
    idle = [f for f in findings if f.kind == "idle_trade"]
    if not idle:
        card.summary = "Every trade route slot is in use."
        return card
    card.status = ATTENTION
    for f in idle:
        card.summary = f"{f.facts['active']} of {f.facts['capacity']} routes running"
        card.items.append(_finding_item(f))
    return card


def empire_card(report: turn_checks.WarningReport) -> BriefCard:
    card = BriefCard(
        "empire",
        CARD_TITLES["empire"],
        QUIET,
        note="Strategic resources at their cap are not checked yet.",
    )
    rest = [f for f in report.findings if f.kind != "idle_trade"]
    missing = []
    if report.overview is None:
        missing.append("treasury")
    if report.rivals_ok is False or (report.rivals_ok and report.overview is None):
        missing.append("rivals")
    if missing:
        message = "Could not check " + " or ".join(missing) + "."
        if not rest:
            return unavailable_card("empire", message)
        # Keep actionable warnings even when another check failed.
        card.items.append(BriefItem(text=message, tone="warn"))
    if not rest:
        card.summary = (
            "No loyalty, treasury or military warnings."
            if report.rivals_ok
            else "No loyalty or treasury warnings."
        )
        return card
    card.status = ATTENTION
    card.summary = plural(len(rest), "warning")
    for f in sorted(rest, key=lambda f: f.priority):
        card.items.append(_finding_item(f))
    return card


def victory_card(findings: list[turn_checks.Finding]) -> BriefCard:
    card = BriefCard("victory", CARD_TITLES["victory"], QUIET)
    if not findings:
        card.summary = "No rival you have met is close to winning."
        return card
    urgent = [f for f in findings if f.priority <= 1]
    card.status = ATTENTION if urgent else QUIET
    card.summary = (
        plural(len(urgent), "rival") + " close to winning"
        if urgent
        else "Rivals are making progress, none close yet."
    )
    for f in sorted(findings, key=lambda f: f.priority):
        card.items.append(_finding_item(f, "victory"))
    return card


def glance_from_overview(ov: lq.GameOverview) -> dict[str, Any]:
    """The empire's totals for the "at a glance" block."""
    return {
        "science": round(ov.science_yield, 1),
        "culture": round(ov.culture_yield, 1),
        "gold": round(ov.gold),
        "gold_per_turn": round(ov.gold_per_turn, 1),
        "faith": round(ov.faith),
        "favor": ov.diplomatic_favor,
        "favor_per_turn": ov.favor_per_turn,
        "cities": ov.num_cities,
        "population": ov.total_population,
        "score": ov.score,
    }


def city_rows(empire: queries.EmpireBrief) -> list[dict[str, Any]]:
    """Your cities for the page: the capital, then the largest first."""
    ordered = sorted(empire.cities, key=lambda c: (not c.capital, -c.population))
    return [
        {
            "name": c.name,
            "x": c.x,
            "y": c.y,
            "population": c.population,
            "capital": c.capital,
            "producing": c.producing,
            "turns_left": c.turns_left,
        }
        for c in ordered
    ]


def unavailable_card(card_id: str, error: str) -> BriefCard:
    return BriefCard(
        card_id,
        CARD_TITLES[card_id],
        UNAVAILABLE,
        summary="Could not read this from the game just now.",
        note=error[:200],
    )


def _snapshot_for_warnings(empire: queries.EmpireBrief) -> lq.TurnSnapshot:
    """The part of a turn snapshot the empire warnings read: city loyalty.

    Stockpiles are left empty, so the resource-cap warning never fires here.
    """
    return lq.TurnSnapshot(
        turn=empire.turn,
        units={},
        cities={
            c.city_id: lq.CitySnapshot(
                city_id=c.city_id,
                name=c.name,
                population=c.population,
                currently_building=c.producing,
                loyalty=c.loyalty,
                loyalty_per_turn=c.loyalty_per_turn,
            )
            for c in empire.cities
        },
        current_research=empire.research,
        current_civic=empire.civic,
    )


# --- gathering (talks to the game) -----------------------------------------


class BriefBuilder:
    """Gathers a brief with a handful of short, timed, read-only calls."""

    def __init__(self, gs: GameState) -> None:
        self.gs = gs

    async def _timed(
        self, timings: list[QueryTiming], name: str, fn: Callable[[], Awaitable[Any]]
    ) -> tuple[Any, str]:
        """Run one query. Returns (result, error); connection loss propagates."""
        start = time.monotonic()
        try:
            result = await fn()
        except (ConnectionError, OSError):
            raise
        except Exception as e:  # a Lua error or a reply we could not parse
            ms = int((time.monotonic() - start) * 1000)
            log.warning("Co-pilot query %s failed: %s", name, e)
            timings.append(QueryTiming(name, ms, False, str(e)[:200]))
            return None, str(e)
        timings.append(QueryTiming(name, int((time.monotonic() - start) * 1000), True))
        return result, ""

    async def empire(self, tick: queries.Tick | None = None) -> queries.EmpireBrief:
        lines = await self.gs.conn.execute_write(queries.build_empire_query())
        empire = queries.parse_empire(lines)
        if tick and (empire.player_id, empire.turn, empire.seed) != (
            tick.player_id,
            tick.turn,
            tick.seed,
        ):
            raise ValueError("Game changed while reading the empire")
        return empire

    async def threats(self) -> list[lq.ThreatInfo]:
        lines = await self.gs.conn.execute_read(lq.build_threat_scan_query())
        scan = lq.parse_threat_scan_response(lines)
        if ("THREATS_END" if scan else "NO_THREATS") not in lines:
            raise ValueError("Incomplete threat scan")
        return scan

    async def tick(self) -> queries.Tick | None:
        lines = await self.gs.conn.execute_read(queries.build_tick_query(), timeout=3.0)
        return queries.parse_tick(lines)

    async def install_hooks(self) -> tuple[str, int] | None:
        lines = await self.gs.conn.execute_write(
            queries.build_install_hooks(), timeout=3.0
        )
        return queries.parse_install_hooks(lines)

    async def map(self) -> queries.MapData | None:
        lines = await self.gs.conn.execute_read(
            queries.build_map_query(fog.full_knowledge())
        )
        return queries.parse_map(lines)

    async def gather(
        self,
        previous: Brief | None = None,
        *,
        full: bool = True,
        tick: queries.Tick | None = None,
    ) -> Brief:
        """Build a brief.

        ``full`` runs every query; it is for a new turn. Otherwise only the
        things the player changes while taking their turn are re-read
        (blockers, production, research) and the other cards are carried
        over from ``previous``.
        """
        brief = Brief(gathered_at=time.time())
        timings = brief.timings
        cards: dict[str, BriefCard] = {}
        if previous is not None and not full:
            cards = {c.id: c for c in previous.cards}
            brief.threats = previous.threats
            brief.glance = previous.glance

        empire, err = await self._timed(timings, "empire", lambda: self.empire(tick))
        if empire is None:
            # Never combine a previous game's identity with a new tick.
            brief.cards = [unavailable_card(i, err) for i in CARD_ORDER]
            brief.threats = []
            brief.glance = None
            return brief
        else:
            brief.turn, brief.era = empire.turn, empire.era
            brief.civ, brief.leader = empire.civ, empire.leader
            brief.civ_type, brief.turn_active = empire.civ_type, empire.turn_active
            brief.cities = city_rows(empire)
            cards["cities"] = cities_card(empire)
            cards["research"] = research_card(empire)

        blockers, err = await self._timed(
            timings,
            "blockers",
            lambda: turn_checks.read_end_turn_blockers(self.gs, strict=True),
        )
        cards["blockers"] = (
            unavailable_card("blockers", err)
            if blockers is None
            else blockers_card(blockers)
        )

        if full:
            scan, err = await self._timed(timings, "threats", self.threats)
            if scan is None or empire is None:
                cards["threats"] = unavailable_card("threats", err)
            else:
                brief.threats = threats_from_scan(scan, empire, empire.width)
                cards["threats"] = threats_card(brief.threats)

            snap = _snapshot_for_warnings(empire) if empire is not None else None
            warned, err = await self._timed(
                timings,
                "empire_warnings",
                lambda: turn_checks.empire_warning_findings(self.gs, snap),
            )
            if warned is None:
                cards["trade"] = unavailable_card("trade", err)
                cards["empire"] = unavailable_card("empire", err)
            else:
                cards["trade"] = (
                    trade_card(warned.findings)
                    if warned.trade_ok
                    else unavailable_card("trade", "Trade capacity unavailable.")
                )
                cards["empire"] = empire_card(warned)
                if warned.overview:
                    brief.glance = glance_from_overview(warned.overview)
                if (
                    not warned.trade_ok
                    or not warned.overview
                    or warned.rivals_ok is False
                ):
                    timings[-1].ok = False
                    timings[-1].error = "Some empire checks were unavailable."

            victory, err = await self._timed(
                timings,
                "victory_proximity",
                lambda: turn_checks.victory_proximity_findings(self.gs, strict=True),
            )
            cards["victory"] = (
                unavailable_card("victory", err)
                if victory is None
                else victory_card(victory)
            )

        brief.cards = [cards[i] for i in CARD_ORDER if i in cards]
        return brief
