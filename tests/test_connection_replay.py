"""GameConnection: replay of a command after a lost connection.

By default a dead socket triggers one reconnect and a second send of the same
code. A command that must not run twice (the reopen watcher's ACTION_ENDTURN)
passes ``replay_on_disconnect=False``: the connection reconnects and re-raises.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from civ_mcp.connection import GameConnection


def _conn(*results) -> GameConnection:
    """A connection whose inner send returns or raises the given results in order."""
    conn = GameConnection()
    conn.gamecore_index = 1
    conn.ingame_index = 2
    conn.ensure_connected = AsyncMock()
    conn._ensure_game_states = AsyncMock()
    conn.reconnect = AsyncMock()
    conn._locked_execute = AsyncMock(side_effect=list(results))
    return conn


def test_default_write_replays_once_after_a_lost_connection() -> None:
    conn = _conn(ConnectionResetError("gone"), ["OK"])
    assert asyncio.run(conn.execute_write("print('x')")) == ["OK"]
    assert conn._locked_execute.await_count == 2
    conn.reconnect.assert_awaited_once()


def test_no_replay_write_reconnects_and_raises() -> None:
    conn = _conn(ConnectionResetError("gone"), ["OK"])
    with pytest.raises(ConnectionResetError):
        asyncio.run(conn.execute_write("print('x')", replay_on_disconnect=False))
    assert conn._locked_execute.await_count == 1
    conn.reconnect.assert_awaited_once()


def test_no_replay_write_returns_normally_without_an_error() -> None:
    conn = _conn(["OK"])
    assert asyncio.run(
        conn.execute_write("print('x')", replay_on_disconnect=False)
    ) == ["OK"]
    conn.reconnect.assert_not_awaited()


def test_read_still_replays_after_a_lost_connection() -> None:
    conn = _conn(asyncio.IncompleteReadError(b"", 4), ["7"])
    assert asyncio.run(conn.execute_read("print(7)")) == ["7"]
    assert conn._locked_execute.await_count == 2
