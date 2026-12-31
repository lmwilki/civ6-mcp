"""Which map pins belong to this server, and what a pin request turns into.

The game keeps one list of pins per player and does not record who placed
each one, so a tool that edits pins has to know which are its own. Two things
decide that, and both must hold:

* the pin's tile is recorded in ``~/.civ6-mcp/pins_{civ}_{seed}.json`` — the
  file this server writes when it places a pin (same game identity as the
  diary and telemetry files, without the run id: pins live in the save, so
  they outlast any one server session); and
* the pin's name still starts with the marker ``~`` that the server puts in
  front of every label.

Pin ids are recorded too, but only refreshed, never trusted: the game reuses
ids, and they are not known to survive a reload. Matching on tile + marker
gives the same answer whether or not the id moved. A player who renames a
pin and drops the ``~`` takes it over; a pin a player placed is never the
server's, even on a tile the server once used, unless they typed the marker
themselves.

Everything here is pure bookkeeping over ``lq.MapPin`` lists — no game
access — so it is tested without a game.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from civ_mcp import lua as lq
from civ_mcp.run_id import safe_filename_part

log = logging.getLogger(__name__)

PIN_DIR = Path.home() / ".civ6-mcp"
REGISTRY_VERSION = 1
MAX_KEY_LEN = 64
_REQUEST_FIELDS = {"x", "y", "label", "icon", "key"}


def registry_path(civ: str, seed: int, directory: Path | None = None) -> Path:
    return (directory or PIN_DIR) / (
        f"pins_{safe_filename_part(civ)}_{safe_filename_part(seed)}.json"
    )


# ---------------------------------------------------------------------------
# Tool input
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PinRequest:
    """One validated entry of ``set_map_pins(pins=[...])``."""

    x: int
    y: int
    label: str = ""
    icon: str = lq.DEFAULT_PIN_ICON
    key: str = ""  # stable name for the pin within a plan, e.g. "site-1/campus"

    @property
    def name(self) -> str:
        return lq.pin_name(self.label)


def clean_key(key: object) -> str:
    """Validate a plan key. Keys never reach the game, only the registry."""
    if key is None:
        return ""
    if not isinstance(key, str):
        raise ValueError(f"invalid key {key!r}: expected text")
    key = key.strip()
    if len(key) > MAX_KEY_LEN or any(ch < " " or ch == "\x7f" for ch in key):
        raise ValueError(
            f"invalid key {key!r}: at most {MAX_KEY_LEN} printable characters"
        )
    return key


def parse_pin_requests(raw: object) -> list[PinRequest]:
    """Turn tool input into requests, or raise one ``ValueError`` naming every
    problem. Nothing is sent to the game unless the whole batch is valid."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"pins is not valid JSON: {e}") from None
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise ValueError(
            'pins must be a list such as [{"x": 12, "y": 8, "label": "Campus +4", '
            '"icon": "ICON_DISTRICT_CAMPUS"}]'
        )
    if not raw:
        raise ValueError("pins is empty")
    if len(raw) > lq.MAX_PIN_BATCH:
        raise ValueError(
            f"{len(raw)} pins in one call; the limit is {lq.MAX_PIN_BATCH}"
        )
    requests: list[PinRequest] = []
    problems: list[str] = []
    tiles: dict[tuple[int, int], int] = {}
    keys: dict[str, int] = {}
    for i, item in enumerate(raw):
        where = f"pins[{i}]"
        if not isinstance(item, dict):
            problems.append(f"{where}: expected an object with x, y, label, icon")
            continue
        unknown = sorted(set(map(str, item)) - _REQUEST_FIELDS)
        if unknown:
            problems.append(
                f"{where}: unknown field(s) {', '.join(unknown)} "
                "(allowed: x, y, label, icon, key)"
            )
            continue
        try:
            x = lq.lua_int(item.get("x"), "x")
            y = lq.lua_int(item.get("y"), "y")
            if x < 0 or y < 0:
                raise ValueError(f"({x},{y}) is off the map")
            req = PinRequest(
                x=x,
                y=y,
                label=lq.sanitize_pin_label(item.get("label")),
                icon=lq.normalize_pin_icon(item.get("icon")),
                key=clean_key(item.get("key")),
            )
        except ValueError as e:
            problems.append(f"{where}: {e}")
            continue
        if (x, y) in tiles:
            problems.append(
                f"{where}: ({x},{y}) is already used by pins[{tiles[(x, y)]}] "
                "(one pin per tile)"
            )
            continue
        if req.key and req.key in keys:
            problems.append(
                f"{where}: key {req.key!r} is already used by pins[{keys[req.key]}]"
            )
            continue
        tiles[(x, y)] = i
        if req.key:
            keys[req.key] = i
        requests.append(req)
    if problems:
        raise ValueError("no pins were placed. " + "; ".join(problems))
    return requests


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


