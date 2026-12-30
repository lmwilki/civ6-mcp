"""The hotseat bridge mod's Lua, run under lupa against a stubbed game.

What is real here: every line of ``C6HotseatBridgeCore.lua`` and
``C6HotseatBridge.lua``. What is stubbed: the game (``include``, ``print``,
``GameConfiguration``, ``Game``, ``Players``, ``ContextPtr``, ``Events``),
see ``hotseat_bridge_fakes.LuaGame``. So these tests show what the mod does
with the answers it gets, not that the game gives those answers.

Run with: uv run --frozen pytest tests/test_hotseat_bridge_lua.py
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest

pytest.importorskip("lupa.lua51")

from hotseat_bridge_fakes import MOD_SOURCE, LuaGame  # noqa: E402

from civ_mcp.mod_bridge import render_command  # noqa: E402


@pytest.fixture
def command_file(tmp_path):
    path = tmp_path / "c6hb_command.lua"
    path.write_text("C6HB_COMMAND = nil\n", encoding="utf-8")
    return path


def send(game: LuaGame, request_id: str, code: str | None = None, **kw) -> list[str]:
    """Write a command, tick once, return that request's frames."""
    game.command_file.write_text(
        render_command(request_id, code=code, **kw), encoding="utf-8"
    )
    game.tick()
    return game.frames(request_id)


# ---------------------------------------------------------------------------
# Hotseat only
# ---------------------------------------------------------------------------


def _start_with(command_file, setup_lua: str = "", **options) -> LuaGame:
    game = LuaGame(command_file, **options)
    if setup_lua:
        game.lua.execute(setup_lua)
    game.start()
    return game


def _assert_off(game: LuaGame, reason_part: str) -> None:
    status = [f for f in game.frames() if f.startswith("C6HB|0|S|")]
    assert len(status) == 1
    fields = status[0].split("|")
    assert fields[3] == "off"
    assert reason_part in fields[7]
    # Off means off: no update handler, never shown, command file never read.
    assert game.stub.update is None
    assert game.stub.hidden is None
    assert game.includes("c6hb_command") == 0


OFF_CASES = [
    ("single player", "", dict(hotseat=False), "not a hotseat session"),
    ("network game", "", dict(hotseat=False, network=True), "not a hotseat session"),
    (
        "hotseat flag with network flag",
        "",
        dict(hotseat=True, network=True),
        "network multiplayer session",
    ),
    ("play by cloud", "", dict(cloud=True), "IsPlayByCloud is yes"),
    ("IsHotseat missing", "GameConfiguration.IsHotseat = nil", {}, "is missing"),
    (
        "IsHotseat raises",
        "GameConfiguration.IsHotseat = function() error('nope') end",
        {},
        "is error",
    ),
    ("IsHotseat returns nil", "", dict(hotseat=None), "is error"),
    ("IsHotseat returns a number", "", dict(hotseat=1), "is error"),
    ("no GameConfiguration", "GameConfiguration = nil", {}, "is missing"),
    (
        "IsNetworkMultiplayer missing",
        "GameConfiguration.IsNetworkMultiplayer = nil",
        {},
        "IsNetworkMultiplayer is missing",
    ),
    (
        "IsNetworkMultiplayer raises",
        "GameConfiguration.IsNetworkMultiplayer = function() error('x') end",
        {},
        "IsNetworkMultiplayer is error",
    ),
    (
        "IsPlayByCloud raises",
        "GameConfiguration.IsPlayByCloud = function() error('x') end",
        {},
        "IsPlayByCloud is error",
    ),
]


@pytest.mark.parametrize(
    "setup_lua,options,reason",
    [c[1:] for c in OFF_CASES],
    ids=[c[0] for c in OFF_CASES],
)
def test_bridge_stays_off_outside_hotseat(command_file, setup_lua, options, reason):
    game = _start_with(command_file, setup_lua, **options)
    _assert_off(game, reason)
    # A command waiting in the file is not run however long the game goes on.
    command_file.write_text(
        render_command("a1", code="RAN = true print('x')"), encoding="utf-8"
    )
    for _ in range(10):
        game.tick()
    assert game.lua.globals().RAN is None
    assert game.frames("a1") == []


def test_bridge_starts_in_hotseat(command_file):
    game = _start_with(command_file)
    assert game.frames() == ["C6HB|0|S|on|1|raw-lua|3|local hotseat session"]
    assert game.stub.hidden is False
    assert game.stub.update is not None


def test_missing_optional_check_does_not_block_hotseat(command_file):
    game = _start_with(command_file, "GameConfiguration.IsPlayByCloud = nil")
    assert game.frames()[0].startswith("C6HB|0|S|on|")


