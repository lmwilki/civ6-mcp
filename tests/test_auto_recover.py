"""Automatic kill-and-relaunch recovery is opt-in (CIV_MCP_AUTO_RECOVER).

Nothing here touches a game: the launcher's process-control entry points
and ``subprocess`` are replaced with recorders, the connection and game
state are fakes, and the heartbeat file is not written.
"""

import asyncio
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from civ_mcp import game_launcher, server
from civ_mcp.settings import AUTO_RECOVER_ENV, FAST_END_TURN_ENV, auto_recover_enabled
from test_load_game_save import eval_server_env

# Everything in the launcher that kills, starts or drives the game.
PROCESS_CONTROL = [
    "restart_and_load",
    "kill_game",
    "launch_game",
    "load_save_from_menu",
    "dismiss_crash_dialogs",
    "_kill_game_sync",
    "_launch_game_sync",
    "_navigate_to_save_sync",
]
REFLECTIONS = dict.fromkeys(
    ["tactical", "strategic", "tooling", "planning", "hypothesis"], "x"
)


@pytest.fixture
def harness(monkeypatch, tmp_path):
    """Fake tool context plus a record of every process-control call."""
    calls: list[tuple] = []

    def recorder(name, result="recorded"):
        is_async = asyncio.iscoroutinefunction(getattr(game_launcher, name))

        async def async_rec(*args):
            calls.append((name, *args))
            return result

        def sync_rec(*args):
            calls.append((name, *args))
            return result

        return async_rec if is_async else sync_rec

    for name in PROCESS_CONTROL:
        monkeypatch.setattr(game_launcher, name, recorder(name))
    for name in ("run", "Popen", "call", "check_output"):
        monkeypatch.setattr(
            subprocess, name, lambda *a, _n=name, **k: calls.append((_n, a))
        )

    auto = tmp_path / "auto"
    auto.mkdir()
    monkeypatch.setattr(game_launcher, "SAVE_DIR", str(auto))
    monkeypatch.setattr(game_launcher, "SINGLE_SAVE_DIR", str(tmp_path))
    monkeypatch.setattr("civ_mcp.autosave._IS_LINUX", False)
    monkeypatch.setattr(server.heartbeat, "write", lambda *a, **k: None)
    monkeypatch.delenv(AUTO_RECOVER_ENV, raising=False)
    monkeypatch.delenv(FAST_END_TURN_ENV, raising=False)
    monkeypatch.setattr(server._logged, "_conn_errors", 0, raising=False)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    conn = SimpleNamespace(gamecore_index=1, reconnect=AsyncMock())
    game = MagicMock()
    game.conn = conn
    game._hang_retry_active = False
    game._end_turn_blocked = False
    game._game_identity = None
    game._last_game_over = None
    game.get_game_overview = AsyncMock(side_effect=ConnectionError("down"))
    game.get_game_identity = AsyncMock(side_effect=ConnectionError("down"))
    game.check_game_over = AsyncMock(return_value=None)
    game.end_turn = AsyncMock()
    logger = MagicMock()
    logger._turn = 42
    logger.log_error = AsyncMock()
    logger.log_tool_call = AsyncMock()
    spatial = MagicMock()
    spatial.record = AsyncMock()
    app = SimpleNamespace(
        game=game,
        logger=logger,
        spatial=spatial,
        camera=MagicMock(),
        watchdog=MagicMock(),
        map_capture=MagicMock(),
    )
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=app))

    return SimpleNamespace(
        ctx=ctx,
        game=game,
        conn=conn,
        calls=calls,
        tmp=tmp_path,
        enable=lambda: monkeypatch.setenv(AUTO_RECOVER_ENV, "1"),
        fast=lambda: monkeypatch.setenv(FAST_END_TURN_ENV, "1"),
    )


def failing_read(h, times):
    """Call a read tool ``times`` times while the game is unreachable."""

    async def unreachable():
        raise ConnectionError(
            "Cannot connect to Civ 6 at 127.0.0.1:4318. "
            "Is the game running with EnableTuner=1?"
        )

    async def run():
        return [
            await server._logged(h.ctx, "get_units", {}, unreachable)
            for _ in range(times)
        ]

    return asyncio.run(run())


class TestSetting:
    def test_off_by_default(self):
        assert auto_recover_enabled({}) is False
        assert auto_recover_enabled({AUTO_RECOVER_ENV: ""}) is False
        assert auto_recover_enabled({AUTO_RECOVER_ENV: "0"}) is False
        assert auto_recover_enabled({AUTO_RECOVER_ENV: "false"}) is False

    def test_opt_in(self):
        assert auto_recover_enabled({AUTO_RECOVER_ENV: "1"}) is True
        assert auto_recover_enabled({AUTO_RECOVER_ENV: "true"}) is True

    def test_benchmark_harness_opts_in(self):
        assert eval_server_env().get(AUTO_RECOVER_ENV) == "1"


