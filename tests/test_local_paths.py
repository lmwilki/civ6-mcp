"""Local output paths: heartbeat temp files, and names that become paths.

Everything is redirected to pytest's temporary directory; nothing is
written under the real ~/.civ6-mcp and no game is involved.
"""

import asyncio
import json
import os
import threading

import pytest

from civ_mcp import game_launcher, game_lifecycle, heartbeat
from civ_mcp.diary import diary_path
from civ_mcp.game_launcher import save_name_error
from civ_mcp.game_state import GameState
from civ_mcp.run_id import generate_run_id, safe_filename_part
from civ_mcp.telemetry import TelemetryEmitter

# ---------------------------------------------------------------------------
# Heartbeat
# ---------------------------------------------------------------------------


@pytest.fixture
def hb(tmp_path, monkeypatch):
    path = tmp_path / "state" / "heartbeat.json"
    monkeypatch.setattr(heartbeat, "HEARTBEAT_PATH", path)
    return path


def _symlink_or_skip(link, target):
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available to this user on this platform")


class TestHeartbeat:
    def test_write_can_be_read_back(self, hb):
        # write() swallows every error, so read the file to know it worked
        heartbeat.write("playing", turn=12)
        data = json.loads(hb.read_text(encoding="utf-8"))
        assert data["phase"] == "playing"
        assert data["turn"] == 12
        assert data["pid"] == os.getpid()

    def test_replaces_the_previous_heartbeat(self, hb):
        heartbeat.write("loading")
        heartbeat.write("playing", turn=3)
        assert json.loads(hb.read_text(encoding="utf-8"))["phase"] == "playing"

    def test_leaves_no_temp_files(self, hb):
        for turn in range(20):
            heartbeat.write("playing", turn=turn)
        assert [p.name for p in hb.parent.iterdir()] == ["heartbeat.json"]

    def test_concurrent_writers_never_corrupt_the_file(self, hb):
        heartbeat.write("starting")
        seen_bad: list[str] = []
        stop = threading.Event()

        def writer(n):
            for turn in range(60):
                heartbeat.write(f"writer-{n}", turn=turn)

        def reader():
            while not stop.is_set():
                try:
                    text = hb.read_text(encoding="utf-8")
                except OSError:
                    continue  # mid-rename on Windows; nothing to check
                try:
                    json.loads(text)
                except ValueError:
                    seen_bad.append(text)

        r = threading.Thread(target=reader)
        r.start()
        threads = [threading.Thread(target=writer, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        stop.set()
        r.join()

        assert seen_bad == []
        assert json.loads(hb.read_text(encoding="utf-8"))["phase"].startswith("writer-")
        # a rename can lose a race on Windows, but its temp file is removed
        assert [p.name for p in hb.parent.iterdir()] == ["heartbeat.json"]

    def test_old_fixed_temp_path_is_not_written_through(self, hb, tmp_path):
        """The previous implementation wrote heartbeat.tmp first; a symlink
        planted there redirected the write."""
        victim = tmp_path / "victim.txt"
        victim.write_text("untouched")
        hb.parent.mkdir(parents=True)
        _symlink_or_skip(hb.with_suffix(".tmp"), victim)
        heartbeat.write("playing", turn=1)
        assert victim.read_text() == "untouched"
        assert json.loads(hb.read_text(encoding="utf-8"))["turn"] == 1

    def test_symlink_at_the_heartbeat_path_is_replaced_not_followed(self, hb, tmp_path):
        victim = tmp_path / "victim.txt"
        victim.write_text("untouched")
        hb.parent.mkdir(parents=True)
        _symlink_or_skip(hb, victim)
        heartbeat.write("playing", turn=1)
        assert victim.read_text() == "untouched"
        assert not hb.is_symlink()
        assert json.loads(hb.read_text(encoding="utf-8"))["turn"] == 1

    def test_failed_rename_cleans_up_and_does_not_raise(self, hb, monkeypatch):
        def boom(src, dst):
            raise PermissionError("destination is open elsewhere")

        monkeypatch.setattr(heartbeat.os, "replace", boom)
        heartbeat.write("playing", turn=1)
        assert list(hb.parent.iterdir()) == []


# ---------------------------------------------------------------------------
# Run IDs and civilization names in file names
# ---------------------------------------------------------------------------


class TestSafeFilenamePart:
    @pytest.mark.parametrize(
        "value",
        [
            "crimson-amber-falcon-47",
            "rome",
            "gran_colombia",
            "lime_teddy_roosevelt",
            "0b1f6c1e-5d1c-4f3a-9d54-2f1f2a9c7e11",
            "run.2026-03-01",
            "A1",
        ],
    )
    def test_ordinary_names_are_unchanged(self, value):
        assert safe_filename_part(value) == value

    def test_generated_run_ids_are_unchanged(self):
        for ts in range(0, 3600 * 200, 3600):
            rid = generate_run_id(
                model_id="m", scenario_id="s", timestamp=1775915000 + ts, hostname="h"
            )
            assert safe_filename_part(rid) == rid

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("../../etc/passwd", "-..-etc-passwd"),
            ("..", "unknown"),
            (".", "unknown"),
            ("", "unknown"),
            ("a/b", "a-b"),
            ("a\\b", "a-b"),
            ("C:\\Users\\x", "C-Users-x"),
            ("run id\n2", "run-id-2"),
            (".hidden", "hidden"),
            ("zoë", "zo-"),
            ("a\x00b", "a-b"),
        ],
    )
    def test_unsafe_names_are_flattened(self, value, expected):
        assert safe_filename_part(value) == expected

    @pytest.mark.parametrize(
        "value",
        ["../../x", "a/b\\c", "..", "C:\\x", "/abs", "\\\\host\\share", "x" * 500],
    )
    def test_result_is_always_a_single_path_component(self, value):
        out = safe_filename_part(value)
        assert out and out not in (".", "..")
        assert not any(c in out for c in "/\\:\x00")
        assert os.path.basename(out) == out
        assert len(out) <= 120
        assert safe_filename_part(out) == out  # idempotent


