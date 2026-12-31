"""Standing orders: what the co-pilot may do on its own, per game.

One JSON file per game in ``~/.civ6-mcp/``, named like the telemetry files
by civilization and map seed::

    copilot_{civ}_{seed}.json

    {
      "version": 1,
      "game": {"civ": "netherlands", "seed": 1793322117},
      "autonomy": {
        "scouts": "do_and_report",
        "builders": "do_and_report",
        "trade_routes": "do_and_report",
        "production_queues": "ask",
        "popups": "off",
        "end_turn": "off"
      },
      "never_touch": {"units": [], "cities": []},
      "plans": []
    }

Autonomy levels:
    off            never do this
    ask            propose it and wait for a yes
    do_and_report  do it, then say what was done

Nothing acts on this file yet. No automation exists in this version: the
daemon loads the file, shows it, and lets one level be changed. The schema
is here first so the executors that come later have a place to read their
permissions from, and so a player can set them before any exist.

``never_touch`` lists unit ids and city names automation must leave alone.
``plans`` holds longer-lived notes the player and agent have agreed on
(title, body, tiles, created_turn); recommendations pinned to the display
are separate and expire.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from civ_mcp.run_id import safe_filename_part
from civ_mcp.telemetry import LOCAL_DIR

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1

OFF = "off"
ASK = "ask"
DO_AND_REPORT = "do_and_report"
LEVELS = (OFF, ASK, DO_AND_REPORT)

# Task -> default level. Scouts, builders and trade routes default to "do
# and report"; dismissing popups and ending the turn stay off until the
# player turns them on.
DEFAULT_AUTONOMY: dict[str, str] = {
    "scouts": DO_AND_REPORT,
    "builders": DO_AND_REPORT,
    "trade_routes": DO_AND_REPORT,
    "production_queues": ASK,
    "popups": OFF,
    "end_turn": OFF,
}
TASKS = tuple(DEFAULT_AUTONOMY)

# No executor exists yet. The page says so, whatever the levels are.
AUTOMATION_ACTIVE = False


@dataclass
class StandingOrders:
    civ: str = "unknown"
    seed: int = 0
    autonomy: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_AUTONOMY))
    never_touch: dict[str, list[Any]] = field(
        default_factory=lambda: {"units": [], "cities": []}
    )
    plans: list[dict[str, Any]] = field(default_factory=list)
    saved: bool = False  # False while these are defaults with no file behind them
    problem: str = ""  # why the file on disk was ignored, if it was

    def to_file(self) -> dict[str, Any]:
        return {
            "version": SCHEMA_VERSION,
            "game": {"civ": self.civ, "seed": self.seed},
            "autonomy": dict(self.autonomy),
            "never_touch": self.never_touch,
            "plans": self.plans,
        }

    def to_dict(self) -> dict[str, Any]:
        """What the page and ``copilot_status`` see."""
        return {
            **self.to_file(),
            "automation_active": AUTOMATION_ACTIVE,
            "saved": self.saved,
            "problem": self.problem,
        }


def orders_path(civ: str, seed: int, directory: Path | None = None) -> Path:
    name = f"copilot_{safe_filename_part(civ)}_{int(seed)}.json"
    return (directory or LOCAL_DIR) / name


def load_orders(civ: str, seed: int, directory: Path | None = None) -> StandingOrders:
    """Read a game's standing orders; defaults when there is no file.

    Unknown tasks and levels in the file are dropped and the default kept,
    so a hand-edited file cannot grant something this version does not know.
    """
    orders = StandingOrders(civ=civ, seed=seed)
    path = orders_path(civ, seed, directory)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return orders
    except (OSError, ValueError) as e:
        orders.problem = f"Could not read {path.name}: {e}"
        log.warning(orders.problem)
        return orders
    if not isinstance(raw, dict):
        orders.problem = f"{path.name} is not a JSON object; using defaults"
        return orders
    autonomy = raw.get("autonomy")
    if isinstance(autonomy, dict):
        for task, level in autonomy.items():
            if task in DEFAULT_AUTONOMY and level in LEVELS:
                orders.autonomy[task] = level
    never = raw.get("never_touch")
    if isinstance(never, dict):
        for key in ("units", "cities"):
            if isinstance(never.get(key), list):
                orders.never_touch[key] = never[key]
    if isinstance(raw.get("plans"), list):
        orders.plans = [p for p in raw["plans"] if isinstance(p, dict)]
    orders.saved = True
    return orders


def save_orders(orders: StandingOrders, directory: Path | None = None) -> Path:
    path = orders_path(orders.civ, orders.seed, directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    if orders.problem and path.exists():
        # Keep the file we could not read instead of writing over it.
        os.replace(path, path.with_suffix(".json.unreadable"))
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(orders.to_file(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    orders.saved = True
    orders.problem = ""
    return path


def set_autonomy(
    orders: StandingOrders, task: str, level: str, directory: Path | None = None
) -> None:
    """Change one task's level and write the file. ValueError on a bad name."""
    if task not in DEFAULT_AUTONOMY:
        raise ValueError(f"Unknown task {task!r}. Tasks: {', '.join(TASKS)}.")
    if level not in LEVELS:
        raise ValueError(f"Unknown level {level!r}. Levels: {', '.join(LEVELS)}.")
    previous = orders.autonomy[task]
    orders.autonomy[task] = level
    try:
        save_orders(orders, directory)
    except OSError:
        orders.autonomy[task] = previous
        raise