def test_bridge_stops_if_session_stops_being_hotseat(command_file):
    game = _start_with(command_file)
    game.stub.hotseat = False
    assert send(game, "a1", "RAN = true") == []
    assert game.lua.globals().RAN is None
    assert game.frames()[-1].startswith("C6HB|0|S|off|")
    reads = game.includes("c6hb_command")
    game.tick()
    assert game.includes("c6hb_command") == reads


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def test_round_trip_frames(command_file):
    game = _start_with(command_file)
    frames = send(game, "a1", 'print("hello") print("a", 2)')
    assert frames == [
        "C6HB|a1|B|1",
        "C6HB|a1|O|1|hello",
        "C6HB|a1|O|2|a\t2",
        "C6HB|a1|X|2|ok|3|41",
    ]


def test_command_runs_once_per_id(command_file):
    game = _start_with(command_file)
    code = "COUNT = (COUNT or 0) + 1 print(COUNT)"
    send(game, "a1", code)
    for _ in range(20):
        game.tick()
    assert game.lua.globals().COUNT == 1
    assert len(game.frames("a1")) == 3
    # The same code under a new id runs again; going back to the old id does not.
    send(game, "a2", code)
    send(game, "a1", code)
    assert game.lua.globals().COUNT == 2


def test_command_left_in_file_before_start_is_not_run(command_file):
    command_file.write_text(render_command("old1", code="RAN = true"), encoding="utf-8")
    game = _start_with(command_file)
    for _ in range(5):
        game.tick()
    assert game.lua.globals().RAN is None
    assert game.frames("old1") == []


def test_poll_interval(command_file):
    game = _start_with(command_file)
    reads = game.includes("c6hb_command")
    for _ in range(3):
        game.tick(0.05)
    assert game.includes("c6hb_command") == reads
    game.tick(0.05)
    assert game.includes("c6hb_command") == reads + 1


def test_half_written_or_malformed_file_is_ignored(command_file):
    game = _start_with(command_file)
    for text in (
        'C6HB_COMMAND = { id = "a1", kind = "lua", code = "print(',  # cut off
        "C6HB_COMMAND = 7\n",
        'C6HB_COMMAND = { id = 12, kind = "lua", code = "RAN = true" }\n',
        'C6HB_COMMAND = { id = "a|b", kind = "lua", code = "RAN = true" }\n',
        'C6HB_COMMAND = { id = "0", kind = "lua", code = "RAN = true" }\n',
        "",
    ):
        command_file.write_text(text, encoding="utf-8")
        game.tick()
    command_file.unlink()
    game.tick()
    assert game.lua.globals().RAN is None
    assert len(game.frames()) == 1  # only the start line
    # ... and the bridge is still alive afterwards.
    command_file.write_text("", encoding="utf-8")
    assert send(game, "a2", "print(1)")[-1] == "C6HB|a2|X|1|ok|3|41"


def test_long_line_is_chunked(command_file):
    game = _start_with(command_file)
    frames = send(game, "a1", 'print(string.rep("x", 3000)) print("after")')
    kinds = [f.split("|")[2] for f in frames]
    assert kinds == ["B", "P", "P", "O", "O", "X"]
    assert all(len(f) <= 1200 + 40 for f in frames)
    body = "".join(f.split("|", 4)[4] for f in frames[1:4])
    assert body == "x" * 3000
    assert frames[-1] == "C6HB|a1|X|4|ok|3|41"


def test_chunks_do_not_split_utf8_characters(command_file):
    game = _start_with(command_file)
    text = "é" * 1500  # two bytes each, so byte 1200 falls between characters
    frames = send(game, "a1", f'print("x{text}")')
    bodies = [f.split("|", 4)[4] for f in frames[1:-1]]
    assert len(bodies) == 3
    assert "".join(bodies) == "x" + text  # lupa decodes each as UTF-8: none is cut


def test_multi_line_print_becomes_lines(command_file):
    game = _start_with(command_file)
    frames = send(game, "a1", 'print("one\\ntwo\\r\\nthree")')
    assert frames[1:-1] == [
        "C6HB|a1|O|1|one",
        "C6HB|a1|O|2|two",
        "C6HB|a1|O|3|three",
    ]


def test_runtime_error_is_reported(command_file):
    game = _start_with(command_file)
    frames = send(game, "a1", 'print("before") error("boom")')
    assert frames[0] == "C6HB|a1|B|1"
    assert frames[1] == "C6HB|a1|O|1|before"
    assert frames[2].startswith("C6HB|a1|E|2|runtime: ")
    assert "boom" in frames[2]
    assert frames[3] == "C6HB|a1|X|2|error|3|41"
    # print is the game's again, and the next command works.
    assert game.lua.globals().print == game.game_print
    assert send(game, "a2", "print(1)")[-1] == "C6HB|a2|X|1|ok|3|41"