@dataclass
class OwnedPin:
    """A tile this server pinned. ``id`` is the pin id last seen there."""

    id: int
    x: int
    y: int
    key: str = ""


class PinRegistry:
    """The pins this server placed in one game, kept in a small JSON file."""

    def __init__(self, path: Path):
        self.path = path
        self.pins: list[OwnedPin] = []
        self._dirty = False

    @classmethod
    def for_game(
        cls, civ: str, seed: int, directory: Path | None = None
    ) -> PinRegistry:
        registry = cls(registry_path(civ, seed, directory))
        registry.load()
        return registry

    # -- persistence -------------------------------------------------------

    def load(self) -> None:
        """Read the file. A missing or unreadable file means "owns nothing"."""
        self.pins = []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            for row in data["pins"]:
                self.pins.append(
                    OwnedPin(
                        id=int(row["id"]),
                        x=int(row["x"]),
                        y=int(row["y"]),
                        key=str(row.get("key") or ""),
                    )
                )
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("Unreadable pin registry %s — treating as empty", self.path)
            self.pins = []
        self._dirty = False

    def save(self) -> None:
        """Write the file if anything changed (unique temp file + rename)."""
        if not self._dirty:
            return
        data = {
            "v": REGISTRY_VERSION,
            "pins": [
                {"id": p.id, "x": p.x, "y": p.y, **({"key": p.key} if p.key else {})}
                for p in sorted(self.pins, key=lambda p: (p.y, p.x))
            ],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(
            f"{self.path.stem}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            with open(tmp, "x", encoding="utf-8") as f:
                f.write(json.dumps(data, indent=1))
            os.replace(tmp, self.path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self._dirty = False

    # -- bookkeeping -------------------------------------------------------

    def at(self, x: int, y: int) -> OwnedPin | None:
        for p in self.pins:
            if p.x == x and p.y == y:
                return p
        return None

    def by_key(self, key: str) -> OwnedPin | None:
        if not key:
            return None
        for p in self.pins:
            if p.key == key:
                return p
        return None

    def record(self, pin_id: int, x: int, y: int, key: str = "") -> None:
        """Note that the pin on (x, y) is the server's. An empty ``key``
        keeps whatever key the tile already had."""
        if key:
            for other in self.pins:
                if other.key == key and (other.x, other.y) != (x, y):
                    other.key = ""
                    self._dirty = True
        entry = self.at(x, y)
        if entry is None:
            self.pins.append(OwnedPin(id=pin_id, x=x, y=y, key=key))
            self._dirty = True
            return
        if entry.id != pin_id or (key and entry.key != key):
            entry.id = pin_id
            entry.key = key or entry.key
            self._dirty = True

    def forget(self, x: int, y: int) -> None:
        kept = [p for p in self.pins if (p.x, p.y) != (x, y)]
        if len(kept) != len(self.pins):
            self.pins = kept
            self._dirty = True

    def owned(self, live: Sequence[lq.MapPin]) -> dict[tuple[int, int], OwnedPin]:
        """Tiles whose live pin is the server's: recorded here and still
        marked. Refreshes recorded ids (they can change across a reload).

        Entries with no matching live pin are kept: loading an earlier save
        hides a pin without deleting it, and it is the server's again when
        the later save comes back.
        """
        mine: dict[tuple[int, int], OwnedPin] = {}
        for pin in live:
            entry = self.at(pin.x, pin.y)
            if entry is None or not lq.is_marked_name(pin.name):
                continue
            if entry.id != pin.id:
                entry.id = pin.id
                self._dirty = True
            mine[(pin.x, pin.y)] = entry
        return mine


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------

MINE = "mine"  # recorded tile + marker
UNTRACKED = "untracked"  # marker, but not recorded for this game
PLAYER = "player"  # anything else


@dataclass
class ListedPin:
    pin: lq.MapPin
    owner: str
    key: str = ""


def classify(registry: PinRegistry, live: Sequence[lq.MapPin]) -> list[ListedPin]:
    owned = registry.owned(live)
    out: list[ListedPin] = []
    for pin in live:
        entry = owned.get((pin.x, pin.y))
        if entry is not None:
            out.append(ListedPin(pin, MINE, entry.key))
        elif lq.is_marked_name(pin.name):
            out.append(ListedPin(pin, UNTRACKED))
        else:
            out.append(ListedPin(pin, PLAYER))
    return out


# ---------------------------------------------------------------------------
# set_map_pins
# ---------------------------------------------------------------------------


@dataclass
class SetPlan:
    send: list[PinRequest] = field(default_factory=list)  # parallel to ``sets``
    sets: list[dict[str, Any]] = field(default_factory=list)  # build_set_pins input
    # (id, x, y, index of the set that must succeed first, or -1)
    removes: list[tuple[int, int, int, int]] = field(default_factory=list)
    remove_reasons: list[str] = field(default_factory=list)  # parallel to removes
    unchanged: list[tuple[PinRequest, lq.MapPin]] = field(default_factory=list)
    blocked: list[tuple[PinRequest, lq.MapPin]] = field(default_factory=list)
    off_map: list[PinRequest] = field(default_factory=list)

    @property
    def needs_game(self) -> bool:
        return bool(self.sets or self.removes)


def plan_set(
    registry: PinRegistry,
    listing: lq.MapPinList,
    requests: Sequence[PinRequest],
    prune_key_prefix: str = "",
) -> SetPlan:
    """Decide what to send for a batch of requests.

    * empty tile → create
    * tile holds the server's pin → update it (or nothing, if it already
      has that name and icon)
    * tile holds any other pin → blocked; the pin is left alone
    * a key that the server last used on a different tile → that old pin is
      removed once the new one is placed, so the keyed pin moves instead of
      duplicating (and stays put if the new tile is refused)
    * ``prune_key_prefix`` → the server's pins whose key starts with it and
      is not in this batch are removed (a plan that shrank)
    """
    plan = SetPlan()
    live = listing.pins
    owned = registry.owned(live)
    by_tile = {(p.x, p.y): p for p in live}
    targets = {(r.x, r.y) for r in requests}
    keys = {r.key for r in requests if r.key}

    # (request, index of its set or -1 when it needs none) for pins that
    # will exist on their tile after this call
    settled: list[tuple[PinRequest, int]] = []
    for req in requests:
        tile = (req.x, req.y)
        if listing.width and (req.x >= listing.width or req.y >= listing.height):
            plan.off_map.append(req)
            continue
        pin = by_tile.get(tile)
        if pin is None:
            expect = -1
        elif tile in owned:
            if pin.name == req.name and pin.icon == req.icon:
                plan.unchanged.append((req, pin))
                settled.append((req, -1))
                continue
            expect = pin.id
        else:
            plan.blocked.append((req, pin))
            continue
        settled.append((req, len(plan.send)))
        plan.send.append(req)
        plan.sets.append(
            {
                "x": req.x,
                "y": req.y,
                "name": req.name,
                "icon": req.icon,
                "expect_id": expect,
            }
        )

    def remove(tile: tuple[int, int], reason: str, dep: int = -1) -> None:
        pin = by_tile[tile]
        if all(r[0] != pin.id for r in plan.removes):
            plan.removes.append((pin.id, pin.x, pin.y, dep))
            plan.remove_reasons.append(reason)

    # A key last used on another tile: that pin goes, but only once its
    # replacement is in place. A request that cannot be placed moves nothing.
    for req, dep in settled:
        old = registry.by_key(req.key)
        if old is None:
            continue
        tile = (old.x, old.y)
        if tile != (req.x, req.y) and tile in owned and tile not in targets:
            remove(tile, f"{req.key} moved to ({req.x},{req.y})", dep)
    if prune_key_prefix:
        for tile, entry in owned.items():
            if (
                entry.key.startswith(prune_key_prefix)
                and entry.key not in keys
                and tile not in targets
            ):
                remove(tile, f"{entry.key} is no longer in the plan")
    return plan


@dataclass
class SetReport:
    """What ``set_map_pins`` did, for narration."""

    placed: list[tuple[PinRequest, lq.PinSet]] = field(default_factory=list)
    updated: list[tuple[PinRequest, lq.PinSet]] = field(default_factory=list)
    unchanged: list[tuple[PinRequest, lq.MapPin]] = field(default_factory=list)
    removed: list[tuple[lq.PinRemoval, str]] = field(default_factory=list)
    kept: list[tuple[lq.PinRemoval, str]] = field(default_factory=list)
    blocked: list[tuple[PinRequest, lq.MapPin]] = field(default_factory=list)
    failed: list[tuple[PinRequest, str]] = field(default_factory=list)
    width: int = 0
    height: int = 0
    incomplete: bool = False  # the game did not confirm the whole batch
    registry_error: str = ""  # the ownership file could not be written


def apply_set(
    registry: PinRegistry,
    plan: SetPlan,
    listing: lq.MapPinList,
    result: lq.PinBatchResult | None,
) -> SetReport:
    """Fold the game's answer into the registry and build the report."""
    report = SetReport(
        unchanged=list(plan.unchanged),
        blocked=list(plan.blocked),
        width=listing.width,
        height=listing.height,
    )
    for req in plan.off_map:
        report.failed.append(
            (req, f"off the map (map is {listing.width}x{listing.height})")
        )
    for req, pin in plan.unchanged:
        registry.record(pin.id, pin.x, pin.y, req.key)
    if result is not None:
        report.incomplete = not result.complete
        _apply_removals(registry, plan.removes, plan.remove_reasons, result, report)
        answered: set[int] = set()
        for s in result.sets:
            if not 0 <= s.index < len(plan.send):
                continue
            answered.add(s.index)
            req = plan.send[s.index]
            if s.ok:
                registry.record(s.id, s.x, s.y, req.key)
                (report.placed if s.created else report.updated).append((req, s))
            else:
                report.failed.append((req, _set_error(s, listing)))
        for i, req in enumerate(plan.send):
            if i not in answered:
                report.failed.append((req, "no answer from the game"))
    _save(registry, report)
    return report


def _save(registry: PinRegistry, report: SetReport | ClearReport) -> None:
    """Pins already changed in the game; a failed write must not hide that."""
    try:
        registry.save()
    except OSError as e:
        log.warning("Could not write pin registry %s: %s", registry.path, e)
        report.registry_error = f"{registry.path.name}: {e}"


def _set_error(s: lq.PinSet, listing: lq.MapPinList) -> str:
    if s.error == "OFF_MAP":
        return f"off the map ({s.detail or f'{listing.width}x{listing.height}'})"
    if s.error == "BAD_ICON":
        return f"icon {s.detail} does not exist in this game's ruleset"
    if s.error == "OCCUPIED":
        return f"the tile now holds another pin (#{s.detail}) — left alone"
    if s.error == "CREATE_FAILED":
        return "the game did not create a pin there"
    return f"{s.error} {s.detail}".strip()


def _apply_removals(
    registry: PinRegistry,
    removes: Sequence[tuple[int, ...]],
    reasons: Sequence[str],
    result: lq.PinBatchResult,
    report: SetReport | ClearReport,
) -> None:
    """Removal lines come back one per request, in order."""
    for i, removal in enumerate(result.removals):
        planned = removes[i] if i < len(removes) else None
        reason = reasons[i] if i < len(reasons) else ""
        if removal.status in ("OK", "GONE"):
            # deleted, or already gone: either way the tile is not ours now
            if planned is not None:
                registry.forget(planned[1], planned[2])
            if removal.status == "OK":
                report.removed.append((removal, reason))
        else:
            if removal.status in ("NOT_MINE", "MOVED") and planned is not None:
                registry.forget(planned[1], planned[2])
            report.kept.append((removal, removal.status))


# ---------------------------------------------------------------------------
# clear_map_pins
# ---------------------------------------------------------------------------


@dataclass
class ClearPlan:
    scope: str = MINE
    removes: list[tuple[int, int, int]] = field(default_factory=list)
    refused: list[lq.MapPin] = field(default_factory=list)  # asked for, not ours
    missing: list[int] = field(default_factory=list)  # ids with no pin


def plan_clear(
    registry: PinRegistry,
    listing: lq.MapPinList,
    scope: str = MINE,
    ids: Sequence[int] | None = None,
    key_prefix: str = "",
) -> ClearPlan:
    """Choose the pins to delete.

    ``scope="mine"`` (the default) can only ever select the server's own
    pins; ids naming other pins are refused. ``scope="all"`` is the explicit
    request to delete pins whoever placed them — every pin, or just ``ids``.
    ``key_prefix`` narrows to the server's pins whose key starts with it.
    """
    if scope not in (MINE, "all"):
        raise ValueError(f'scope must be "mine" or "all", not {scope!r}')
    plan = ClearPlan(scope=scope)
    owned = registry.owned(listing.pins)
    candidates = list(listing.pins)
    if ids is not None:
        wanted = [lq.lua_int(i, "pin id") for i in ids]
        live_ids = {p.id for p in candidates}
        plan.missing = [i for i in dict.fromkeys(wanted) if i not in live_ids]
        candidates = [p for p in candidates if p.id in set(wanted)]
    if key_prefix:
        candidates = [
            p
            for p in candidates
            if (p.x, p.y) in owned and owned[(p.x, p.y)].key.startswith(key_prefix)
        ]
    for pin in candidates:
        if scope == MINE and (pin.x, pin.y) not in owned:
            if ids is not None:
                plan.refused.append(pin)
            continue
        plan.removes.append((pin.id, pin.x, pin.y))
    if len(plan.removes) > lq.MAX_PIN_BATCH * 2:
        raise ValueError(
            f"{len(plan.removes)} pins to remove; the limit per call is "
            f"{lq.MAX_PIN_BATCH * 2} — pass ids to clear them in parts"
        )
    return plan


@dataclass
class ClearReport:
    scope: str = MINE
    removed: list[tuple[lq.PinRemoval, str]] = field(default_factory=list)
    kept: list[tuple[lq.PinRemoval, str]] = field(default_factory=list)
    refused: list[lq.MapPin] = field(default_factory=list)
    missing: list[int] = field(default_factory=list)
    players_pins_left: int = 0  # pins not ours that a "mine" clear left in place
    incomplete: bool = False
    registry_error: str = ""


def apply_clear(
    registry: PinRegistry,
    plan: ClearPlan,
    listing: lq.MapPinList,
    result: lq.PinBatchResult | None,
) -> ClearReport:
    report = ClearReport(
        scope=plan.scope, refused=list(plan.refused), missing=list(plan.missing)
    )
    if plan.scope == MINE:
        owned = registry.owned(listing.pins)
        report.players_pins_left = sum(
            1 for p in listing.pins if (p.x, p.y) not in owned
        )
    if result is not None:
        report.incomplete = not result.complete
        _apply_removals(registry, plan.removes, (), result, report)
    _save(registry, report)
    return report
