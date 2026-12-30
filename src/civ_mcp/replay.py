"""Replay log reader — one capture format, several ways to read it.

``replay_{game}_{run}.jsonl`` is an append-only change log: one JSON record
per captured turn. A record is either a keyframe (complete state) or a delta
against the record before it. Standard library only, so notebooks and scripts
can import it without the MCP server's dependencies.

Record::

    {"v": 1, "turn": 42, "key": false, "me": 0, "ts": 1776451898.3,
     "units":  {"set": {"0:65536": [type, x, y, hp, ...]}, "del": ["3:131073"]},
     "tiles":  {"set": {"1234": [feature, resource, ...]}, "del": []},
     "cities": {...}, "players": {...}, "routes": {...}, "wars": {...},
     "events": [[seq, turn, "UnitMoved", ...raw args], ...]}

Keyframes add ``grid`` ([w, h]), ``fields`` (field names per kind), ``defs``
(index -> type name per game table) and ``static`` (per-tile terrain).

Entity keys are stable for the life of the entity: ``pid:unitId`` for units,
``pid:cityId`` for cities, the row-major tile index (``y * w + x``) for
tiles, ``originPid:traderUnitId`` for trade routes and ``pidA:pidB`` for wars.
A captured city is a new entity under its new owner; join on x,y.

Ways to read it:

* playback        ``for state in states(records)`` — full state turn by turn
* seek            ``state_at(records, turn)``
* change log      ``changes(records, "tiles")`` — one row per add/change/remove
* entity history  ``timeline(records, "units", "0:65536")``
* turn x entity   ``presence(records, "units")`` — one row per entity per turn
* events          ``events(records)``

The last four yield flat dicts, ready for ``pandas.DataFrame`` or a parquet
export. A snapshot is taken at the start of the agent's turn, after the AI
players have moved: turn N's record holds everything that changed since the
start of turn N-1.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

# Field order per entity kind. The Lua in civ_mcp/lua/replay.py emits values
# in exactly this order; keyframes carry a copy so files are self-describing.
FIELDS: dict[str, tuple[str, ...]] = {
    "players": (
        "civ",
        "leader",
        "major",
        "barbarian",
        "alive",
        "cs_type",
        "color_primary",
        "color_secondary",
    ),
    "tiles": (
        "feature",
        "resource",
        "improvement",
        "improvement_pillaged",
        "district",
        "district_flags",  # 1 = complete, 2 = pillaged
        "wonder",
        "owner",
        "route",
        "visibility",  # local player: 0 hidden, 1 revealed, 2 visible
    ),
    "units": (
        "type",
        "x",
        "y",
        "hp",
        "max_hp",
        "formation",
        "level",
        "religion",
        "great_person",
    ),
    "cities": (
        "x",
        "y",
        "pop",
        "name",
        "capital",
        "original_owner",
        "religion",
        "loyalty",
        "garrison_hp",
        "garrison_max",
        "wall_hp",
        "wall_max",
        "occupied",
    ),
    "routes": ("origin_city", "dest_player", "dest_city"),
    "wars": ("at_war",),
}

KINDS: tuple[str, ...] = tuple(FIELDS)

# Stride-4 layout of the keyframe ``static`` array, row-major.
STATIC_FIELDS: tuple[str, ...] = ("terrain", "flags", "river", "continent")
# flags bits: 1 hills, 2 mountain, 4 water, 8 lake, 16 coastal land
# river bits: 1 W edge, 2 NW edge, 4 NE edge, 8 any river on the tile

# A tile absent from ``tiles`` is in this state.
EMPTY_TILE: tuple[int, ...] = (-1, -1, -1, 0, -1, 0, -1, -1, -1, 0)

# Which game table (``defs``) each indexed field refers to.
DEF_TABLES: dict[tuple[str, str], str] = {
    ("tiles", "feature"): "features",
    ("tiles", "resource"): "resources",
    ("tiles", "improvement"): "improvements",
    ("tiles", "district"): "districts",
    ("tiles", "wonder"): "wonders",
    ("tiles", "route"): "routes",
    ("units", "type"): "units",
    ("units", "religion"): "religions",
    ("units", "great_person"): "great_people",
    ("cities", "religion"): "religions",
}


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def load(path: str | Path, raw: bool = False) -> list[dict[str, Any]]:
    """Read a replay file.

    A line that does not parse (a torn write) is skipped. A torn final line
    costs nothing. One in the middle of the file is a missing record, and the
    deltas after it depend on it, so they are skipped too, up to the next
    keyframe: a gap in the timeline instead of a wrong state.

    By default the result is also run through ``canonical`` so reloads of an
    earlier save do not leave an abandoned branch in the timeline.
    ``raw=True`` returns every readable record, in file order, as written.
    """
    records: list[dict[str, Any]] = []
    broken = False  # a record is missing since the last keyframe
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                rec = None
            if not (isinstance(rec, dict) and "turn" in rec):
                broken = True
                continue
            if broken and not raw:
                if not rec.get("key"):
                    continue
                broken = False
            records.append(rec)
    return records if raw else canonical(records)


def canonical(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop records superseded by a reload.

    Loading a save wipes the game's Lua state, so the next record is always a
    keyframe. When that keyframe's turn is not after the turns already
    recorded, the game was rolled back (or the same turn re-captured) and the
    earlier records from that turn on describe a branch that no longer
    exists. Leading deltas with no keyframe before them are dropped too.
    """
    out: list[dict[str, Any]] = []
    for rec in records:
        if rec.get("key"):
            while out and out[-1]["turn"] >= rec["turn"]:
                out.pop()
        elif not out:
            continue
        out.append(rec)
    return out