def test_compile_error_is_reported(command_file):
    game = _start_with(command_file)
    frames = send(game, "a1", "this is not lua")
    assert frames[1].startswith("C6HB|a1|E|1|compile: ")
    assert frames[2] == "C6HB|a1|X|1|error|3|41"


def test_long_error_is_one_bounded_line(command_file):
    game = _start_with(command_file)
    frames = send(game, "a1", 'error(string.rep("e", 5000) .. "\\nsecond line")')
    assert len(frames) == 3
    assert len(frames[1]) <= 1200 + 40
    assert "\n" not in frames[1]


def test_unknown_kind_is_an_error(command_file):
    game = _start_with(command_file)
    command_file.write_text(
        'C6HB_COMMAND = { id = "a1", kind = "shell", code = "x" }\n', encoding="utf-8"
    )
    game.tick()
    assert game.frames("a1")[1] == "C6HB|a1|E|1|unknown command kind 'shell'"


def test_reply_carries_the_current_seat(command_file):
    game = _start_with(command_file)
    assert send(game, "a1", "print(1)")[-1] == "C6HB|a1|X|1|ok|3|41"
    game.stub.seat, game.stub.turn = 5, 42  # hand-off to the next player
    game.stub.turn_begin()
    assert game.frames()[-1] == "C6HB|0|T|5|42"
    assert send(game, "a2", "print(1)")[-1] == "C6HB|a2|X|1|ok|5|42"


def test_seat_guard_refuses_another_seat(command_file):
    game = _start_with(command_file)
    frames = send(game, "a1", "RAN = true", seat=4)
    assert game.lua.globals().RAN is None
    assert frames[1].startswith("C6HB|a1|E|1|seat: command is for seat 4")
    assert frames[2] == "C6HB|a1|X|1|error|3|41"
    assert send(game, "a2", "RAN = true", seat=3)[-1] == "C6HB|a2|X|0|ok|3|41"
    assert game.lua.globals().RAN is True


# ---------------------------------------------------------------------------
# Allow-list mode
# ---------------------------------------------------------------------------


def test_named_commands_work_in_both_modes(command_file):
    for allow_raw in (True, False):
        command_file.write_text("C6HB_COMMAND = nil\n", encoding="utf-8")
        game = _start_with(command_file, allow_raw_lua=allow_raw)
        assert send(game, "p1", name="ping")[1] == "C6HB|p1|O|1|pong"
        assert send(game, "p2", name="seat")[1] == "C6HB|p2|O|1|3|41|true"
        assert send(game, "p3", name="echo", args=("hi there",))[1] == (
            "C6HB|p3|O|1|hi there"
        )


def test_allow_list_mode_refuses_raw_lua(command_file):
    game = _start_with(command_file, allow_raw_lua=False)
    assert game.frames()[0] == "C6HB|0|S|on|1|allow-list|3|local hotseat session"
    frames = send(game, "a1", "RAN = true print('x')")
    assert game.lua.globals().RAN is None
    assert frames[1].startswith("C6HB|a1|E|1|raw Lua is disabled")
    assert frames[2] == "C6HB|a1|X|1|error|3|41"


def test_allow_list_rejects_unknown_names_and_bad_arguments(command_file):
    game = _start_with(command_file, allow_raw_lua=False)
    assert send(game, "c1", name="loadstring", args=("RAN = true",))[1] == (
        "C6HB|c1|E|1|call: unknown command 'loadstring'"
    )
    assert send(game, "c2", name="echo", args=(5,))[1].startswith(
        "C6HB|c2|E|1|call echo: echo takes one string"
    )
    assert game.lua.globals().RAN is None


# ---------------------------------------------------------------------------
# Packaging
# ---------------------------------------------------------------------------


def test_modinfo_is_a_ui_only_mod_and_lists_its_files():
    modinfo = next(MOD_SOURCE.glob("*.modinfo"))
    root = ET.parse(modinfo).getroot()
    assert root.find("Properties/AffectsSavedGames").text == "0"
    actions = root.find("InGameActions")
    assert {child.tag for child in actions} == {"ImportFiles", "AddUserInterfaces"}
    assert root.find("FrontEndActions") is None
    listed = {f.text for f in root.find("Files")}
    on_disk = {
        p.relative_to(MOD_SOURCE).as_posix() for p in (MOD_SOURCE / "UI").iterdir()
    }
    assert listed == on_disk
    assert {f.text for f in actions.find("ImportFiles")} == {
        "UI/C6HotseatBridgeCore.lua",
        "UI/c6hb_command.lua",
    }
