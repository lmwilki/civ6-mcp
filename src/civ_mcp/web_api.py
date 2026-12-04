"""Lightweight HTTP API for the web dashboard.

Provides read-only JSON endpoints for game state. Runs embedded inside the
MCP server process, sharing the same GameConnection via create_app().

The routes are unauthenticated, so the listener is off unless
``CIV_MCP_ENABLE_WEB`` is set, and then binds to loopback unless
``CIV_MCP_WEB_HOST`` says otherwise. ``CIV_MCP_DISABLE_WEB`` keeps it off
whatever else is set.
"""

import dataclasses
import logging
import os
from collections.abc import Mapping

from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from civ_mcp.connection import LuaError
from civ_mcp.game_state import GameState

from civ_mcp.settings import env_flag

log = logging.getLogger(__name__)

ENABLE_WEB_ENV = "CIV_MCP_ENABLE_WEB"
DISABLE_WEB_ENV = "CIV_MCP_DISABLE_WEB"
DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 8000


@dataclasses.dataclass(frozen=True)
class WebApiSettings:
    """Where (and whether) the embedded dashboard API listens."""

    enabled: bool
    host: str
    port: int


def web_api_settings(environ: Mapping[str, str] | None = None) -> WebApiSettings:
    """Resolve the dashboard listener config from the environment.

    CIV_MCP_ENABLE_WEB   set to start the listener (off by default)
    CIV_MCP_DISABLE_WEB  set to keep it off; wins over CIV_MCP_ENABLE_WEB
    CIV_MCP_WEB_HOST     bind address (default 127.0.0.1 — loopback only)
    CIV_MCP_WEB_PORT     TCP port (default 8000)

    Host and port only say where an enabled listener binds; setting them
    does not enable it.
    """
    env = os.environ if environ is None else environ
    host = env.get("CIV_MCP_WEB_HOST", "").strip() or DEFAULT_WEB_HOST
    port = DEFAULT_WEB_PORT
    raw_port = env.get("CIV_MCP_WEB_PORT", "").strip()
    if raw_port:
        try:
            port = int(raw_port)
            if not 0 < port < 65536:
                raise ValueError(raw_port)
        except ValueError:
            log.warning(
                "Invalid CIV_MCP_WEB_PORT %r — using %d", raw_port, DEFAULT_WEB_PORT
            )
            port = DEFAULT_WEB_PORT
    enabled = env_flag(ENABLE_WEB_ENV, env) and not env_flag(DISABLE_WEB_ENV, env)
    return WebApiSettings(enabled=enabled, host=host, port=port)


def create_app(gs: GameState) -> FastAPI:
    """Create a FastAPI app wired to the given GameState."""
    app = FastAPI(
        title="civ6-mcp API",
        description="Read-only game state API for the Civ 6 web dashboard",
    )
    app.state.gs = gs

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:3001"],
        allow_methods=["GET"],
        allow_headers=["*"],
    )

    @app.exception_handler(ConnectionError)
    async def connection_error_handler(request, exc):
        return JSONResponse(
            status_code=503,
            content={"error": "Game not connected", "detail": str(exc)},
        )

    @app.exception_handler(LuaError)
    async def lua_error_handler(request, exc):
        return JSONResponse(
            status_code=502,
            content={"error": "Lua error", "detail": str(exc)},
        )

    @app.get("/api/overview")
    async def overview(request: Request):
        ov = await request.app.state.gs.get_game_overview()
        return _to_dict(ov)

    @app.get("/api/units")
    async def units(request: Request):
        data = await request.app.state.gs.get_units()
        return _to_dict(data)

    @app.get("/api/cities")
    async def cities(request: Request):
        data = await request.app.state.gs.get_cities()
        return _to_dict(data)

    @app.get("/api/map")
    async def map_area(
        request: Request,
        x: int = Query(..., description="Center X coordinate"),
        y: int = Query(..., description="Center Y coordinate"),
        radius: int = Query(3, ge=1, le=5, description="Radius (1-5)"),
    ):
        tiles = await request.app.state.gs.get_map_area(x, y, radius)
        return _to_dict(tiles)

    @app.get("/api/resources")
    async def resources(request: Request):
        (
            stockpiles,
            owned,
            nearby,
            luxury_count,
        ) = await request.app.state.gs.get_empire_resources()
        return {
            "stockpiles": _to_dict(stockpiles),
            "owned": _to_dict(owned),
            "nearby": _to_dict(nearby),
            "luxury_count": luxury_count,
        }

    @app.get("/api/tech")
    async def tech(request: Request):
        data = await request.app.state.gs.get_tech_civics()
        return _to_dict(data)

    @app.get("/api/diplomacy")
    async def diplomacy(request: Request):
        data = await request.app.state.gs.get_diplomacy()
        return _to_dict(data)

    return app


def _to_dict(obj):
    """Serialize dataclass instances (including nested) to plain dicts."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    if isinstance(obj, (list, tuple)):
        return [_to_dict(item) for item in obj]
    if isinstance(obj, dict):
        return {k: _to_dict(v) for k, v in obj.items()}
    return obj