class TestConnectionFailures:
    def test_default_never_kills_launches_or_loads(self, harness):
        results = failing_read(harness, 12)
        assert harness.calls == []
        harness.conn.reconnect.assert_not_called()
        assert len(results) == 12

    def test_default_explains_how_to_recover(self, harness):
        results = failing_read(harness, 7)
        # below the threshold: the plain connection error, as before
        for r in results[:4]:
            assert r.startswith("Cannot connect to Civ 6")
            assert "restart_and_load" not in r
        # from the threshold on: the same error plus what to do about it
        for r in results[4:]:
            assert r.startswith("Cannot connect to Civ 6")
            assert "Nothing was restarted" in r
            assert AUTO_RECOVER_ENV in r
            assert "EnableTuner=1" in r
            assert "call any tool again" in r
            assert 'restart_and_load("0_MCP_0042")' in r
        assert "5 tool calls in a row" in results[4]
        assert "7 tool calls in a row" in results[6]

    def test_default_without_a_known_turn_suggests_latest_save(self, harness):
        harness.ctx.request_context.lifespan_context.logger._turn = None
        (harness.tmp / "0_MCP_0007.Civ6Save").touch()
        assert 'restart_and_load("0_MCP_0007")' in failing_read(harness, 5)[-1]

    def test_default_with_no_saves_still_gives_advice(self, harness):
        harness.ctx.request_context.lifespan_context.logger._turn = None
        assert "restart_and_load() kills it" in failing_read(harness, 5)[-1]

    def test_success_resets_the_count(self, harness):
        async def ok():
            return "fine"

        async def run():
            await server._logged(harness.ctx, "get_units", {}, ok)

        failing_read(harness, 4)
        asyncio.run(run())
        assert "Nothing was restarted" not in failing_read(harness, 4)[-1]
        assert harness.calls == []

    def test_opt_in_restarts_after_five_failures(self, harness):
        harness.enable()
        results = failing_read(harness, 4)
        assert harness.calls == []
        results += failing_read(harness, 1)
        assert harness.calls == [("restart_and_load", "0_MCP_0042")]
        harness.conn.reconnect.assert_awaited()
        # the tool result itself is unchanged from before
        assert all(r.startswith("Cannot connect to Civ 6") for r in results)
        assert all("Nothing was restarted" not in r for r in results)


class TestEndTurnHang:
    HANG = (
        "HANG:57:0_MCP_0057|End turn requested (turn is still 57). "
        "AI turn processing appears stuck."
    )

    def end_turn(self, h):
        return asyncio.run(server.end_turn(h.ctx, **REFLECTIONS))

    def test_default_reports_the_hang_without_restarting(self, harness):
        (harness.tmp / "0_MCP_0057.Civ6Save").touch()
        harness.game.end_turn.return_value = self.HANG
        result = self.end_turn(harness)
        assert harness.calls == []
        assert harness.game.end_turn.await_count == 1
        assert not result.startswith("HANG:")
        assert "turn is still 57" in result
        assert "Nothing was restarted" in result
        assert 'restart_and_load("0_MCP_0057")' in result
        assert "not found" not in result
        # the game-over recheck still ran on the raw marker
        harness.game.check_game_over.assert_awaited()

    def test_default_says_when_the_save_is_missing(self, harness):
        harness.game.end_turn.return_value = self.HANG
        result = self.end_turn(harness)
        assert harness.calls == []
        assert "That save file was not found" in result

    def test_default_still_reports_game_over_found_during_a_hang(self, harness):
        harness.game.end_turn.return_value = self.HANG
        harness.game.check_game_over.return_value = SimpleNamespace(
            victory_type="VICTORY_SCIENCE",
            is_defeat=True,
            winner_leader="Leader",
            winner_name="Civ",
            player_alive=True,
        )
        harness.ctx.request_context.lifespan_context.logger.log_game_over = AsyncMock()
        result = self.end_turn(harness)
        assert result.startswith("GAME OVER — DEFEAT")
        assert harness.calls == []

    def test_opt_in_restarts_and_retries(self, harness):
        harness.enable()
        (harness.tmp / "0_MCP_0057.Civ6Save").touch()
        harness.game.end_turn.side_effect = [self.HANG, "Turn 57 -> 58"]
        result = self.end_turn(harness)
        assert harness.calls == [("restart_and_load", "0_MCP_0057")]
        assert result == "Turn 57 -> 58"

    def test_opt_in_without_the_save_is_unchanged(self, harness):
        harness.enable()
        harness.game.end_turn.return_value = self.HANG
        result = self.end_turn(harness)
        assert harness.calls == []
        assert result == self.HANG


