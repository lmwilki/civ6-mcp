"""Smoke test: connect to Civ 6's FireTuner port and verify the protocol works.

Usage: uv run python scripts/test_connection.py [host] [port]

Requires Civ 6 to be running with EnableTuner=1 in AppOptions.txt.

Load a game first. The Lua states that expose game data (GameCore_Tuner and
InGame) only exist while a game is in progress, so at the main menu the script
can only check the connection itself.

Exits 0 if the connection works (even with no game loaded), 1 otherwise.
"""

from __future__ import annotations

import asyncio
import sys

sys.path.insert(0, "src")
from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.tuner_client import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    GAMECORE_STATE,
    INGAME_STATE,
)

# Same query the MCP server uses to read the turn number (see end_turn.py).
TURN_QUERY = 'print(Game.GetCurrentGameTurn()); print("---END---")'
HELLO_QUERY = "print('hello from civ-mcp'); print('---END---')"


async def main(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> int:
    print("=== Civ 6 FireTuner Connection Test ===\n")
    conn = GameConnection(host, port)
    try:
        return await _run(conn)
    finally:
        await conn.disconnect()


async def _run(conn: GameConnection) -> int:
    # Step 1: TCP connect + handshake
    print(f"1. Connecting to {conn.host}:{conn.port} (TCP + APP:/LSQ: handshake)...")
    try:
        await conn.connect()
    except ConnectionError as e:
        print(f"   FAIL — {e}")
        if e.__cause__ is not None:
            print(f"   Cause: {e.__cause__!r}")
        return 1
    print("   OK — TCP connection established")
    print(f"   Game identity: {conn.app_identity}\n")

    # Step 2: Lua states. The LSQ reply is [index, name] pairs; the index is
    # what CMD: takes, so it is printed rather than the position in the list.
    print(f"2. Lua states found: {len(conn.lua_states)}")
    for idx, name in conn.lua_states.items():
        print(f"     [{idx}] {name}")
    if not conn.lua_states:
        print("   FAIL — the game did not return a Lua state list.")
        print("   The game accepts one tuner connection at a time and the tuner")
        print("   can hang after a failed handshake. Close any other tuner client")
        print("   (e.g. FireTuner.exe), restart Civ 6 and try again.")
        return 1
    for name, idx in (
        (GAMECORE_STATE, conn.gamecore_index),
        (INGAME_STATE, conn.ingame_index),
    ):
        print(f"   {name}: {'not present' if idx is None else f'state {idx}'}")
    print()

    # Step 3: Execute a simple Lua command (works at the main menu too)
    first_idx, first_name = next(iter(conn.lua_states.items()))
    print(
        f"3. Executing print('hello from civ-mcp') in state {first_idx} ({first_name})..."
    )
    try:
        lines = await conn.execute_in_state(first_idx, HELLO_QUERY)
    except (LuaError, ConnectionError) as e:
        lines = []
        print(f"   Error: {e}")
    hello_ok = bool(lines)
    if hello_ok:
        print(f"   Response: {lines[0]}\n")
    else:
        print("   No output received\n")

    # Step 4: Read game state from the state the MCP server reads from
    game_loaded = conn.gamecore_index is not None and conn.ingame_index is not None
    turn_ok = False
    if not game_loaded:
        print("4. Querying game turn number... SKIPPED")
        print(f"   No game is loaded: the {GAMECORE_STATE} / {INGAME_STATE} Lua states")
        print("   are not present, which is what the main menu looks like.")
        print("   Load or start a game, then run this script again.\n")
    else:
        print(
            f"4. Querying game turn number in state {conn.gamecore_index} "
            f"({GAMECORE_STATE})..."
        )
        try:
            lines = await conn.execute_read(TURN_QUERY)
        except (LuaError, ConnectionError) as e:
            lines = []
            print(f"   Error: {e}")
        turn_ok = bool(lines)
        if turn_ok:
            print(f"   Current turn: {lines[0]}\n")
        else:
            print("   FAIL — could not read the turn number\n")

    # With a game loaded the turn query is what counts: it is the path the MCP
    # server uses. Without one, the hello check is the only Lua that can run.
    if not (turn_ok if game_loaded else hello_ok):
        print("=== Test FAILED ===")
        return 1
    if not game_loaded:
        print("=== Test complete: connection OK, but no game is loaded ===")
        return 0
    print("=== Test complete: connection OK and game state is readable ===")
    print("Run the interactive REPL with: uv run python -m civ_mcp.tuner_client")
    return 0


if __name__ == "__main__":
    _host = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_HOST
    _port = int(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_PORT
    sys.exit(asyncio.run(main(_host, _port)))
