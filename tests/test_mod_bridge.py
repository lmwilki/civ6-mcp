"""The hotseat bridge transport (civ_mcp.mod_bridge), offline.

No game is involved. The game side is one of two fakes from
``hotseat_bridge_fakes``: the mod's real Lua under lupa with stubbed game
globals (the ``lua_mod`` tests, skipped without lupa), or a scripted thread
that appends prepared lines to a temporary Lua.log.

Run with: uv run --frozen pytest tests/test_mod_bridge.py
"""

from __future__ import annotations

import asyncio

import pytest
from hotseat_bridge_fakes import (
    ScriptedMod,
    install_mod,
    lua_game_thread,
    reply_frames,
)

from civ_mcp import settings
from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.lua._helpers import SENTINEL
from civ_mcp.mod_bridge import (
    MOD_DIR_NAME,
    BridgeReplyError,
    LogTail,
    ModBridgeConnection,
    SeatNotLocalError,
    create_connection,
    default_lua_log,
    default_mods_dir,
    render_command,
)

try:
    import lupa.lua51  # noqa: F401

    HAVE_LUPA = True
except ImportError:
    HAVE_LUPA = False

lua_mod = pytest.mark.skipif(not HAVE_LUPA, reason="needs lupa")


class Env:
    """A temporary Mods folder with the mod "installed", and a Lua.log."""

    def __init__(self, tmp_path):
        self.mods = tmp_path / "Mods"
        self.command_file = install_mod(self.mods)
        self.log = tmp_path / "Logs" / "Lua.log"
        self.log.parent.mkdir()
        self.log.write_bytes(b"InGame: some earlier line\r\n")

    def connection(self, **kw) -> ModBridgeConnection:
        kw.setdefault("seat", None)  # unpinned unless the test pins it
        conn = ModBridgeConnection(mods_dir=self.mods, lua_log=self.log, **kw)
        conn.poll_interval = 0.005
        return conn

    def scripted(self, responder=lambda request_id, text: None) -> ScriptedMod:
        return ScriptedMod(self.command_file, self.log, responder)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


# ---------------------------------------------------------------------------
# Against the mod's real Lua
# ---------------------------------------------------------------------------


@lua_mod
def test_round_trip_through_the_real_mod_lua(env):
    async def run():
        conn = env.connection()
        assert not conn.is_connected
        await conn.connect()
        assert conn.is_connected
        assert (conn.gamecore_index, conn.ingame_index) == (0, 0)
        assert conn.lua_states == {} and conn.has_gamecore is False
        assert conn.status.active and conn.status.mode == "raw-lua"
        written = await conn.execute_write(
            f'print("A|1|x") print("B|2|y") print("{SENTINEL}") print("late")',
            replay_on_disconnect=False,
        )
        read = await conn.execute_read('print(1 + 1) print("---END---")')
        no_sentinel = await conn.execute_write('print("z")')
        # Code meant for another Lua state must never run in the bridge's own.
        with pytest.raises(LuaError, match="ERR:UNSUPPORTED"):
            await conn.execute_in_state(7, "ContextPtr:SetHide(true)")
        return conn, written, read, no_sentinel

    with lua_game_thread(env.command_file, env.log, seat=2, turn=17):
        conn, written, read, no_sentinel = asyncio.run(run())
    # Same shape as GameConnection: printed lines up to the sentinel.
    assert written == ["A|1|x", "B|2|y"]
    assert read == ["2"]
    assert no_sentinel == ["z"]  # no sentinel printed: everything comes back
    assert (conn.local_seat, conn.game_turn) == (2, 17)
    # The command file is idle again and no temporary file is left behind.
    assert "C6HB_COMMAND = nil" in env.command_file.read_text(encoding="utf-8")
    assert [p.name for p in env.command_file.parent.iterdir()] == ["c6hb_command.lua"]


@lua_mod
def test_multi_chunk_reply_through_the_real_mod_lua(env):
    code = (
        'print(string.rep("ab", 2600)) '
        'print("é" .. string.rep("ü", 1400)) '
        'print("tail") print("---END---")'
    )

    async def run():
        conn = env.connection()
        return await conn.execute_write(code)

    with lua_game_thread(env.command_file, env.log):
        lines = asyncio.run(run())
    assert lines == ["ab" * 2600, "é" + "ü" * 1400, "tail"]
    # ...and every line the mod printed fits well inside the game's limit.
    longest = max(len(raw) for raw in env.log.read_bytes().split(b"\r\n"))
    assert longest <= 1300


