"""A small HTTP client for the co-pilot daemon, used by the MCP tools.

Standard library only, so the MCP server gains no dependency from it.
"""

from __future__ import annotations

import asyncio
import json
import socket
import urllib.error
import urllib.request
from typing import Any

from civ_mcp import settings


class DaemonUnavailable(Exception):
    """The daemon did not answer."""


def _client_endpoint() -> tuple[str, int]:
    host, port = settings.copilot_endpoint()
    return {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host), port


def base_url() -> str:
    host, port = _client_endpoint()
    if ":" in host:  # an IPv6 literal
        host = f"[{host}]"
    return f"http://{host}:{port}"


def not_running_message() -> str:
    host, port = _client_endpoint()
    return (
        f"The co-pilot daemon is not answering on {host}:{port}. Start "
        "civ-mcp-broker, then civ-mcp-copilot, each in its own terminal, and "
        "leave them running. Nothing was shown."
    )


def _request(method: str, path: str, payload: dict[str, Any] | None, timeout: float):
    # Windows takes about two seconds to report a refused loopback connection.
    # A local daemon that is up accepts at once, so look first and give up fast.
    try:
        socket.create_connection(_client_endpoint(), timeout=0.5).close()
    except OSError as e:
        raise DaemonUnavailable(str(e)) from e
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        base_url() + path, data=data, headers=headers, method=method
    )
    # No proxy: this is always a local daemon.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            message = json.loads(e.read().decode("utf-8")).get("error", "")
        except (ValueError, AttributeError):
            message = ""
        raise ValueError(
            message or f"The co-pilot daemon answered HTTP {e.code}."
        ) from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise DaemonUnavailable(str(e)) from e


async def call(
    method: str, path: str, payload: dict[str, Any] | None = None, timeout: float = 4.0
) -> dict[str, Any]:
    """Call the daemon. ``ValueError`` carries the daemon's own refusal;
    ``DaemonUnavailable`` means nothing answered."""
    return await asyncio.to_thread(_request, method, path, payload, timeout)
