"""Tests for Lua state discovery from the FireTuner LSQ handshake reply.

The LSQ reply is a flat list of alternating [index, name] tokens. The fixture
is the list a user pasted in issue #33 (a heavily modded game in progress),
where scripts/test_connection.py printed every token as its own state and then
queried the game turn in state 0, which is not a game state.

No game is involved: the script tests talk to an in-process fake tuner that
speaks the wire format as tuner_client.py and connection.py document it.
"""

import asyncio
import importlib.util
import struct
from pathlib import Path

from civ_mcp import tuner_client
from civ_mcp.tuner_client import (
    GAMECORE_STATE,
    INGAME_STATE,
    find_lua_state,
    pair_lua_states,
)

ROOT = Path(__file__).parent.parent

ISSUE_33_TOKENS = (
    (Path(__file__).parent / "fixtures" / "lsq_tokens_issue33.txt")
    .read_text(encoding="utf-8")
    .splitlines()
)

# State names reported at the main menu (docs/devlog/game_001_poland_jadwiga.md),
# numbered 0-30 in this order. No game is loaded, so there are no game states.
MAIN_MENU_NAMES = [
    "Main State",
    "DebugHotloadCache",
    "Options",
    "CreditsScreen",
    "My2K",
    "LoadGameMenu",
    "PBCNotifyRemind",
    "Lobby",
    "Mods",
    "LoadGameMenu",
    "SaveGameMenu",
    "MultiSelectWindow",
    "CityStatePicker",
    "LeaderPicker",
    "HostGame",
    "ConfirmKick",
    "EditHotseatPlayer",
    "StagingRoom",
    "LoadGameMenu",
    "SaveGameMenu",
    "FrontEndPopup",
    "CivRoyaleIntro",
    "PiratesIntro",
    "CrossPlayLogin",
    "MainMenu",
    "StateTransition",
    "JoiningRoom",
    "UserSetupWarning",
    "SwitchLayoutPopup",
    "Test",
    "FrontEnd",
]
MAIN_MENU_TOKENS = [
    token for idx, name in enumerate(MAIN_MENU_NAMES) for token in (str(idx), name)
]


# ---------------------------------------------------------------------------
# pair_lua_states / find_lua_state
# ---------------------------------------------------------------------------


class TestPairLuaStates:
    def test_issue_33_tokens_are_pairs_not_states(self):
        """430 tokens are 215 states, keyed by the index the game reported."""
        assert len(ISSUE_33_TOKENS) == 430
        states = pair_lua_states(ISSUE_33_TOKENS)
        assert len(states) == 215
        assert list(states) == list(range(215))
        assert states[0] == "Main State"
        assert states[214] == "InvitePopup"
        assert not any(name.isdigit() for name in states.values())

    def test_issue_33_game_states(self):
        """The game states are at their reported indexes, not token positions."""
        states = pair_lua_states(ISSUE_33_TOKENS)
        assert find_lua_state(states, GAMECORE_STATE) == 58
        assert find_lua_state(states, INGAME_STATE) == 210
        # The script used to treat these token positions as state indexes.
        assert ISSUE_33_TOKENS.index(GAMECORE_STATE) == 117
        assert ISSUE_33_TOKENS.index(INGAME_STATE) == 421

    def test_duplicate_names_keep_their_own_index(self):
        states = pair_lua_states(ISSUE_33_TOKENS)
        assert states[153] == states[161] == "SaveGameMenu"
        assert find_lua_state(states, "SaveGameMenu") == 153

    def test_main_menu_has_no_game_states(self):
        states = pair_lua_states(MAIN_MENU_TOKENS)
        assert len(states) == 31
        assert states[0] == "Main State"
        assert find_lua_state(states, GAMECORE_STATE) is None
        assert find_lua_state(states, INGAME_STATE) is None

    def test_resyncs_on_unexpected_token(self):
        assert pair_lua_states(["junk", "0", "A", "1", "B"]) == {0: "A", 1: "B"}

    def test_incomplete_or_empty_reply(self):
        assert pair_lua_states(["0", "A", "1"]) == {0: "A"}
        assert pair_lua_states([]) == {}


# ---------------------------------------------------------------------------
# scripts/test_connection.py against a fake tuner
# ---------------------------------------------------------------------------