@lua_mod
def test_lua_errors_through_the_real_mod_lua(env):
    async def run():
        conn = env.connection()
        with pytest.raises(LuaError, match=r"^ERR:runtime: .*boom"):
            await conn.execute_write('print("x") error("boom")')
        with pytest.raises(LuaError, match=r"^ERR:compile: "):
            await conn.execute_write("not lua at all")
        # An ERR: line the query printed itself is data, as with FireTuner.
        lines = await conn.execute_write('print("ERR:NO_UNIT") print("---END---")')
        assert conn.is_connected
        return lines

    with lua_game_thread(env.command_file, env.log):
        assert asyncio.run(run()) == ["ERR:NO_UNIT"]


@lua_mod
def test_awkward_lua_source_survives_the_command_file(env):
    code = (
        'local s = [==[a ]] b]==] .. "q\\"\\\\" .. \'\\t\'\nprint(s)\nprint("日本|x")'
    )

    async def run():
        return await env.connection().execute_write(code)

    with lua_game_thread(env.command_file, env.log):
        assert asyncio.run(run()) == ['a ]] bq"\\\t', "日本|x"]


@lua_mod
def test_bridge_off_outside_hotseat_fails_to_connect(env):
    async def run():
        conn = env.connection()
        conn.connect_timeout = conn.min_timeout = 0.3
        # Wait for the mod to have printed its start line.
        for _ in range(200):
            if b"C6HB|0|S|" in env.log.read_bytes():
                break
            await asyncio.sleep(0.01)
        with pytest.raises(ConnectionError, match="not a hotseat session"):
            await conn.connect()
        assert not conn.is_connected

    with lua_game_thread(env.command_file, env.log, hotseat=False):
        asyncio.run(run())
    # The mod never touched the command, so there are no reply lines at all.
    assert env.log.read_bytes().count(b"C6HB|") == 1


@lua_mod
def test_seat_pin_and_named_commands(env):
    async def run():
        other = env.connection(seat=4)
        await other.connect()  # the handshake is not pinned: the bridge is alive
        with pytest.raises(SeatNotLocalError) as info:
            await other.execute_write("RAN = true print(1)")
        assert (info.value.required_seat, info.value.local_seat) == (4, 3)
        assert "it is seat 3's turn" in str(info.value)
        assert not isinstance(info.value, (LuaError, ConnectionError))
        assert other.is_connected
        with pytest.raises(SeatNotLocalError):
            await other.call("echo", "x")
        # ...but an unpinned call answers whoever is local.
        status = await other.call("status", pinned=False)
        mine = env.connection(seat=3)
        return status, await mine.call("ping"), await mine.call("echo", "hi")

    with lua_game_thread(env.command_file, env.log, seat=3) as thread:
        status, ping, echo = asyncio.run(run())
    assert status[0].startswith("seat=3|turn=41|active=yes|screen=none|")
    assert (ping, echo) == (["pong"], ["hi"])
    assert thread.box["game"].lua.globals().RAN is None


def test_direct_construction_reads_the_seat_pin_from_the_environment(env, monkeypatch):
    monkeypatch.setenv("CIV_MCP_BRIDGE_SEAT", "2")
    assert ModBridgeConnection(mods_dir=env.mods, lua_log=env.log).required_seat == 2
    assert env.connection(seat=None).required_seat is None  # explicitly unpinned
    assert env.connection(seat=5).required_seat == 5
    monkeypatch.delenv("CIV_MCP_BRIDGE_SEAT")
    assert ModBridgeConnection(mods_dir=env.mods, lua_log=env.log).required_seat is None
    monkeypatch.setenv("CIV_MCP_BRIDGE_SEAT", "two")
    with pytest.raises(ValueError, match="CIV_MCP_BRIDGE_SEAT"):
        ModBridgeConnection(mods_dir=env.mods, lua_log=env.log)


# ---------------------------------------------------------------------------
# Against scripted replies
# ---------------------------------------------------------------------------


def _run_one(env, mod: ScriptedMod, code: str = "print('q')", **attrs):
    timeout = attrs.get("min_timeout", 5.0)

    async def run():
        conn = env.connection()
        for name, value in attrs.items():
            setattr(conn, name, value)
        await conn.connect()
        try:
            return conn, await conn.execute_write(code, timeout=timeout)
        except Exception as e:
            e.conn = conn
            raise

    with mod.thread():
        return asyncio.run(run())


