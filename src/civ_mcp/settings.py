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


TRANSPORT_ENV = "CIV_MCP_TRANSPORT"
TRANSPORT_TUNER = "tuner"
TRANSPORT_MODBRIDGE = "modbridge"


def transport_name(environ: Mapping[str, str] | None = None) -> str:
    """How the server reaches the game: ``tuner`` (default) or ``modbridge``.

    ``tuner`` is the FireTuner TCP port, which the game only keeps open in
    single player. ``modbridge`` is the hotseat bridge UI mod, driven
    through a command file and Lua.log (see ``civ_mcp.mod_bridge``). An
    unknown value is an error, not a silent fall back to the default.
    """
    env = os.environ if environ is None else environ
    value = env.get(TRANSPORT_ENV, "").strip().lower()
    if value in ("", TRANSPORT_TUNER):
        return TRANSPORT_TUNER
    if value == TRANSPORT_MODBRIDGE:
        return TRANSPORT_MODBRIDGE
    raise ValueError(
        f"{TRANSPORT_ENV} must be {TRANSPORT_TUNER!r} or {TRANSPORT_MODBRIDGE!r}, "
        f"got {value!r}"
    )
