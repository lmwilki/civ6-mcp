"""Guards for the parts of the MCP SDK the server relies on.

SDK 2 renamed FastMCP to MCPServer, moved tool annotations to snake_case and
renamed the handshake's clientInfo to client_info. The server reads client
info inside a try/except, so a future rename would fail silently; these tests
make it fail loudly instead.
"""

import asyncio

from mcp import Client, Implementation
from mcp.server.mcpserver import Context, MCPServer

from civ_mcp.server import mcp


def test_tool_registry():
    tools = asyncio.run(mcp.list_tools())
    read_only = [t for t in tools if t.annotations and t.annotations.read_only_hint]
    destructive = [t for t in tools if t.annotations and t.annotations.destructive_hint]
    assert len(tools) == 76
    assert len(read_only) == 34
    assert len(destructive) == 8
    assert all(t.description for t in tools)


def test_client_info_reachable_from_a_tool():
    # Same attribute path as the diary code in server.py.
    probe = MCPServer("probe")

    @probe.tool()
    async def who(ctx: Context) -> str:
        ci = ctx.session.client_params.client_info
        return f"{ci.name} {ci.version}"

    async def call(mode: str) -> str:
        async with Client(
            probe,
            client_info=Implementation(name="test-client", version="9"),
            mode=mode,
        ) as client:
            result = await client.call_tool("who", {})
            return result.content[0].text

    # "legacy" is the initialize handshake older clients use; "auto" is SDK 2's default.
    for mode in ("legacy", "auto"):
        assert asyncio.run(call(mode)) == "test-client 9"
