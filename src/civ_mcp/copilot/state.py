"""The display state: everything the co-pilot page shows.

One ``DisplayState`` lives in the daemon. Two things write to it: the
daemon's own game watcher (connection, game, brief, map, standing orders)
and the agent, through the HTTP API (panels, tile highlights, pinned
recommendations). The page only reads.

Every method that changes something bumps ``seq`` and calls the listeners,
which is how the event stream knows to push. A method that changes nothing
does neither, so repeating a call is free.

Snapshot shape (``snapshot()``; the map travels separately, see ``map``)::

    {
      "seq": 12,
      "connection": {"state": "connected" | "waiting" | "no_game",
                     "detail": "...", "via_broker": true},
      "game": {"civ": "Netherlands", "leader": "...", "civ_type": "...",
               "seed": 1, "game_id": "netherlands_1"} | null,
      "turn": 206 | null,
      "brief": {...} | null,            # copilot.brief.Brief.to_dict()
      "map_rev": 3,                     # bumps when GET /api/map changes
      "panels": [{"name", "title", "body", "items", "turn"}],
      "highlights": [{"x", "y", "label", "kind"}],
      "recommendations": [{"id", "title", "body", "tiles", "created_turn",
                           "ttl_turns", "turns_left"}],
      "orders": {...} | null,           # copilot.orders.StandingOrders.to_dict()
      "fog": "player_view"
    }

Agent content is kept in memory only: it does not survive a daemon restart,
and it is cleared when a different game is loaded.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from civ_mcp.copilot import fog

WAITING = "waiting"  # no broker or game to talk to
NO_GAME = "no_game"  # the game is up but at a menu or loading
CONNECTED = "connected"

HIGHLIGHT_KINDS = ("suggest", "warn", "danger", "info")
CLEAR_SCOPES = ("all", "panels", "highlights", "recommendations")

MAX_PANELS = 6
MAX_PANEL_ITEMS = 12
MAX_HIGHLIGHTS = 60
MAX_RECOMMENDATIONS = 8
MAX_TILES_PER_RECOMMENDATION = 12
MAX_TITLE = 80
MAX_BODY = 2000
MAX_ITEM = 200
MAX_LABEL = 24
MAX_NAME = 40
DEFAULT_TTL_TURNS = 3
MAX_TTL_TURNS = 100
_MAX_COORD = 512


def _text(value: Any, what: str, limit: int, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{what} is required")
    if len(value) > limit:
        raise ValueError(f"{what} is too long ({len(value)} characters, limit {limit})")
    return value


def _tile(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("each tile must be an object with x and y")
    try:
        x, y = raw["x"], raw["y"]
    except KeyError:
        raise ValueError("each tile needs x and y") from None
    for v in (x, y):
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v < _MAX_COORD:
            raise ValueError(f"tile coordinates must be whole numbers, got {v!r}")
    kind = raw.get("kind") or "info"
    return {
        "x": x,
        "y": y,
        "label": _text(raw.get("label"), "tile label", MAX_LABEL),
        "kind": kind if kind in HIGHLIGHT_KINDS else "info",
    }


def _tiles(raw: Any, limit: int) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("tiles must be a list")
    if len(raw) > limit:
        raise ValueError(f"too many tiles ({len(raw)}, limit {limit})")
    return [_tile(t) for t in raw]


class DisplayState:
    def __init__(self) -> None:
        self.seq = 0
        self.connection: dict[str, Any] = {
            "state": WAITING,
            "detail": "Looking for the game.",
            "via_broker": False,
        }
        self.game: dict[str, Any] | None = None
        self.turn: int | None = None
        self.brief: dict[str, Any] | None = None
        self.map: dict[str, Any] | None = None
        self.map_rev = 0
        self.panels: dict[str, dict[str, Any]] = {}
        self.highlights: list[dict[str, Any]] = []
        self.recommendations: list[dict[str, Any]] = []
        self.orders: dict[str, Any] | None = None
        self._next_rec = 1
        self._listeners: list[Callable[[], None]] = []

    # -- plumbing ------------------------------------------------------------

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` after every change. Returns an unsubscribe."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _changed(self) -> bool:
        self.seq += 1
        for listener in list(self._listeners):
            listener()
        return True

    def snapshot(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "connection": dict(self.connection),
            "game": self.game,
            "turn": self.turn,
            "brief": self.brief,
            "map_rev": self.map_rev,
            "panels": list(self.panels.values()),
            "highlights": list(self.highlights),
            "recommendations": [self._rec_view(r) for r in self.recommendations],
            "orders": self.orders,
            "fog": "full_knowledge" if fog.full_knowledge() else "player_view",
        }

    def _rec_view(self, rec: dict[str, Any]) -> dict[str, Any]:
        left = rec["ttl_turns"]
        if self.turn is not None and rec["created_turn"] is not None:
            left = rec["created_turn"] + rec["ttl_turns"] - self.turn
        return {**rec, "turns_left": max(left, 0)}

    # -- written by the daemon's game watcher --------------------------------

    def set_connection(self, state: str, detail: str, via_broker: bool = False) -> bool:
        new = {"state": state, "detail": detail, "via_broker": via_broker}
        if new == self.connection:
            return False
        self.connection = new
        return self._changed()

    def set_game(self, game: dict[str, Any]) -> bool:
        """Say which game is loaded. A different game clears agent content.

        When the game goes away (menu, restart) nobody calls this: the last
        game stays on screen under whatever ``set_connection`` says.
        """
        if game == self.game:
            return False
        old_id = self.game.get("game_id") if self.game else None
        if old_id and old_id != game.get("game_id"):
            self.panels.clear()
            self.highlights.clear()
            self.recommendations.clear()
            self.brief = None
            self.map = None
            self.map_rev += 1
            self.turn = None
            self.orders = None
        self.game = game
        return self._changed()

    def set_turn(self, turn: int) -> bool:
        """Move to ``turn``; recommendations past their turns are dropped."""
        if turn == self.turn:
            return False
        self.turn = turn
        kept = []
        for rec in self.recommendations:
            if rec["created_turn"] is None or rec["created_turn"] > turn:
                rec["created_turn"] = (
                    turn  # pinned before a turn was known, or a reload
                )
            if turn < rec["created_turn"] + rec["ttl_turns"]:
                kept.append(rec)
        self.recommendations = kept
        return self._changed()

    def set_brief(self, brief: dict[str, Any]) -> bool:
        if brief == self.brief:
            return False
        self.brief = brief
        return self._changed()

    def set_map(self, map_data: dict[str, Any] | None) -> bool:
        if map_data == self.map:
            return False
        self.map = map_data
        self.map_rev += 1
        return self._changed()

    def set_orders(self, orders: dict[str, Any] | None) -> bool:
        if orders == self.orders:
            return False
        self.orders = orders
        return self._changed()

    # -- written by the agent --------------------------------------------------

    def show_panel(
        self, name: Any, title: Any, body: Any = "", items: Any = None
    ) -> dict[str, Any]:
        """Put up (or replace) the panel called ``name``."""
        name = _text(name, "panel name", MAX_NAME, required=True)
        title = _text(title, "panel title", MAX_TITLE, required=True)
        body = _text(body, "panel body", MAX_BODY)
        if items is None:
            items = []
        if not isinstance(items, list) or len(items) > MAX_PANEL_ITEMS:
            raise ValueError(f"items must be a list of at most {MAX_PANEL_ITEMS} lines")
        items = [_text(i, "panel item", MAX_ITEM, required=True) for i in items]
        if not body and not items:
            raise ValueError("a panel needs a body or at least one item")
        if name not in self.panels and len(self.panels) >= MAX_PANELS:
            raise ValueError(
                f"{MAX_PANELS} panels are already showing; clear one first"
            )
        panel = {
            "name": name,
            "title": title,
            "body": body,
            "items": items,
            "turn": self.turn,
        }
        if self.panels.get(name) != panel:
            self.panels[name] = panel
            self._changed()
        return panel

    def highlight_tiles(
        self, tiles: Any, replace: bool = False
    ) -> list[dict[str, Any]]:
        """Mark tiles on the map. A tile already marked is updated in place."""
        new = _tiles(tiles, MAX_HIGHLIGHTS)
        merged = [] if replace else list(self.highlights)
        for tile in new:
            merged = [t for t in merged if (t["x"], t["y"]) != (tile["x"], tile["y"])]
            merged.append(tile)
        if len(merged) > MAX_HIGHLIGHTS:
            raise ValueError(
                f"too many highlighted tiles ({len(merged)}, limit {MAX_HIGHLIGHTS}); "
                "clear some first"
            )
        if merged != self.highlights:
            self.highlights = merged
            self._changed()
        return self.highlights

    def pin_recommendation(
        self, title: Any, body: Any = "", tiles: Any = None, ttl_turns: Any = None
    ) -> dict[str, Any]:
        """Pin advice that stays up for ``ttl_turns`` turns, this one included."""
        title = _text(title, "recommendation title", MAX_TITLE, required=True)
        body = _text(body, "recommendation body", MAX_BODY)
        tiles = _tiles(tiles, MAX_TILES_PER_RECOMMENDATION)
        if ttl_turns is None:
            ttl_turns = DEFAULT_TTL_TURNS
        if (
            isinstance(ttl_turns, bool)
            or not isinstance(ttl_turns, int)
            or not 1 <= ttl_turns <= MAX_TTL_TURNS
        ):
            raise ValueError(f"ttl_turns must be between 1 and {MAX_TTL_TURNS}")
        if len(self.recommendations) >= MAX_RECOMMENDATIONS:
            raise ValueError(
                f"{MAX_RECOMMENDATIONS} recommendations are already pinned; "
                "clear one first"
            )
        rec = {
            "id": f"r{self._next_rec}",
            "title": title,
            "body": body,
            "tiles": tiles,
            "created_turn": self.turn,
            "ttl_turns": ttl_turns,
        }
        self._next_rec += 1
        self.recommendations.append(rec)
        self._changed()
        return self._rec_view(rec)

    def clear(self, scope: Any = "all") -> dict[str, int]:
        """Remove agent content. Returns how much of each kind went.

        ``scope``: "all", "panels", "highlights", "recommendations",
        "panel:<name>" or "recommendation:<id>". The turn brief, the map and
        the standing orders are the daemon's and are never cleared.
        """
        if not isinstance(scope, str):
            raise ValueError("scope must be text")
        removed = {"panels": 0, "highlights": 0, "recommendations": 0}
        kind, _, target = scope.partition(":")
        if target and kind == "panel":
            removed["panels"] = 1 if self.panels.pop(target, None) else 0
        elif target and kind == "recommendation":
            kept = [r for r in self.recommendations if r["id"] != target]
            removed["recommendations"] = len(self.recommendations) - len(kept)
            self.recommendations = kept
        elif scope in CLEAR_SCOPES:
            if scope in ("all", "panels"):
                removed["panels"] = len(self.panels)
                self.panels.clear()
            if scope in ("all", "highlights"):
                removed["highlights"] = len(self.highlights)
                self.highlights = []
            if scope in ("all", "recommendations"):
                removed["recommendations"] = len(self.recommendations)
                self.recommendations = []
        else:
            raise ValueError(
                f"Unknown scope {scope!r}. Use one of: {', '.join(CLEAR_SCOPES)}, "
                "panel:<name>, recommendation:<id>."
            )
        if any(removed.values()):
            self._changed()
        return removed