class TestHangHelp:
    def test_linux_style_save_name(self):
        text = server._hang_help("HANG:9:AutoSave_0009|whatever", True)
        assert 'restart_and_load("AutoSave_0009")' in text
        assert "turn is still 9" in text


class TestFastEndTurn:
    """With CIV_MCP_FAST_END_TURN=1, end_turn writes no 0_MCP saves, so a
    0_MCP file is from an earlier run (maybe another game): never load it."""

    HANG = TestEndTurnHang.HANG

    def end_turn(self, h):
        return asyncio.run(server.end_turn(h.ctx, **REFLECTIONS))

    def test_hang_does_not_load_an_old_turn_save(self, harness):
        harness.enable()
        harness.fast()
        (harness.tmp / "0_MCP_0057.Civ6Save").touch()  # left by an earlier run
        harness.game.end_turn.return_value = self.HANG
        result = self.end_turn(harness)
        assert harness.calls == []
        assert harness.game.end_turn.await_count == 1
        assert "turn is still 57" in result
        assert f"{FAST_END_TURN_ENV}=1" in result
        assert "list_saves" in result
        assert "0_MCP_0057" not in result

    def test_hang_advice_without_auto_recover(self, harness):
        harness.fast()
        (harness.tmp / "0_MCP_0057.Civ6Save").touch()
        harness.game.end_turn.return_value = self.HANG
        result = self.end_turn(harness)
        assert harness.calls == []
        assert f"when {AUTO_RECOVER_ENV}=1 is set" in result
        assert "list_saves" in result
        assert "0_MCP_0057" not in result

    def test_hang_on_linux_still_recovers(self, harness, monkeypatch):
        """On Linux the hang save is the game's AutoSave_NNNN, unaffected."""
        monkeypatch.setattr("civ_mcp.autosave._IS_LINUX", True)
        harness.enable()
        harness.fast()
        (harness.tmp / "auto" / "AutoSave_0057.Civ6Save").touch()
        harness.game.end_turn.side_effect = [
            "HANG:57:AutoSave_0057|stuck",
            "Turn 57 -> 58",
        ]
        result = self.end_turn(harness)
        assert harness.calls == [("restart_and_load", "AutoSave_0057")]
        assert result == "Turn 57 -> 58"

    def test_connection_loss_does_not_load_an_old_turn_save(self, harness):
        harness.enable()
        harness.fast()
        (harness.tmp / "0_MCP_0042.Civ6Save").touch()
        results = failing_read(harness, 6)
        assert harness.calls == []
        harness.conn.reconnect.assert_not_called()
        for r in results[4:]:
            assert r.startswith("Cannot connect to Civ 6")
            assert f"{FAST_END_TURN_ENV}=1" in r
            assert "list_saves" in r
            assert "0_MCP_0042" not in r

    def test_connection_loss_with_an_unknown_turn(self, harness):
        harness.enable()
        harness.fast()
        harness.ctx.request_context.lifespan_context.logger._turn = None
        (harness.tmp / "0_MCP_0007.Civ6Save").touch()
        result = failing_read(harness, 5)[-1]
        assert harness.calls == []
        assert "0_MCP_0007" not in result

    def test_connection_loss_with_only_a_game_autosave(self, harness):
        """The newest game autosave may be from another session: not loaded."""
        harness.enable()
        harness.fast()
        harness.ctx.request_context.lifespan_context.logger._turn = None
        (harness.tmp / "auto" / "AutoSave_0007.Civ6Save").touch()
        result = failing_read(harness, 5)[-1]
        assert harness.calls == []
        harness.conn.reconnect.assert_not_called()
        assert f"{FAST_END_TURN_ENV}=1" in result
        assert "AutoSave_0007" not in result

    def test_connection_loss_with_no_save(self, harness):
        harness.enable()
        harness.fast()
        harness.ctx.request_context.lifespan_context.logger._turn = None
        result = failing_read(harness, 5)[-1]
        assert harness.calls == []
        harness.conn.reconnect.assert_not_called()
        assert "list_saves" in result

    def test_connection_loss_on_linux_still_recovers(self, harness, monkeypatch):
        monkeypatch.setattr("civ_mcp.autosave._IS_LINUX", True)
        harness.enable()
        harness.fast()
        failing_read(harness, 5)
        assert harness.calls == [("restart_and_load", "AutoSave_0042")]
