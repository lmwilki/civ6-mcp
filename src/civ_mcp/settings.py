"""Environment-variable switches shared across the server.

Anything that deletes files, kills processes or opens a network listener
is opt-in. The benchmark harness sets the opt-ins it needs
in ``evals/civbench.py``; an interactive user gets the conservative default.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

_FALSE_VALUES = frozenset({"", "0", "false", "no", "off"})


def env_flag(name: str, environ: Mapping[str, str] | None = None) -> bool:
    """True when ``name`` is set to anything other than ''/0/false/no/off."""
    env = os.environ if environ is None else environ
    return env.get(name, "").strip().lower() not in _FALSE_VALUES


AUTO_RECOVER_ENV = "CIV_MCP_AUTO_RECOVER"


def auto_recover_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the server may kill and relaunch the game without being asked.

    Covers the two automatic recovery paths: repeated connection failures in
    any tool, and an AI-turn hang in end_turn. Off by default — both force-
    kill the game process and load a save over whatever was on screen. The
    explicit kill_game / restart_and_load tools are not affected.
    """
    return env_flag(AUTO_RECOVER_ENV, environ)


PRUNE_OLD_SAVES_ENV = "CIV_MCP_PRUNE_OLD_SAVES"


def prune_old_saves_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether 0_MCP_* saves this process did not write may be deleted.

    Off by default: per-turn cleanup then only rotates the saves written by
    the running server, and auto-boot leaves existing saves alone. On, the
    per-turn cleanup keeps the newest eight 0_MCP_* saves from any run and
    auto-boot deletes them all before loading its scenario.
    """
    return env_flag(PRUNE_OLD_SAVES_ENV, environ)


REPLAY_ENV = "CIV_MCP_REPLAY"
REPLAY_EVENTS_ENV = "CIV_MCP_REPLAY_EVENTS"


def replay_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether to record the per-turn entity change log (``replay_*.jsonl``).

    Off by default while the capture is new: it adds one whole-map Lua call
    to every turn.
    """
    return env_flag(REPLAY_ENV, environ)


def replay_events_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the replay also records in-game events between snapshots.

    Registers handlers on the game's ``Events`` table that buffer unit moves,
    combat, city changes and the like. Only read when replay is enabled.
    """
    return env_flag(REPLAY_EVENTS_ENV, environ)