def test_scripted_round_trip(env):
    mod = env.scripted(
        lambda rid, text: reply_frames(rid, ["a|b", "c"], seat=6, turn=9)
    )
    conn, lines = _run_one(env, mod)
    assert lines == ["a|b", "c"]
    assert (conn.local_seat, conn.game_turn) == (6, 9)


def test_scripted_multi_chunk_reply_in_any_order(env):
    def responder(rid, text):
        return [
            f"C6HB|{rid}|B|1",
            f"C6HB|{rid}|P|1|first ",
            f"C6HB|{rid}|O|3|next line",
            f"C6HB|{rid}|P|2|second ",  # chunk numbers decide, not arrival order
            f"C6HB|{rid}|O|4|---END---",
            f"C6HB|{rid}|X|4|ok|1|2",
        ]

    # Chunks 1..3 form "first second next line"? No: P1 + P2 join the O that
    # follows them, which is chunk 3.
    _, lines = _run_one(env, env.scripted(responder))
    assert lines == ["first second next line"]


def test_truncated_reply_is_detected(env):
    def responder(rid, text):
        return [
            f"C6HB|{rid}|B|1",
            f"C6HB|{rid}|O|1|one",
            # chunk 2 never reached the log
            f"C6HB|{rid}|O|3|three",
            f"C6HB|{rid}|X|3|ok|1|2",
        ]

    with pytest.raises(
        BridgeReplyError, match="truncated.*3 chunks, 2 arrived"
    ) as info:
        _run_one(env, env.scripted(responder))
    # Not a ConnectionError: the command ran, so nothing may blindly resend it.
    assert not isinstance(info.value, ConnectionError)
    assert isinstance(info.value, LuaError)


def test_reply_ending_mid_line_is_detected(env):
    def responder(rid, text):
        return [f"C6HB|{rid}|P|1|half a li", f"C6HB|{rid}|X|1|ok|1|2"]

    with pytest.raises(BridgeReplyError, match="middle of a line"):
        _run_one(env, env.scripted(responder))


def test_reply_without_end_marker_is_reported_as_incomplete(env):
    def responder(rid, text):
        return [f"C6HB|{rid}|B|1", f"C6HB|{rid}|O|1|one"]

    with pytest.raises(BridgeReplyError, match="incomplete") as info:
        _run_one(env, env.scripted(responder), min_timeout=0.3)
    assert info.value.conn.is_connected  # the bridge is there; only this reply is bad


def test_error_reply_raises_lua_error(env):
    mod = env.scripted(
        lambda rid, text: reply_frames(rid, ["partial"], error="runtime: bad thing")
    )
    with pytest.raises(LuaError, match=r"^ERR:runtime: bad thing$"):
        _run_one(env, mod)


def test_error_status_without_message_still_raises(env):
    mod = env.scripted(lambda rid, text: reply_frames(rid, [], status="error"))
    with pytest.raises(LuaError, match="^ERR:the command failed$"):
        _run_one(env, mod)


def test_stale_reply_with_another_id_is_ignored(env):
    def responder(rid, text):
        other = reply_frames("deadbeef-1", ["NOT YOURS"], seat=9, turn=99)
        mixed = ["C6HB|deadbeef-2|O|1|ALSO NOT YOURS"]
        return other + mixed + reply_frames(rid, ["mine"]) + other

    conn, lines = _run_one(env, env.scripted(responder))
    assert lines == ["mine"]
    assert conn.local_seat == 3


def test_lines_from_other_contexts_and_lookalikes_are_ignored(env):
    def responder(rid, text):
        return [
            f"C6HB|{rid}|B|1",
            f"C6HB|{rid}|O|1|InGame: C6HB|{rid}|X|0|ok|0|0",  # output that looks like a frame
            f"C6HB|{rid}|X|1|ok|1|2",
        ]

    mod = env.scripted(responder)
    mod.append(["plain game chatter", "C6HB|garbage", "C6HB|x|Z|what"])
    _, lines = _run_one(env, mod)
    assert lines == [f"InGame: C6HB|{lines[0].split('|')[1]}|X|0|ok|0|0"]


def test_timeout_when_nothing_answers(env):
    async def run():
        conn = env.connection()
        conn.connect_timeout = conn.min_timeout = 0.2
        with pytest.raises(ConnectionError, match="No reply from the hotseat bridge"):
            await conn.connect()
        assert not conn.is_connected
        assert conn.gamecore_index is None
        with pytest.raises(ConnectionError):
            await conn.execute_write("print(1)")  # ensure_connected fails the same way

    asyncio.run(run())
    assert "C6HB_COMMAND = nil" in env.command_file.read_text(encoding="utf-8")


