"""Environment-variable switches shared across the server.

Anything that deletes files, kills processes or opens a network listener
is opt-in. The benchmark harness sets the opt-ins it needs
in ``evals/civbench.py``; an interactive user gets the conservative default.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping

_FALSE_VALUES = frozenset({"", "0", "false", "no", "off"})


def env_flag(name: str, environ: Mapping[str, str] | None = None) -> bool:
    """True when ``name`` is set to anything other than ''/0/false/no/off."""
    env = os.environ if environ is None else environ
    return env.get(name, "").strip().lower() not in _FALSE_VALUES


BROKER_ENV = "CIV_MCP_BROKER"
BROKER_PORT_ENV = "CIV_MCP_BROKER_PORT"
TUNER_HOST_ENV = "CIV_MCP_TUNER_HOST"
TUNER_PORT_ENV = "CIV_MCP_TUNER_PORT"


def broker_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether to look for a tuner broker before connecting to the game.

    On unless CIV_MCP_BROKER is 0/false/no/off. Looking costs a quarter of a
    second at most when no broker is running, once per connection.
    """
    env = os.environ if environ is None else environ
    return env.get(BROKER_ENV, "1").strip().lower() not in _FALSE_VALUES


def broker_port(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    try:
        return int(env.get(BROKER_PORT_ENV, "") or 43180)
    except ValueError:
        return 43180


BROKER_SETTLE_ENV = "CIV_MCP_BROKER_SETTLE"


def settle_seconds(value: str | float) -> float:
    seconds = float(value)
    return max(0.0, seconds) if math.isfinite(seconds) else 30.0


def broker_settle(environ: Mapping[str, str] | None = None) -> float:
    """Seconds a broker leaves the game alone after taking its connection.

    Allow time for the Lua contexts to initialize. Set CIV_MCP_BROKER_SETTLE=0
    only for a game that is known to be fully up.
    """
    env = os.environ if environ is None else environ
    try:
        return settle_seconds(env.get(BROKER_SETTLE_ENV, "") or 30.0)
    except ValueError:
        return 30.0


def tuner_endpoint(environ: Mapping[str, str] | None = None) -> tuple[str, int | None]:
    """Host and port to connect to. A port of None means "broker if one is
    running, otherwise the game on 4318"; setting CIV_MCP_TUNER_PORT pins it."""
    env = os.environ if environ is None else environ
    host = env.get(TUNER_HOST_ENV, "").strip() or "127.0.0.1"
    try:
        port = int(env.get(TUNER_PORT_ENV, "") or 0) or None
    except ValueError:
        port = None
    return host, port


AUTO_RECOVER_ENV = "CIV_MCP_AUTO_RECOVER"


def auto_recover_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the server may kill and relaunch the game without being asked.

    Covers the two automatic recovery paths: repeated connection failures in
    any tool, and an AI-turn hang in end_turn. Off by default — both force-
    kill the game process and load a save over whatever was on screen. The
    explicit kill_game / restart_and_load tools are not affected.
    """
    return env_flag(AUTO_RECOVER_ENV, environ) and (
        not copilot_enabled(environ) or "lifecycle" in copilot_allowed_groups(environ)
    )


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


COPILOT_ENV = "CIV_MCP_COPILOT"
COPILOT_ALLOW_ENV = "CIV_MCP_COPILOT_ALLOW"
COPILOT_HOST_ENV = "CIV_MCP_COPILOT_HOST"
COPILOT_PORT_ENV = "CIV_MCP_COPILOT_PORT"
COPILOT_ALLOW_REMOTE_ENV = "CIV_MCP_COPILOT_ALLOW_REMOTE"
DEFAULT_COPILOT_PORT = 43181
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def copilot_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the MCP server runs in co-pilot mode (a human is playing).

    Off by default. On, the server adds the copilot_* tools, does not start
    the popup watcher or the camera controller, and turns off the tools that
    would take the game out of the player's hands (see
    ``civ_mcp.copilot.tools.HUMAN_PLAY_GATES``).
    """
    return env_flag(COPILOT_ENV, environ)


def copilot_allowed_groups(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """Tool groups CIV_MCP_COPILOT_ALLOW hands back in co-pilot mode.

    A comma-separated list of group names, e.g. ``end_turn,popups``.
    """
    env = os.environ if environ is None else environ
    raw = env.get(COPILOT_ALLOW_ENV, "")
    return frozenset(g.strip().lower() for g in raw.split(",") if g.strip())


def copilot_endpoint(environ: Mapping[str, str] | None = None) -> tuple[str, int]:
    """Where the co-pilot daemon listens, and where its tools look for it."""
    env = os.environ if environ is None else environ
    host = env.get(COPILOT_HOST_ENV, "").strip() or "127.0.0.1"
    try:
        port = int(env.get(COPILOT_PORT_ENV, "") or DEFAULT_COPILOT_PORT)
        if not 0 < port < 65536:
            raise ValueError(port)
    except ValueError:
        port = DEFAULT_COPILOT_PORT
    return host, port


def is_loopback_host(host: str) -> bool:
    return host.strip().lower() in _LOOPBACK_HOSTS


COPILOT_SETTLE_ENV = "CIV_MCP_COPILOT_SETTLE"


def copilot_settle(environ: Mapping[str, str] | None = None) -> float:
    """Seconds the game's tuner connection must have been up before the
    co-pilot daemon sends the game anything. The broker enforces its own
    settle period as well; the longer of the two applies."""
    env = os.environ if environ is None else environ
    try:
        return settle_seconds(env.get(COPILOT_SETTLE_ENV, "") or 30.0)
    except ValueError:
        return 30.0


COPILOT_IMAGES_ENV = "CIV_MCP_COPILOT_IMAGES"


def copilot_images_dir(environ: Mapping[str, str] | None = None) -> str:
    """A folder holding ``leaders/`` and ``civs/`` artwork for the co-pilot
    page, or "" to look in a source checkout's ``web/public/images``."""
    env = os.environ if environ is None else environ
    return env.get(COPILOT_IMAGES_ENV, "").strip()


def copilot_remote_allowed(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the daemon may bind to an address other machines can reach.

    Its API has no authentication, so this is off unless
    CIV_MCP_COPILOT_ALLOW_REMOTE is set.
    """
    return env_flag(COPILOT_ALLOW_REMOTE_ENV, environ)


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