# ---------------------------------------------------------------------------
# State reconstruction
# ---------------------------------------------------------------------------


class ReplayState:
    """Complete game state at one turn, built by applying records in order."""

    def __init__(self) -> None:
        self.turn: int = -1
        self.local_player: int = -1
        self.grid: tuple[int, int] = (0, 0)
        self.defs: dict[str, dict[str, str]] = {}
        self.static: list[int] = []
        self.entities: dict[str, dict[str, list]] = {k: {} for k in KINDS}
        self.events: list[list] = []  # events carried by the latest record

    def apply(self, record: dict[str, Any]) -> ReplayState:
        """Apply one record in place and return self."""
        if record.get("key"):
            self.entities = {k: {} for k in KINDS}
            if "grid" in record:
                self.grid = (record["grid"][0], record["grid"][1])
            if record.get("defs"):
                self.defs = record["defs"]
            if record.get("static"):
                self.static = record["static"]
        self.turn = record["turn"]
        self.local_player = record.get("me", self.local_player)
        for kind in KINDS:
            section = record.get(kind)
            if not section:
                continue
            bucket = self.entities[kind]
            for key in section.get("del", ()):
                bucket.pop(key, None)
            bucket.update(section.get("set", {}))
        self.events = record.get("events", [])
        return self

    def copy(self) -> ReplayState:
        """Independent copy (entity value lists are shared, never mutated)."""
        other = ReplayState()
        other.turn = self.turn
        other.local_player = self.local_player
        other.grid = self.grid
        other.defs = self.defs
        other.static = self.static
        other.entities = {k: dict(v) for k, v in self.entities.items()}
        other.events = self.events
        return other

    # -- convenience accessors ---------------------------------------------

    def get(self, kind: str, key: str | int) -> dict[str, Any] | None:
        """One entity as a field dict, or None if it does not exist."""
        values = self.entities[kind].get(str(key))
        if values is None:
            if kind == "tiles":
                return dict(zip(FIELDS["tiles"], EMPTY_TILE))
            return None
        return dict(zip(FIELDS[kind], values))

    def tile_xy(self, key: str | int) -> tuple[int, int]:
        idx = int(key)
        return idx % self.grid[0], idx // self.grid[0]

    def tile_index(self, x: int, y: int) -> int:
        return y * self.grid[0] + x

    def terrain(self, x: int, y: int) -> dict[str, int] | None:
        """Static terrain fields for a tile."""
        i = self.tile_index(x, y) * len(STATIC_FIELDS)
        cell = self.static[i : i + len(STATIC_FIELDS)]
        if len(cell) < len(STATIC_FIELDS):
            return None
        return dict(zip(STATIC_FIELDS, cell))

    def name(self, kind: str, field: str, index: int) -> str | None:
        """Type name for an indexed field value, e.g. ("units", "type", 3)."""
        table = DEF_TABLES.get((kind, field))
        if table is None:
            return None
        return self.defs.get(table, {}).get(str(index))