class TestRunIdInPaths:
    def test_emitter_normalises_a_hostile_run_id(self, monkeypatch):
        monkeypatch.setenv("CIV_MCP_RUN_ID", "../../outside")
        emitter = TelemetryEmitter()
        emitter.start(metadata={})
        assert emitter.run_id == "-..-outside"

    def test_emitter_keeps_an_ordinary_run_id(self, monkeypatch):
        monkeypatch.setenv("CIV_MCP_RUN_ID", "crimson-amber-falcon-47")
        emitter = TelemetryEmitter()
        emitter.start(metadata={})
        assert emitter.run_id == "crimson-amber-falcon-47"

    def test_emitter_generates_when_nothing_usable_is_given(self, monkeypatch):
        monkeypatch.setenv("CIV_MCP_RUN_ID", "..")
        emitter = TelemetryEmitter()
        emitter.start(metadata={})
        assert emitter.run_id not in ("", "..", "unknown")
        assert safe_filename_part(emitter.run_id) == emitter.run_id

    def test_game_identity_civ_is_a_plain_name(self):
        class Conn:
            async def execute_write(self, lua, timeout=5.0):
                return ["GAMESEED|CIVILIZATION_../../Evil Mod|12345"]

        gs = GameState.__new__(GameState)
        gs.conn = Conn()
        gs._game_identity = None
        civ, seed = asyncio.run(gs.get_game_identity())
        assert (civ, seed) == ("-..-evil-mod", 12345)
        path = diary_path(civ, seed, "crimson-amber-falcon-47")
        assert path.parent == diary_path("rome", 1, "x").parent

    def test_game_identity_keeps_an_ordinary_civ(self):
        class Conn:
            async def execute_write(self, lua, timeout=5.0):
                return ["GAMESEED|CIVILIZATION_GRAN_COLOMBIA|-77"]

        gs = GameState.__new__(GameState)
        gs.conn = Conn()
        gs._game_identity = None
        assert asyncio.run(gs.get_game_identity()) == ("gran_colombia", -77)


# ---------------------------------------------------------------------------
# Save names that are joined onto the save directories
# ---------------------------------------------------------------------------

PATH_LIKE = [
    "../secret",
    "..\\secret",
    "sub/AutoSave_0001",
    "/etc/passwd",
    "\\\\host\\share\\x",
    "..",
    ".",
    "",
    "a\x00b",
]


class TestSaveNameContainment:
    @pytest.mark.parametrize(
        "name", ["AutoSave_0221", "0_MCP_0079", "My Campaign (2)", "Zoë 存档", "a.b"]
    )
    def test_plain_names_are_accepted(self, name):
        assert save_name_error(name) is None

    @pytest.mark.parametrize("name", PATH_LIKE)
    def test_path_like_names_are_rejected(self, name):
        assert save_name_error(name).startswith("Error:")

    @pytest.mark.skipif(os.name != "nt", reason="drive letters are a Windows concept")
    def test_drive_qualified_names_are_rejected(self):
        assert save_name_error("C:AutoSave_0001") is not None

    @pytest.fixture
    def launcher(self, monkeypatch, tmp_path):
        """A save folder whose parent holds a file a traversal would reach."""
        saves = tmp_path / "Saves" / "Single"
        (saves / "auto").mkdir(parents=True)
        (tmp_path / "Saves" / "secret.Civ6Save").touch()
        monkeypatch.setattr(game_launcher, "SAVE_DIR", str(saves / "auto"))
        monkeypatch.setattr(game_launcher, "SINGLE_SAVE_DIR", str(saves))
        calls: list[str] = []

        async def killed():
            calls.append("kill_game")
            return "killed"

        async def dismissed():
            calls.append("dismiss_crash_dialogs")
            return None

        monkeypatch.setattr(game_launcher, "kill_game", killed)
        monkeypatch.setattr(game_launcher, "dismiss_crash_dialogs", dismissed)
        monkeypatch.setattr(
            game_launcher,
            "_navigate_to_save_sync",
            lambda name, tab: calls.append(f"navigate:{name}") or "navigated",
        )
        return calls

    @pytest.mark.parametrize("name", ["../secret", "..\\secret", "../secret.Civ6Save"])
    def test_load_game_save_does_not_probe_outside_the_save_folder(
        self, launcher, name
    ):
        class Conn:
            gamecore_index = None
            sent: list[str] = []

            async def execute_write(self, lua, timeout=5.0):
                self.sent.append(lua)
                raise ConnectionError("main menu")

        conn = Conn()
        result = asyncio.run(game_lifecycle.load_game_save(conn, name))
        assert result.startswith("Error:") and "not a valid save name" in result
        assert conn.sent == []
        assert launcher == []

    @pytest.mark.parametrize("name", ["../secret", "sub/x", ".."])
    def test_load_save_from_menu_rejects_before_navigating(self, launcher, name):
        result = asyncio.run(game_launcher.load_save_from_menu(name))
        assert result.startswith("Error:")
        assert launcher == []

    @pytest.mark.parametrize("name", ["../secret", "sub/x", ".."])
    def test_restart_and_load_rejects_before_killing(self, launcher, name):
        result = asyncio.run(game_launcher.restart_and_load(name))
        assert result.startswith("Error:")
        assert launcher == []