class FakeTuner:
    """Minimal in-process stand-in for the game's tuner port."""

    def __init__(self, tokens: list[str], broken_states: tuple[int, ...] = ()):
        self.tokens = tokens
        self.broken_states = broken_states  # indexes where any Lua errors
        self.states = pair_lua_states(tokens)
        self.commands: list[tuple[int, str]] = []  # (state index, lua)

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while True:
                header = await reader.readexactly(tuner_client.HEADER_SIZE)
                length, _tag = struct.unpack(tuner_client.HEADER_FMT, header)
                data = await reader.readexactly(length)
                request = data.rstrip(b"\x00").decode("utf-8")
                for tag, payload in self._replies(request):
                    await tuner_client.send_message(writer, tag, payload)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    def _replies(self, request: str) -> list[tuple[int, str]]:
        if request == "APP:":
            return [(tuner_client.TAG_HANDSHAKE, "FakeCiv6")]
        if request == "LSQ:":
            return [(tuner_client.TAG_HANDSHAKE, "\x00".join(self.tokens))]

        _, idx_text, lua = request.split(":", 2)
        idx = int(idx_text)
        self.commands.append((idx, lua))
        name = self.states[idx]
        game_state = name in (GAMECORE_STATE, INGAME_STATE)
        if idx in self.broken_states or ("Game." in lua and not game_state):
            # What issue #33 hit: Game is nil outside the game states.
            return [
                (
                    tuner_client.TAG_COMMAND,
                    "ERR:Runtime Error: attempt to index a nil value",
                )
            ]
        value = "42" if "GetCurrentGameTurn" in lua else "hello from civ-mcp"
        prefix = "O\x00" if name == "Main State" else f"O\x00{name}: "
        return [
            (tuner_client.TAG_COMMAND, prefix + value),
            (tuner_client.TAG_COMMAND, prefix + "---END---"),
            (tuner_client.TAG_COMMAND, ""),  # trailing empty ack
        ]


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "civ_mcp_test_connection_script", ROOT / "scripts" / "test_connection.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_script(
    tokens: list[str], broken_states: tuple[int, ...] = ()
) -> tuple[int, list[tuple[int, str]]]:
    """Run the script's main() against a fake tuner on an ephemeral port."""
    script = _load_script()

    async def go() -> tuple[int, list[tuple[int, str]]]:
        fake = FakeTuner(tokens, broken_states)
        server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            exit_code = await script.main("127.0.0.1", port)
        return exit_code, fake.commands

    return asyncio.run(go())


class TestConnectionScript:
    def test_game_in_progress_reads_turn_from_gamecore_state(self, capsys):
        exit_code, commands = _run_script(ISSUE_33_TOKENS)
        out = capsys.readouterr().out

        assert exit_code == 0
        assert "Lua states found: 215" in out
        assert "[58] GameCore_Tuner" in out
        assert "[210] InGame" in out
        assert "[215]" not in out and "[429]" not in out
        assert "Response: hello from civ-mcp" in out
        assert "Current turn: 42" in out
        # The turn query runs in GameCore_Tuner (58), not state 0.
        assert [idx for idx, _ in commands] == [0, 58]
        assert "GetCurrentGameTurn" in commands[1][1]

    def test_main_menu_reports_no_game_loaded(self, capsys):
        exit_code, commands = _run_script(MAIN_MENU_TOKENS)
        out = capsys.readouterr().out

        assert exit_code == 0
        assert "Lua states found: 31" in out
        assert "GameCore_Tuner: not present" in out
        assert "No game is loaded" in out
        assert "Current turn" not in out
        # Only the hello check ran; nothing touched Game.* at the main menu.
        assert [idx for idx, _ in commands] == [0]
        assert not any("Game." in lua for _, lua in commands)

    def test_hello_failure_does_not_fail_a_readable_game(self, capsys):
        exit_code, _ = _run_script(ISSUE_33_TOKENS, broken_states=(0,))
        out = capsys.readouterr().out

        assert exit_code == 0
        assert "No output received" in out
        assert "Current turn: 42" in out

    def test_fails_when_no_lua_runs_at_main_menu(self, capsys):
        exit_code, _ = _run_script(MAIN_MENU_TOKENS, broken_states=(0,))

        assert exit_code == 1
        assert "Test FAILED" in capsys.readouterr().out

    def test_fails_when_turn_cannot_be_read(self, capsys):
        exit_code, _ = _run_script(ISSUE_33_TOKENS, broken_states=(58,))
        out = capsys.readouterr().out

        assert exit_code == 1
        assert "could not read the turn number" in out
        assert "Test FAILED" in out
