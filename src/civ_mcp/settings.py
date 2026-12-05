"""Environment-variable switches shared across the server.

Anything that deletes files, kills processes or opens a network listener
is opt-in. The benchmark harness sets the opt-ins it needs
in ``evals/civbench.py``; an interactive user gets the conservative default.
"""

from __future__ import annotations

import dataclasses
import ipaddress
import os
from collections.abc import Mapping
from typing import Literal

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
HTTP_HOST_ENV = "CIV_MCP_HTTP_HOST"
HTTP_PORT_ENV = "CIV_MCP_HTTP_PORT"
DEFAULT_HTTP_HOST = "127.0.0.1"
# Not 8000: that is the dashboard API's default port (CIV_MCP_WEB_PORT).
DEFAULT_HTTP_PORT = 8001
HTTP_PATH = "/mcp"

_TRANSPORTS: dict[str, Literal["stdio", "streamable-http"]] = {
    "stdio": "stdio",
    "http": "streamable-http",
    "streamable-http": "streamable-http",
}


@dataclasses.dataclass(frozen=True)
class TransportSettings:
    """How MCP clients reach the server."""

    transport: Literal["stdio", "streamable-http"]
    host: str = DEFAULT_HTTP_HOST
    port: int = DEFAULT_HTTP_PORT

    @property
    def url(self) -> str:
        """The streamable HTTP endpoint clients connect to."""
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}{HTTP_PATH}"

    @property
    def loopback_only(self) -> bool:
        """Whether only this machine can reach the HTTP listener."""
        if self.host == "localhost":
            return True
        try:
            return ipaddress.ip_address(self.host).is_loopback
        except ValueError:
            return False


def transport_settings(environ: Mapping[str, str] | None = None) -> TransportSettings:
    """Resolve the MCP transport from the environment.

    CIV_MCP_TRANSPORT  stdio (default), or http to serve MCP over streamable
                       HTTP so several clients share one server process and
                       one game connection
    CIV_MCP_HTTP_HOST  bind address for http (default 127.0.0.1, loopback only)
    CIV_MCP_HTTP_PORT  TCP port for http (default 8001)

    Host and port only apply to http. A value that cannot be used raises
    ValueError instead of falling back: with a mistyped transport the server
    would wait for a stdio client nobody starts, and with a fallback port
    clients would be configured for a port nothing listens on.
    """
    env = os.environ if environ is None else environ
    raw = env.get(TRANSPORT_ENV, "").strip().lower() or "stdio"
    if raw not in _TRANSPORTS:
        raise ValueError(
            f"{TRANSPORT_ENV}={raw!r} is not a transport; use stdio or http"
        )
    host = env.get(HTTP_HOST_ENV, "").strip() or DEFAULT_HTTP_HOST
    port = DEFAULT_HTTP_PORT
    raw_port = env.get(HTTP_PORT_ENV, "").strip()
    if raw_port:
        try:
            port = int(raw_port)
        except ValueError:
            port = 0
        if not 0 < port < 65536:
            raise ValueError(
                f"{HTTP_PORT_ENV}={raw_port!r} is not a TCP port (1-65535)"
            )
    return TransportSettings(transport=_TRANSPORTS[raw], host=host, port=port)
