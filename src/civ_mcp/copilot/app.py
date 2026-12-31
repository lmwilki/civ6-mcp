"""The co-pilot daemon's HTTP side: the page, the state, and the agent's API.

    GET  /                      the page
    GET  /static/...            its stylesheet, scripts, fonts and civ lookup
    GET  /static/images/{kind}/{name}
                                a leader portrait or civ symbol, when the
                                artwork is available (see ``images_dir``)
    GET  /api/health            {"ok": true, "service": "civ-mcp-copilot"}
    GET  /api/state             the display state (see copilot.state)
    GET  /api/map               {"map_rev": n, "map": {...} | null}
    GET  /api/events            Server-Sent Events: a "state" event, with the
                                full display state, now and after each change
    POST /api/panel             {"name", "title", "body", "items"}
    POST /api/highlights        {"tiles": [{"x", "y", "label", "kind"}], "replace"}
    POST /api/recommendations   {"title", "body", "tiles", "ttl_turns"}
    POST /api/clear             {"scope"}
    POST /api/orders/autonomy   {"task", "level"}
    POST /api/refresh           re-read the game now

There is no authentication. The daemon binds to loopback unless told
otherwise, and this app turns away requests that did not come from a
loopback address by name (which stops another site's page from reaching it
through DNS rebinding) and POSTs that are not JSON or that carry another
site's Origin (which stops a page in the player's browser from posting to
it blind).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from civ_mcp.copilot.state import DisplayState
from civ_mcp.settings import copilot_images_dir, is_loopback_host
from civ_mcp.version import VERSION

if TYPE_CHECKING:
    from civ_mcp.copilot.daemon import CopilotDaemon

STATIC_DIR = Path(__file__).parent / "static"
IMAGE_KINDS = ("leaders", "civs")


def images_dir() -> Path | None:
    """Where the leader portraits and civ symbols are, if anywhere.

    The artwork belongs to the game's publisher and is not in the package.
    It is read from ``CIV_MCP_COPILOT_IMAGES`` when that is set, otherwise
    from ``web/public/images`` of the source checkout this package is
    running from. An installed wheel has neither, and the page then draws
    coloured discs.
    """
    override = copilot_images_dir()
    root = (
        Path(override)
        if override
        else Path(__file__).resolve().parents[3] / "web" / "public" / "images"
    )
    return root if all((root / kind).is_dir() for kind in IMAGE_KINDS) else None


def known_images() -> dict[str, frozenset[str]]:
    """The file names the page can ask for, from the generated civ lookup.

    A request for anything else is refused, so the image route cannot be
    used to read other files.
    """
    data = json.loads((STATIC_DIR / "civs.json").read_text(encoding="utf-8"))
    civs = {c["symbol"] for c in data["civs"].values() if c.get("symbol")}
    leaders = {x["portrait"] for x in data["leaders"].values() if x.get("portrait")}
    return {"civs": frozenset(civs), "leaders": frozenset(leaders)}


SERVICE_NAME = "civ-mcp-copilot"
KEEPALIVE_SECONDS = 15.0


def _host_only(value: str) -> str:
    """'127.0.0.1:43181' -> '127.0.0.1'; '[::1]:43181' -> '::1'."""
    value = value.strip()
    if value.startswith("["):
        return value[1:].split("]", 1)[0]
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def create_app(
    state: DisplayState,
    daemon: CopilotDaemon | None = None,
    *,
    allow_remote: bool = False,
) -> FastAPI:
    app = FastAPI(title="civ6-mcp co-pilot", docs_url=None, redoc_url=None)
    app.state.display = state
    app.state.closing = asyncio.Event()

    @app.middleware("http")
    async def loopback_only(request: Request, call_next):
        if not allow_remote:
            host = _host_only(request.headers.get("host", ""))
            if not is_loopback_host(host):
                return JSONResponse(
                    {"error": "This API only answers on a loopback address."},
                    status_code=403,
                )
        if request.method == "POST":
            ctype = request.headers.get("content-type", "").split(";")[0].strip()
            if ctype != "application/json":
                return JSONResponse(
                    {"error": "POST bodies must be application/json."},
                    status_code=415,
                )
            origin = request.headers.get("origin")
            if origin and urlsplit(origin).netloc != request.headers.get("host"):
                return JSONResponse(
                    {"error": "Cross-site requests are not accepted."},
                    status_code=403,
                )
        return await call_next(request)

    @app.exception_handler(ValueError)
    async def bad_request(request: Request, exc: ValueError):
        return JSONResponse({"error": str(exc)}, status_code=400)

    async def body(request: Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except ValueError:
            raise ValueError("The request body is not valid JSON.") from None
        if not isinstance(data, dict):
            raise ValueError("The request body must be a JSON object.")
        return data

    @app.get("/")
    async def page():
        return FileResponse(
            STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"}
        )

    @app.get("/api/health")
    async def health():
        return {
            "ok": True,
            "service": SERVICE_NAME,
            "version": VERSION,
            "artwork": images_dir() is not None,
        }

    allowed_images = known_images()

    @app.get("/static/images/{kind}/{name}")
    async def image(kind: str, name: str):
        root = images_dir()
        if root is None or name not in allowed_images.get(kind, ()):
            return JSONResponse({"error": "No such image."}, status_code=404)
        path = root / kind / name
        if not path.is_file():
            return JSONResponse({"error": "No such image."}, status_code=404)
        return FileResponse(path, headers={"Cache-Control": "max-age=3600"})

    @app.get("/api/state")
    async def get_state():
        return state.snapshot()

    @app.get("/api/map")
    async def get_map():
        return {"map_rev": state.map_rev, "map": state.map}

    @app.get("/api/events")
    async def events(request: Request):
        wake = asyncio.Event()
        unsubscribe = state.subscribe(wake.set)
        closing: asyncio.Event = request.app.state.closing

        async def stream():
            try:
                yield _sse("state", state.snapshot())
                while not closing.is_set():
                    try:
                        await asyncio.wait_for(wake.wait(), KEEPALIVE_SECONDS)
                    except asyncio.TimeoutError:
                        yield ": keep-alive\n\n"
                        continue
                    wake.clear()
                    if closing.is_set():
                        break
                    yield _sse("state", state.snapshot())
            finally:
                unsubscribe()

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/panel")
    async def post_panel(request: Request):
        d = await body(request)
        panel = state.show_panel(
            d.get("name"), d.get("title"), d.get("body"), d.get("items")
        )
        return {"ok": True, "panel": panel}

    @app.post("/api/highlights")
    async def post_highlights(request: Request):
        d = await body(request)
        tiles = state.highlight_tiles(d.get("tiles"), bool(d.get("replace")))
        return {"ok": True, "highlights": tiles}

    @app.post("/api/recommendations")
    async def post_recommendation(request: Request):
        d = await body(request)
        rec = state.pin_recommendation(
            d.get("title"), d.get("body"), d.get("tiles"), d.get("ttl_turns")
        )
        return {"ok": True, "recommendation": rec}

    @app.post("/api/clear")
    async def post_clear(request: Request):
        d = await body(request)
        return {"ok": True, "removed": state.clear(d.get("scope", "all"))}

    @app.post("/api/orders/autonomy")
    async def post_autonomy(request: Request):
        d = await body(request)
        if daemon is None or daemon.orders is None:
            return JSONResponse(
                {
                    "error": "No game has been seen yet, so there are no "
                    "standing orders to change."
                },
                status_code=409,
            )
        orders = daemon.set_autonomy(d.get("task"), d.get("level"))
        return {"ok": True, "orders": orders}

    @app.post("/api/refresh")
    async def post_refresh(request: Request):
        if daemon is not None:
            daemon.request_refresh()
        return {"ok": True}

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def close_streams(app: FastAPI) -> None:
    """End every open event stream so the server can shut down."""
    app.state.closing.set()
    state: DisplayState = app.state.display
    for listener in list(state._listeners):
        listener()
