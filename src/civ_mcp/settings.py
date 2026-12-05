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


FAST_END_TURN_ENV = "CIV_MCP_FAST_END_TURN"


def fast_end_turn_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether end_turn skips its optional per-turn extras to return sooner.

    Off by default. On, end_turn does not write the per-turn 0_MCP_NNNN save
    after the turn advances, and its report leaves out the victory proximity
    alerts, the 10-turn victory snapshot and the empire warnings (gold
    deficit, idle trade routes, scoreboard, military; the score in the report
    header comes from the same query and is left out too).

    Without those saves, recovery has no save it can tell is of this game:
    a 0_MCP_<turn> file can only be left from an earlier run, and the newest
    game autosave it would fall back to may be from another session. So on
    Windows, with CIV_MCP_AUTO_RECOVER=1, a stuck turn or a lost connection
    restarts nothing; the tool result says so and points to list_saves /
    restart_and_load with one of the game's own autosaves. (On Linux
    recovery uses the game's own autosaves in any mode.)
    """
    return env_flag(FAST_END_TURN_ENV, environ)


PRUNE_OLD_SAVES_ENV = "CIV_MCP_PRUNE_OLD_SAVES"


def prune_old_saves_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether 0_MCP_* saves this process did not write may be deleted.

    Off by default: per-turn cleanup then only rotates the saves written by
    the running server, and auto-boot leaves existing saves alone. On, the
    per-turn cleanup keeps the newest eight 0_MCP_* saves from any run and
    auto-boot deletes them all before loading its scenario.
    """
    return env_flag(PRUNE_OLD_SAVES_ENV, environ)