def test_timeout_mid_session_disconnects(env):
    mod = env.scripted()  # answers the handshake, then nothing

    with pytest.raises(ConnectionError, match="No reply") as info:
        _run_one(env, mod, min_timeout=0.2)
    assert not info.value.conn.is_connected
    assert info.value.conn.lua_states == {}


def test_log_started_over_shorter_during_a_command(env):
    def responder(rid, text):
        # The game restarted: Lua.log is emptied and written from the top.
        env.log.write_bytes(b"")
        return reply_frames(rid, ["after restart"])

    env.log.write_bytes(b"InGame: filler\r\n" * 500)
    conn, lines = _run_one(env, env.scripted(responder))
    assert lines == ["after restart"]
    assert conn._tail.restarts == 1


def test_log_started_over_and_already_longer(env):
    def responder(rid, text):
        new = b"InGame: a brand new log\r\n" * 400  # longer than the old one
        env.log.write_bytes(new)
        return reply_frames(rid, ["found in the new log"])

    conn, lines = _run_one(env, env.scripted(responder))
    assert lines == ["found in the new log"]
    assert conn._tail.restarts == 1


def test_log_tail_unit(tmp_path):
    path = tmp_path / "Lua.log"
    tail = LogTail(path)
    tail.seek_end()  # no file yet
    assert tail.read_lines() == []
    path.write_bytes(b"one\r\ntwo\r\nthr")
    assert tail.read_lines() == ["one", "two"]
    with open(path, "ab") as f:
        f.write(b"ee\r\nfour\n")
    assert tail.read_lines() == ["three", "four"]
    assert tail.read_lines() == []
    path.unlink()  # gone for a moment
    assert tail.read_lines() == []
    path.write_bytes(b"new\r\n")
    assert tail.read_lines() == ["new"]
    assert tail.restarts == 1
    tail.seek_end()
    with open(path, "ab") as f:
        f.write(b"\xff\xfe bad bytes\r\n")
    assert tail.read_lines() == ["\ufffd\ufffd bad bytes"]


def test_connect_reports_a_missing_mod_or_log(tmp_path):
    async def run():
        conn = ModBridgeConnection(
            mods_dir=tmp_path / "Mods", lua_log=tmp_path / "L.log"
        )
        with pytest.raises(ConnectionError, match="Hotseat bridge mod not found"):
            await conn.connect()
        (tmp_path / "Mods" / MOD_DIR_NAME / "UI").mkdir(parents=True)
        with pytest.raises(ConnectionError, match="Lua.log not found"):
            await conn.connect()

    asyncio.run(run())


def test_connect_reads_an_off_status_already_in_the_log(env):
    env.log.write_bytes(
        b"C6HotseatBridge: C6HB|0|S|on|1|raw-lua|0|local hotseat session\r\n"
        b"InGame: later, a single player game was loaded\r\n"
        b"C6HotseatBridge: C6HB|0|S|off|1|raw-lua|0|not a hotseat session\r\n"
    )

    async def run():
        conn = env.connection()
        with pytest.raises(ConnectionError, match="switched itself off: not a hotseat"):
            await conn.connect()
        return conn

    conn = asyncio.run(run())
    assert conn.status.active is False
    # It did not even write a command.
    assert "C6HB_COMMAND = nil" in env.command_file.read_text(encoding="utf-8")


def test_bridge_going_off_mid_wait_fails_fast(env):
    def responder(rid, text):
        return ["C6HB|0|S|off|1|none|2|network multiplayer session"]

    with pytest.raises(ConnectionError, match="network multiplayer session") as info:
        _run_one(env, env.scripted(responder), min_timeout=5.0)
    assert not info.value.conn.is_connected


def test_turn_line_updates_the_seat(env):
    def responder(rid, text):
        return ["C6HB|0|T|7|12"] + [f"C6HB|{rid}|X|0|ok|7|12"]

    conn, lines = _run_one(env, env.scripted(responder))
    assert lines == []
    assert (conn.local_seat, conn.game_turn) == (7, 12)


def test_each_command_gets_a_new_id(env):
    mod = env.scripted(lambda rid, text: reply_frames(rid, ["ok"]))

    async def run():
        conn = env.connection()
        for _ in range(5):
            await conn.execute_write("print('ok')")

    with mod.thread():
        asyncio.run(run())
    assert len(mod.seen) == 6  # handshake + 5
    assert len(set(mod.seen)) == 6


