"""Opt-in streamable HTTP transport (CIV_MCP_TRANSPORT=http).

The settings and the main() wiring are tested without starting the server.
The last test runs a throwaway MCPServer over real HTTP to pin the SDK
behaviour the feature relies on: every HTTP session shares one lifespan, so
all clients share the one GameConnection the lifespan creates.
"""

import asyncio
import signal
from contextlib import asynccontextmanager

import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import Context, MCPServer

from civ_mcp import server
from civ_mcp.settings import (
    DEFAULT_HTTP_HOST,
    DEFAULT_HTTP_PORT,
    HTTP_HOST_ENV,
    HTTP_PATH,
    HTTP_PORT_ENV,
    TRANSPORT_ENV,
    TransportSettings,
    transport_settings,
)
from civ_mcp.web_api import DEFAULT_WEB_PORT

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "  ", "stdio", "STDIO"])
def test_stdio_is_the_default(value):
    env = {} if value is None else {TRANSPORT_ENV: value}
    assert transport_settings(env).transport == "stdio"


@pytest.mark.parametrize("value", ["http", "HTTP", " http ", "streamable-http"])
def test_http_aliases(value):
    settings = transport_settings({TRANSPORT_ENV: value})
    assert settings.transport == "streamable-http"
    assert (settings.host, settings.port) == (DEFAULT_HTTP_HOST, DEFAULT_HTTP_PORT)
    assert settings.url == f"http://127.0.0.1:{DEFAULT_HTTP_PORT}{HTTP_PATH}"


def test_default_port_differs_from_the_dashboard_api():
    assert DEFAULT_HTTP_PORT != DEFAULT_WEB_PORT


def test_host_and_port_overrides():
    settings = transport_settings(
        {TRANSPORT_ENV: "http", HTTP_HOST_ENV: "0.0.0.0", HTTP_PORT_ENV: "9123"}
    )
    assert (settings.host, settings.port) == ("0.0.0.0", 9123)
    assert settings.url == "http://0.0.0.0:9123/mcp"


@pytest.mark.parametrize("value", ["sse", "websocket", "1"])
def test_unknown_transport_is_an_error(value):
    with pytest.raises(ValueError, match=TRANSPORT_ENV):
        transport_settings({TRANSPORT_ENV: value})


@pytest.mark.parametrize("value", ["abc", "0", "65536", "-1", "80.5"])
def test_unusable_port_is_an_error(value):
    with pytest.raises(ValueError, match=HTTP_PORT_ENV):
        transport_settings({TRANSPORT_ENV: "http", HTTP_PORT_ENV: value})


@pytest.mark.parametrize(
    "host,loopback",
    [
        ("127.0.0.1", True),
        ("127.0.0.2", True),
        ("localhost", True),
        ("::1", True),
        ("0.0.0.0", False),
        ("::", False),
        ("192.168.1.20", False),
        ("my-pc.lan", False),
    ],
)
def test_loopback_only(host, loopback):
    assert TransportSettings("streamable-http", host=host).loopback_only is loopback


def test_ipv6_url_is_bracketed():
    assert TransportSettings("streamable-http", host="::1", port=8001).url == (
        "http://[::1]:8001/mcp"
    )


# ---------------------------------------------------------------------------
# main() wiring
# ---------------------------------------------------------------------------


@pytest.fixture
def run_calls(monkeypatch):
    """Record mcp.run() instead of serving; leave process signals alone."""
    calls: list[dict] = []
    monkeypatch.setattr(server.mcp, "run", lambda **kw: calls.append(kw))
    monkeypatch.setattr(signal, "signal", lambda *a: None)
    for name in (TRANSPORT_ENV, HTTP_HOST_ENV, HTTP_PORT_ENV, "CIV_MCP_DISABLE_LUA"):
        monkeypatch.delenv(name, raising=False)
    return calls


def test_main_runs_stdio_by_default(run_calls):
    server.main()
    assert run_calls == [{"transport": "stdio"}]


def test_main_runs_streamable_http(run_calls, monkeypatch):
    monkeypatch.setenv(TRANSPORT_ENV, "http")
    monkeypatch.setenv(HTTP_PORT_ENV, "9123")
    server.main()
    assert run_calls == [
        {
            "transport": "streamable-http",
            "host": "127.0.0.1",
            "port": 9123,
            "streamable_http_path": HTTP_PATH,
        }
    ]


def test_main_warns_when_reachable_from_other_machines(run_calls, monkeypatch, caplog):
    monkeypatch.setenv(TRANSPORT_ENV, "http")
    monkeypatch.setenv(HTTP_HOST_ENV, "0.0.0.0")
    server.main()
    assert any(
        r.levelname == "WARNING" and "run_lua" in r.getMessage() for r in caplog.records
    )


def test_main_loopback_does_not_warn(run_calls, monkeypatch, caplog):
    monkeypatch.setenv(TRANSPORT_ENV, "http")
    server.main()
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_main_exits_on_a_bad_setting(run_calls, monkeypatch):
    monkeypatch.setenv(TRANSPORT_ENV, "htp")
    with pytest.raises(SystemExit, match=TRANSPORT_ENV):
        server.main()
    assert run_calls == []


# ---------------------------------------------------------------------------
# The SDK enters the lifespan once for all HTTP sessions
# ---------------------------------------------------------------------------


def test_http_sessions_share_one_lifespan():
    entered: list[object] = []

    @asynccontextmanager
    async def lifespan(_app):
        state = object()  # stands in for the GameConnection
        entered.append(state)
        yield state

    app = MCPServer("lifespan-probe", lifespan=lifespan)

    @app.tool()
    def lifespan_id(ctx: Context) -> str:
        return str(id(ctx.request_context.lifespan_context))

    async def call_from_new_session(url: str) -> str:
        async with streamable_http_client(url) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("lifespan_id", {})
                return result.content[0].text

    async def go() -> list[str]:
        config = uvicorn.Config(
            app.streamable_http_app(streamable_http_path=HTTP_PATH),
            host="127.0.0.1",
            port=0,
            log_level="warning",
        )
        http = uvicorn.Server(config)
        serving = asyncio.create_task(http.serve())
        try:
            for _ in range(200):
                if http.started:
                    break
                await asyncio.sleep(0.05)
            assert http.started, "uvicorn did not start"
            port = http.servers[0].sockets[0].getsockname()[1]
            url = f"http://127.0.0.1:{port}{HTTP_PATH}"
            # Two clients at once, then a third after both have closed.
            ids = list(
                await asyncio.gather(
                    call_from_new_session(url), call_from_new_session(url)
                )
            )
            ids.append(await call_from_new_session(url))
            return ids
        finally:
            http.should_exit = True
            await serving

    ids = asyncio.run(go())

    assert len(entered) == 1
    assert ids == [str(id(entered[0]))] * 3
