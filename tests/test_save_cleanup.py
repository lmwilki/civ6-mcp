"""Save cleanup only deletes what the running server wrote, unless opted in.

Uses a temporary directory holding three kinds of file: saves written by
this server process, 0_MCP_* saves left by an earlier run, and saves that
have nothing to do with the server.
"""

import asyncio
import os
import time

import pytest

from civ_mcp import game_lifecycle
from civ_mcp.game_lifecycle import (
    cleanup_old_autosaves,
    clear_mcp_autosaves,
    save_game,
)
from civ_mcp.settings import PRUNE_OLD_SAVES_ENV, prune_old_saves_enabled
from test_load_game_save import eval_server_env

UNRELATED = ["AutoSave_0031.Civ6Save", "My Campaign.Civ6Save", "0_MCPnotes.txt"]
PREVIOUS_RUN = [f"0_MCP_{t:04d}.Civ6Save" for t in range(1, 13)]  # turns 1-12


class _Conn:
    async def execute_write(self, lua, timeout=5.0):
        return ["OK|saved"]


@pytest.fixture
def saves(tmp_path, monkeypatch):
    """Save dir with previous-run and unrelated files, all a day old."""
    monkeypatch.setattr("civ_mcp.game_launcher.SINGLE_SAVE_DIR", str(tmp_path))
    monkeypatch.setattr(game_lifecycle, "_saves_requested", {})
    monkeypatch.delenv(PRUNE_OLD_SAVES_ENV, raising=False)
    yesterday = time.time() - 86400
    for i, name in enumerate(PREVIOUS_RUN + UNRELATED):
        p = tmp_path / name
        p.write_text("old")
        os.utime(p, (yesterday + i, yesterday + i))

    def write_current(turn: int) -> str:
        """The running server saves a turn (and the game writes the file)."""
        name = f"0_MCP_{turn:04d}"
        asyncio.run(save_game(_Conn(), name))
        p = tmp_path / f"{name}.Civ6Save"
        p.write_text("current")
        now = time.time() + turn  # later turns are newer
        os.utime(p, (now, now))
        return p.name

    def listing() -> set[str]:
        return {p.name for p in tmp_path.iterdir()}

    return type(
        "Saves", (), {"write": staticmethod(write_current), "ls": staticmethod(listing)}
    )


class TestSetting:
    def test_off_by_default(self):
        assert prune_old_saves_enabled({}) is False
        assert prune_old_saves_enabled({PRUNE_OLD_SAVES_ENV: "0"}) is False

    def test_opt_in(self):
        assert prune_old_saves_enabled({PRUNE_OLD_SAVES_ENV: "1"}) is True

    def test_benchmark_harness_opts_in(self):
        assert eval_server_env().get(PRUNE_OLD_SAVES_ENV) == "1"


class TestDefault:
    def test_previous_run_and_unrelated_saves_are_never_deleted(self, saves):
        before = saves.ls()
        # A new game in a new server process plays turns 101-120.
        current = [saves.write(t) for t in range(101, 121)]
        cleanup_old_autosaves(keep=8)
        after = saves.ls()
        assert before <= after  # nothing that was there before is gone
        assert after - before == set(current[-8:])  # own saves rotated to 8

    def test_previous_run_saves_do_not_count_towards_the_limit(self, saves):
        # 12 old saves already exceed keep=8; ours must still be kept.
        current = [saves.write(t) for t in range(101, 104)]
        cleanup_old_autosaves(keep=8)
        assert set(current) <= saves.ls()
        assert set(PREVIOUS_RUN) <= saves.ls()

    def test_nothing_written_means_nothing_deleted(self, saves):
        before = saves.ls()
        cleanup_old_autosaves(keep=0)
        assert saves.ls() == before

    def test_overwritten_previous_save_becomes_ours(self, saves):
        # Same turn numbers as the previous run: the game overwrites them.
        for t in range(1, 11):
            saves.write(t)
        cleanup_old_autosaves(keep=8)
        left = saves.ls()
        assert "0_MCP_0001.Civ6Save" not in left  # ours now, oldest two rotated
        assert "0_MCP_0002.Civ6Save" not in left
        assert {f"0_MCP_{t:04d}.Civ6Save" for t in range(3, 11)} <= left
        # turns 11-12 were never rewritten: still the previous run's
        assert {"0_MCP_0011.Civ6Save", "0_MCP_0012.Civ6Save"} <= left
        assert set(UNRELATED) <= left

    def test_requested_but_not_overwritten_is_not_ours(self, saves, tmp_path):
        # save_game was called but the game never wrote the file: the old
        # file with that name still belongs to the previous run.
        asyncio.run(save_game(_Conn(), "0_MCP_0005"))
        for t in range(101, 110):
            saves.write(t)
        cleanup_old_autosaves(keep=1)
        assert "0_MCP_0005.Civ6Save" in saves.ls()
        assert (tmp_path / "0_MCP_0005.Civ6Save").read_text() == "old"

    def test_auto_boot_clear_does_nothing(self, saves):
        before = saves.ls()
        saves.write(101)
        assert clear_mcp_autosaves() is None
        assert before <= saves.ls()
        assert "0_MCP_0101.Civ6Save" in saves.ls()


class TestOptIn:
    @pytest.fixture(autouse=True)
    def _opt_in(self, monkeypatch, saves):  # after `saves`, which clears it
        monkeypatch.setenv(PRUNE_OLD_SAVES_ENV, "1")

    def test_keeps_newest_across_all_runs(self, saves):
        current = [saves.write(t) for t in range(101, 104)]
        cleanup_old_autosaves(keep=8)
        left = saves.ls()
        mcp = {n for n in left if n.startswith("0_MCP_") and n.endswith(".Civ6Save")}
        # newest 8 by mtime: our 3 plus the 5 most recent of the old run
        assert mcp == set(current) | set(PREVIOUS_RUN[-5:])
        assert set(UNRELATED) <= left

    def test_auto_boot_clear_removes_every_mcp_save_only(self, saves):
        saves.write(101)
        assert clear_mcp_autosaves() == len(PREVIOUS_RUN) + 1
        assert saves.ls() == set(UNRELATED)
