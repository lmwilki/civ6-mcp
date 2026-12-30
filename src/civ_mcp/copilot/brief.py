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
import re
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
    cities: list[dict[str, Any]] = field(default_factory=list)  # name, x, y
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


_SHOUT = re.compile(r"^[!\s]+")
_HEAD = re.compile(r"^([A-Z][A-Z ]+?)(?: (?:IMMINENT|THREAT|WARNING|CRISIS))?: ")


def _plain(message: str) -> str:
    """Take the agent-facing shouting out of an end_turn warning."""
    text = _SHOUT.sub("", message).strip()
    m = _HEAD.match(text)
    if m:
        text = text[: m.end()].capitalize() + text[m.end() :]
    return text


# check_empire_warnings' event categories -> the glyph for the row.
_WARNING_ICONS = {
    "city": "loyalty",
    "economy": "trade",
    "scoreboard": "science",
    "military": "military",
}


def _tone(priority: int) -> str:
    return {1: "bad", 2: "warn"}.get(priority, "info")


def trade_card(events: list[lq.TurnEvent]) -> BriefCard:
    card = BriefCard(
        "trade",
        CARD_TITLES["trade"],
        QUIET,
        note="Routes about to finish are not tracked yet, only unused capacity.",
    )
    idle = [e for e in events if e.message.startswith("IDLE TRADE ROUTE")]
    if not idle:
        card.summary = "Every trade route slot is in use."
        return card
    card.status = ATTENTION
    for e in idle:
        m = re.search(r"(\d+) unused.*\((\d+)/(\d+) active\)", e.message)
        if m:
            n, active, cap = int(m[1]), m[2], m[3]
            card.summary = f"{active} of {cap} routes running"
            card.items.append(
                BriefItem(
                    f"{plural(n, 'trade route slot')} unused",
                    "Send an idle Trader, or build one.",
                    tone="warn",
                    icon="trade",
                )
            )
        else:
            card.items.append(BriefItem(_plain(e.message), tone="warn", icon="trade"))
    return card


def empire_card(events: list[lq.TurnEvent]) -> BriefCard:
    card = BriefCard(
        "empire",
        CARD_TITLES["empire"],
        QUIET,
        note="Strategic resources at their cap are not checked yet.",
    )
    rest = [e for e in events if not e.message.startswith("IDLE TRADE ROUTE")]
    if not rest:
        card.summary = "No loyalty, treasury or military warnings."
        return card
    card.status = ATTENTION
    card.summary = plural(len(rest), "warning")
    for e in sorted(rest, key=lambda e: e.priority):
        card.items.append(
            BriefItem(
                _plain(e.message),
                tone=_tone(e.priority),
                icon=_WARNING_ICONS.get(e.category, ""),
            )
        )
    return card


def victory_card(events: list[lq.TurnEvent]) -> BriefCard:
    card = BriefCard("victory", CARD_TITLES["victory"], QUIET)
    if not events:
        card.summary = "No rival you have met is close to winning."
        return card
    urgent = [e for e in events if e.priority <= 1]
    card.status = ATTENTION if urgent else QUIET
    card.summary = (
        plural(len(urgent), "rival") + " close to winning"
        if urgent
        else "Rivals are making progress, none close yet."
    )
    for e in sorted(events, key=lambda e: e.priority):
        card.items.append(
            BriefItem(_plain(e.message), tone=_tone(e.priority), icon="victory")
        )
    return card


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

    async def empire(self) -> queries.EmpireBrief:
        lines = await self.gs.conn.execute_write(queries.build_empire_query())
        return queries.parse_empire(lines)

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
        self, previous: Brief | None = None, *, full: bool = True, map_width: int = 0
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

        empire, err = await self._timed(timings, "empire", self.empire)
        if empire is None:
            cards["cities"] = unavailable_card("cities", err)
            cards["research"] = unavailable_card("research", err)
            if previous is not None:
                brief.turn, brief.era = previous.turn, previous.era
                brief.civ, brief.leader = previous.civ, previous.leader
                brief.civ_type, brief.cities = previous.civ_type, previous.cities
        else:
            brief.turn, brief.era = empire.turn, empire.era
            brief.civ, brief.leader = empire.civ, empire.leader
            brief.civ_type, brief.turn_active = empire.civ_type, empire.turn_active
            brief.cities = [{"name": c.name, "x": c.x, "y": c.y} for c in empire.cities]
            cards["cities"] = cities_card(empire)
            cards["research"] = research_card(empire)

        blockers, err = await self._timed(
            timings, "blockers", lambda: turn_checks.read_end_turn_blockers(self.gs)
        )
        cards["blockers"] = (
            unavailable_card("blockers", err)
            if blockers is None
            else blockers_card(blockers)
        )

        if full:
            scan, err = await self._timed(timings, "threats", self.gs.get_threat_scan)
            if scan is None or empire is None:
                cards["threats"] = unavailable_card("threats", err)
            else:
                brief.threats = threats_from_scan(scan, empire, map_width)
                cards["threats"] = threats_card(brief.threats)

            snap = _snapshot_for_warnings(empire) if empire is not None else None
            warned, err = await self._timed(
                timings,
                "empire_warnings",
                lambda: turn_checks.check_empire_warnings(self.gs, snap),
            )
            if warned is None:
                cards["trade"] = unavailable_card("trade", err)
                cards["empire"] = unavailable_card("empire", err)
            else:
                cards["trade"] = trade_card(warned[0])
                cards["empire"] = empire_card(warned[0])

            victory, err = await self._timed(
                timings,
                "victory_proximity",
                lambda: turn_checks.check_victory_proximity(self.gs),
            )
            cards["victory"] = (
                unavailable_card("victory", err)
                if victory is None
                else victory_card(victory)
            )

        brief.cards = [cards[i] for i in CARD_ORDER if i in cards]
        return brief