# ---------------------------------------------------------------------------
# Command file text, settings
# ---------------------------------------------------------------------------


def test_render_command_validates():
    assert render_command("a-1_B", code="x").endswith(
        'C6HB_COMMAND = { id = "a-1_B", kind = "lua", code = "x" }\n'
    )
    assert (
        'seat = 2, kind = "call", name = "echo", args = { "a\\"b", 3, true, 1.5 }'
        in (render_command("i", name="echo", args=('a"b', 3, True, 1.5), seat=2))
    )
    for bad in ("", "0", "a|b", "a b", "x" * 65):
        with pytest.raises(ValueError):
            render_command(bad, code="x")
    with pytest.raises(ValueError):
        render_command("a", code="x", name="y")
    with pytest.raises(ValueError):
        render_command("a")
    with pytest.raises(ValueError):
        render_command("a", name="echo", args=({"k": 1},))
    with pytest.raises(ValueError):
        render_command("a", name="echo", args=(float("nan"),))


def test_transport_setting():
    assert settings.transport_name({}) == "tuner"
    assert settings.transport_name({"CIV_MCP_TRANSPORT": " Tuner "}) == "tuner"
    assert settings.transport_name({"CIV_MCP_TRANSPORT": "ModBridge"}) == "modbridge"
    with pytest.raises(ValueError, match="CIV_MCP_TRANSPORT"):
        settings.transport_name({"CIV_MCP_TRANSPORT": "hotseat"})


def test_create_connection(tmp_path):
    assert type(create_connection({})) is GameConnection
    conn = create_connection(
        {
            "CIV_MCP_TRANSPORT": "modbridge",
            "CIV_MCP_MODS_DIR": str(tmp_path / "M"),
            "CIV_MCP_LUA_LOG": str(tmp_path / "Lua.log"),
            "CIV_MCP_BRIDGE_SEAT": "2",
        }
    )
    assert isinstance(conn, ModBridgeConnection)
    assert (
        conn.command_path == tmp_path / "M" / MOD_DIR_NAME / "UI" / "c6hb_command.lua"
    )
    assert conn.lua_log == tmp_path / "Lua.log"
    assert conn.required_seat == 2
    with pytest.raises(ValueError, match="CIV_MCP_BRIDGE_SEAT"):
        create_connection(
            {"CIV_MCP_TRANSPORT": "modbridge", "CIV_MCP_BRIDGE_SEAT": "x"}
        )
    with pytest.raises(ValueError):
        create_connection({"CIV_MCP_TRANSPORT": "nonsense"})


def test_default_paths_name_the_game_folders():
    assert default_mods_dir({}).name == "Mods"
    assert "Civilization VI" in str(default_mods_dir({}))
    assert default_lua_log({}).name == "Lua.log"


def test_server_builds_its_connection_through_the_setting():
    import inspect

    from civ_mcp import server

    source = inspect.getsource(server.lifespan)
    assert "create_connection()" in source
    assert "GameConnection()" not in source


def test_turn_lines_are_counted_and_can_be_waited_for(env):
    async def run():
        conn = env.connection()
        await conn.connect()
        seen = conn.turn_lines
        assert await conn.wait_for_turn_line(seen, timeout=0.05) is False
        mod.append(["C6HB|0|T|5|12"])
        assert await conn.wait_for_turn_line(seen, timeout=1.0) is True
        assert (conn.local_seat, conn.game_turn, conn.turn_lines) == (5, 12, seen + 1)
        # Already seen: a caller with an old count does not wait.
        assert await conn.wait_for_turn_line(seen, timeout=0.0) is True

    mod = env.scripted()
    with mod.thread():
        asyncio.run(run())


@lua_mod
def test_concurrent_first_calls_share_one_named_handshake(env, monkeypatch):
    conn = env.connection()
    handshakes = []
    orig = conn._round_trip

    async def record(**kw):
        if kw.get("name") == "ping":
            handshakes.append(kw)
        return await orig(**kw)

    monkeypatch.setattr(conn, "_round_trip", record)

    async def run():
        assert await asyncio.gather(
            conn.call("echo", "one"), conn.call("echo", "two")
        ) == [["one"], ["two"]]
        with pytest.raises(LuaError, match="disabled"):
            await conn.execute_read("print(1)")

    with lua_game_thread(env.command_file, env.log, allow_raw_lua=False):
        asyncio.run(run())
    assert len(handshakes) == 1
    assert env.command_file.with_suffix(".txt").read_bytes() == b""