def states(
    records: Iterable[dict[str, Any]], copy: bool = False
) -> Iterator[ReplayState]:
    """Yield the state after each record — the playback path.

    The same ``ReplayState`` object is updated and re-yielded unless
    ``copy=True``; pass that if you keep states beyond the loop body.
    """
    state = ReplayState()
    for rec in records:
        state.apply(rec)
        yield state.copy() if copy else state


def state_at(records: Iterable[dict[str, Any]], turn: int) -> ReplayState | None:
    """State at the start of ``turn``: the latest record at or before it."""
    state = ReplayState()
    applied = False
    for rec in records:
        if rec["turn"] > turn:
            break
        state.apply(rec)
        applied = True
    return state if applied else None


# ---------------------------------------------------------------------------
# Flat projections
# ---------------------------------------------------------------------------


def _row(kind: str, turn: int, key: str, values: list | None) -> dict[str, Any]:
    row: dict[str, Any] = {"turn": turn, "key": key}
    if values is not None:
        row.update(zip(FIELDS[kind], values))
    return row


def changes(records: Iterable[dict[str, Any]], kind: str) -> Iterator[dict[str, Any]]:
    """One row per entity change: ``op`` is "set" (added or changed) or "del".

    Keyframes are diffed against the state before them, so a keyframe after a
    server restart does not show up as every entity changing at once.
    """
    current: dict[str, list] = {}
    for rec in records:
        turn = rec["turn"]
        section = rec.get(kind) or {}
        new_set: dict[str, list] = section.get("set", {})
        if rec.get("key"):
            removed = [k for k in current if k not in new_set]
        else:
            removed = [k for k in section.get("del", ()) if k in current]
        for key in removed:
            del current[key]
            yield {**_row(kind, turn, key, None), "op": "del"}
        for key, values in new_set.items():
            if current.get(key) != values:
                current[key] = values
                yield {**_row(kind, turn, key, values), "op": "set"}


def timeline(
    records: Iterable[dict[str, Any]], kind: str, key: str | int
) -> list[dict[str, Any]]:
    """Every change to one entity, in order."""
    key = str(key)
    return [row for row in changes(records, kind) if row["key"] == key]


def presence(
    records: Iterable[dict[str, Any]], kind: str, fill_tiles: bool = False
) -> Iterator[dict[str, Any]]:
    """One row per entity per captured turn (the turn x entity table).

    For tiles the log only holds tiles that differ from ``EMPTY_TILE``, and
    by default so does this: a tile that is empty, unowned and unseen on a
    turn has no row for it. ``fill_tiles=True`` gives the full grid instead,
    every tile index on every turn in index order with ``EMPTY_TILE`` values
    where nothing is stored — width x height rows per turn, so it is large;
    ``changes`` is usually the better table for tiles.
    """
    for state in states(records):
        stored = state.entities[kind]
        if kind == "tiles" and fill_tiles:
            empty = list(EMPTY_TILE)
            for idx in range(state.grid[0] * state.grid[1]):
                key = str(idx)
                yield _row(kind, state.turn, key, stored.get(key, empty))
        else:
            for key, values in stored.items():
                yield _row(kind, state.turn, key, values)


def events(records: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """One row per in-game event, in firing order.

    ``turn`` is the game turn the event fired in; ``captured_turn`` is the
    record that carried it (events during the AI phase of turn N are captured
    with turn N+1). ``args`` are the event handler's raw arguments.
    """
    for rec in records:
        for ev in rec.get("events", ()):
            yield {
                "seq": ev[0],
                "turn": ev[1],
                "captured_turn": rec["turn"],
                "event": ev[2],
                "args": ev[3:],
            }
