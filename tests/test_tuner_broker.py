"""The tuner broker: many clients over the game's single connection."""

from __future__ import annotations

import asyncio
import os
import struct

import pytest

from civ_mcp import game_launcher, tuner_broker, tuner_client
from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.tuner_broker import TunerBroker

TOKENS = ["0", "Main State", "58", "GameCore_Tuner", "210", "InGame"]


class FakeGame:
    """A tuner port that, like the game, serves one connection at a time."""

    def __init__(self) -> None:
        self.tokens = list(TOKENS)
        self.stray_before_lsq = False
        self.connections = 0
        self.live = 0
        self.commands: list[tuple[int, str]] = []
        self.received: list[str] = []  # every frame a client got through to us
        self.writer: asyncio.StreamWriter | None = None
        self.server: asyncio.base_events.Server | None = None
        self.port = 0

    async def start(self, port: int = 0) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.writer is not None:
            self.writer.close()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    async def push(self, text: str) -> None:
        """Unsolicited output, as a print from an event handler produces."""
        await tuner_client.send_message(
            self.writer, tuner_client.TAG_COMMAND, "O\x00InGame: " + text
        )

    async def _handle(self, reader, writer) -> None:
        if self.live:  # the real game refuses; closing at once is close enough
            writer.close()
            return
        self.connections += 1
        self.live += 1
        self.writer = writer
        try:
            while True:
                header = await reader.readexactly(tuner_client.HEADER_SIZE)
                length, _tag = struct.unpack(tuner_client.HEADER_FMT, header)
                request = (await reader.readexactly(length)).rstrip(b"\x00").decode()
                self.received.append(request)
                if "late" in request:
                    await asyncio.sleep(0.6)  # states run their commands in order
                for tag, payload in self._replies(request):
                    await tuner_client.send_message(writer, tag, payload)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.live -= 1
            writer.close()

    def _replies(self, request: str) -> list[tuple[int, str]]:
        if request == "APP:":
            return [(tuner_client.TAG_HANDSHAKE, "FakeCiv6")]
        if request == "LSQ:":
            reply = (tuner_client.TAG_HANDSHAKE, "\x00".join(self.tokens))
            if self.stray_before_lsq:
                stray = (tuner_client.TAG_COMMAND, "O\x00InGame: late print")
                return [stray, (tuner_client.TAG_COMMAND, ""), reply]
            return [reply]
        if request.startswith("BRK:"):
            return []  # the game ignores what it does not know
        _, idx, lua = request.split(":", 2)
        self.commands.append((int(idx), lua))
        out = "O\x00InGame: "
        if "boom" in lua:
            return [(tuner_client.TAG_COMMAND, "ERR:Runtime Error: boom")]
        if "silent" in lua:
            return [(tuner_client.TAG_COMMAND, out + "no sentinel follows")]
        if lua.startswith('print("') and lua.endswith('")'):
            return [(tuner_client.TAG_COMMAND, out + lua[7:-2])]  # a bare print
        return [
            (tuner_client.TAG_COMMAND, out + f"echo {lua}"),
            (tuner_client.TAG_COMMAND, out + "---END---"),
            (tuner_client.TAG_COMMAND, ""),
        ]


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    # _setup points CIV_MCP_BROKER_PORT at the broker under test.
    monkeypatch.setenv("CIV_MCP_BROKER_PORT", "1")
    monkeypatch.delenv("CIV_MCP_BROKER", raising=False)
    monkeypatch.delenv("CIV_MCP_TUNER_PORT", raising=False)


async def _setup(
    idle_timeout: float = 30.0, settle: float = 0.0, **kw
) -> tuple[FakeGame, TunerBroker]:
    game = FakeGame()
    await game.start()
    broker = TunerBroker(
        game_port=game.port,
        listen_port=0,
        idle_timeout=idle_timeout,
        settle=settle,
        **kw,
    )
    await broker.start()
    os.environ["CIV_MCP_BROKER_PORT"] = str(broker.listen_port)
    return game, broker


class TestSharing:
    def test_two_clients_share_one_game_connection(self):
        async def go():
            game, broker = await _setup()
            a = GameConnection("127.0.0.1", broker.listen_port)
            b = GameConnection("127.0.0.1", broker.listen_port)
            await a.connect()
            await b.connect()
            ra, rb = await asyncio.gather(a.execute_write("one"), b.execute_read("two"))
            assert ra == ["echo one"] and rb == ["echo two"]
            assert a.ingame_index == 210 and b.gamecore_index == 58
            assert game.connections == 1
            await a.disconnect()
            await b.disconnect()
            await broker.stop()
            await game.stop()

        run(go())

    def test_a_client_restart_keeps_the_game_link(self):
        async def go():
            game, broker = await _setup()
            for i in range(3):  # three "server restarts"
                c = GameConnection("127.0.0.1", broker.listen_port)
                await c.connect()
                assert await c.execute_write(f"run{i}") == [f"echo run{i}"]
                await c.disconnect()
            assert game.connections == 1
            await broker.stop()
            await game.stop()

        run(go())

    def test_many_interleaved_commands_keep_their_own_replies(self):
        async def go():
            game, broker = await _setup()
            conns = [GameConnection("127.0.0.1", broker.listen_port) for _ in range(4)]
            for c in conns:
                await c.connect()

            async def burst(n: int, c: GameConnection) -> list[list[str]]:
                return [await c.execute_write(f"c{n}-{i}") for i in range(10)]

            results = await asyncio.gather(*(burst(n, c) for n, c in enumerate(conns)))
            for n, replies in enumerate(results):
                assert replies == [[f"echo c{n}-{i}"] for i in range(10)]
            await broker.stop()
            await game.stop()

        run(go())

    def test_lua_errors_reach_the_client_that_caused_them(self):
        async def go():
            game, broker = await _setup()
            c = GameConnection("127.0.0.1", broker.listen_port)
            await c.connect()
            with pytest.raises(LuaError, match="boom"):
                await c.execute_write("boom")
            assert await c.execute_write("after") == ["echo after"]
            await broker.stop()
            await game.stop()

        run(go())


class TestStraysAndSilence:
    def test_unsolicited_output_is_dropped(self):
        async def go():
            game, broker = await _setup()
            c = GameConnection("127.0.0.1", broker.listen_port)
            await c.connect()
            await c.execute_write("first")
            await game.push("EVENT fired between requests")
            await asyncio.sleep(0.05)
            assert await c.execute_write("second") == ["echo second"]
            assert broker.strays_dropped >= 1
            await broker.stop()
            await game.stop()

        run(go())

    def test_a_client_that_gives_up_does_not_block_the_others(self):
        async def go():
            game, broker = await _setup(idle_timeout=30.0)
            a = GameConnection("127.0.0.1", broker.listen_port)
            b = GameConnection("127.0.0.1", broker.listen_port)
            await a.connect()
            await b.connect()
            # No sentinel: a waits out its own short timeout, then releases.
            assert await a.execute_write("silent", timeout=0.3) == [
                "no sentinel follows"
            ]
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            assert await b.execute_write("next") == ["echo next"]
            assert loop.time() - t0 < 2.0
            await broker.stop()
            await game.stop()

        run(go())

    def test_silence_ends_a_turn_without_a_release(self):
        async def go():
            game, broker = await _setup(idle_timeout=0.2)
            reader, writer = await tuner_client.connect("127.0.0.1", broker.listen_port)
            await tuner_client.send_message(
                writer, tuner_client.TAG_COMMAND, "CMD:210:silent"
            )
            go = await tuner_client.recv_message_timeout(reader, 1.0)
            assert go.payload == tuner_broker.DISPATCHED_NOTICE
            first = await tuner_client.recv_message_timeout(reader, 1.0)
            assert first.payload.endswith("no sentinel follows")
            b = GameConnection("127.0.0.1", broker.listen_port)
            await b.connect()
            assert await b.execute_write("next") == ["echo next"]
            writer.close()
            await broker.stop()
            await game.stop()

        run(go())


class TestGameComingAndGoing:
    def test_no_game_is_a_connection_error(self):
        async def go():
            game, broker = await _setup()
            await game.stop()
            await asyncio.sleep(0.05)
            c = GameConnection("127.0.0.1", broker.listen_port)
            with pytest.raises(ConnectionError):
                await c.connect()
            await broker.stop()

        run(go())

    def test_reconnects_when_the_game_restarts(self):
        async def go():
            game, broker = await _setup()
            c = GameConnection("127.0.0.1", broker.listen_port)
            await c.connect()
            assert await c.execute_write("before") == ["echo before"]
            port = game.port
            await game.stop()
            await asyncio.sleep(0.05)
            assert not broker.game_connected
            await game.start(port)
            # The client's own reconnect-and-retry gets it through.
            assert await c.execute_write("after") == ["echo after"]
            assert game.connections == 2
            await broker.stop()
            await game.stop()

        run(go())


class TestDiscovery:
    def test_status(self):
        async def go():
            game, broker = await _setup()
            status = await asyncio.to_thread(
                tuner_broker.query_status, "127.0.0.1", broker.listen_port
            )
            assert status["game"] is True and status["v"] == 1
            await game.stop()
            await asyncio.sleep(0.05)
            status = await asyncio.to_thread(
                tuner_broker.query_status, "127.0.0.1", broker.listen_port
            )
            assert status["game"] is False
            await broker.stop()

        run(go())

    def test_no_broker_is_none(self):
        async def go():
            game = FakeGame()  # a tuner port is not a broker
            await game.start()
            assert (
                await asyncio.to_thread(
                    tuner_broker.query_status, "127.0.0.1", game.port
                )
                is None
            )
            await game.stop()

        run(go())

    def test_default_connection_finds_the_broker(self, monkeypatch):
        async def go():
            game, broker = await _setup()
            c = GameConnection()
            await c.connect()
            assert c.via_broker and c.port == broker.listen_port
            assert await c.execute_write("hi") == ["echo hi"]
            await broker.stop()
            await game.stop()

        run(go())

    def test_default_connection_goes_direct_without_a_broker(self, monkeypatch):
        async def go():
            game = FakeGame()
            await game.start()
            monkeypatch.setenv("CIV_MCP_BROKER_PORT", "1")  # nothing listens there
            monkeypatch.setattr(tuner_client, "DEFAULT_PORT", game.port)
            c = GameConnection()
            await c.connect()
            assert not c.via_broker
            assert await c.execute_write("hi") == ["echo hi"]
            await c.disconnect()
            await game.stop()

        run(go())

    def test_broker_can_be_switched_off(self, monkeypatch):
        async def go():
            game, broker = await _setup()
            monkeypatch.setenv("CIV_MCP_BROKER", "0")
            monkeypatch.setattr(tuner_client, "DEFAULT_PORT", 1)
            c = GameConnection()
            with pytest.raises(ConnectionError):
                await c.connect()
            await broker.stop()
            await game.stop()

        run(go())

    def test_launcher_port_check_asks_the_broker(self, monkeypatch):
        async def go():
            game, broker = await _setup()
            monkeypatch.setattr(game_launcher, "_TUNER_PORT", 1)
            # The game's own port is taken by the broker, yet all is well.
            assert await asyncio.to_thread(game_launcher._is_tuner_port_open)
            await broker.stop()
            await game.stop()

        run(go())


class TestReviewCases:
    def test_late_output_of_an_abandoned_command_stays_out_of_the_next_reply(self):
        async def go():
            game, broker = await _setup()
            a = GameConnection("127.0.0.1", broker.listen_port)
            b = GameConnection("127.0.0.1", broker.listen_port)
            await a.connect()
            await b.connect()
            # a gives up after 0.2s; the game answers "late" 0.6s in.
            assert await a.execute_write("late", timeout=0.2) == []
            assert await b.execute_write("next") == ["echo next"]
            assert await a.execute_write("again") == ["echo again"]
            await broker.stop()
            await game.stop()

        run(go())

    def test_waiting_in_the_queue_does_not_use_up_the_timeout(self):
        async def go():
            game, broker = await _setup()
            a = GameConnection("127.0.0.1", broker.listen_port)
            b = GameConnection("127.0.0.1", broker.listen_port)
            await a.connect()
            await b.connect()
            slow = asyncio.create_task(a.execute_write("late"))
            await asyncio.sleep(0.2)  # a's command is now with the game
            # b's whole timeout is shorter than the wait behind a.
            assert await b.execute_write("next", timeout=0.3) == ["echo next"]
            assert await slow == ["echo late"]
            await broker.stop()
            await game.stop()

        run(go())

    def test_a_queued_command_is_not_run_after_its_client_gave_up(self):
        async def go():
            game, broker = await _setup()
            a = GameConnection("127.0.0.1", broker.listen_port)
            await a.connect()
            slow = asyncio.create_task(a.execute_write("late"))
            await asyncio.sleep(0.2)
            # Two raw clients queue behind it: one hangs up, one releases.
            r1, w1 = await tuner_client.connect("127.0.0.1", broker.listen_port)
            await tuner_client.send_message(
                w1, tuner_client.TAG_COMMAND, "CMD:210:dropped-by-hangup"
            )
            w1.close()
            r2, w2 = await tuner_client.connect("127.0.0.1", broker.listen_port)
            await tuner_client.send_message(
                w2, tuner_client.TAG_COMMAND, "CMD:210:dropped-by-release"
            )
            await tuner_client.send_message(
                w2, tuner_client.TAG_HANDSHAKE, tuner_broker.RELEASE_REQUEST
            )
            assert await slow == ["echo late"]
            assert await a.execute_write("after") == ["echo after"]
            ran = [lua for _, lua in game.commands]
            assert "dropped-by-hangup" not in ran and "dropped-by-release" not in ran
            assert broker.abandoned == 2
            w2.close()
            await broker.stop()
            await game.stop()

        run(go())

    def test_a_game_restart_makes_clients_look_up_their_states_again(self):
        async def go():
            game, broker = await _setup()
            c = GameConnection("127.0.0.1", broker.listen_port)
            await c.connect()
            await c.execute_write("before")
            assert game.commands[-1][0] == 210
            port = game.port
            await game.stop()
            await asyncio.sleep(0.05)
            # The new game session numbers its states differently.
            game.tokens = ["0", "Main State", "7", "GameCore_Tuner", "99", "InGame"]
            await game.start(port)
            assert await c.execute_write("after") == ["echo after"]
            assert game.commands[-1] == (99, "after")
            assert c.ingame_index == 99 and c.gamecore_index == 7
            await broker.stop()
            await game.stop()

        run(go())

    def test_a_stray_frame_is_not_taken_for_a_handshake_reply(self):
        async def go():
            game, broker = await _setup()
            game.stray_before_lsq = True
            c = GameConnection("127.0.0.1", broker.listen_port)
            await c.connect()
            assert c.ingame_index == 210 and c.gamecore_index == 58
            assert await c.execute_write("hi") == ["echo hi"]
            await broker.stop()
            await game.stop()

        run(go())

    def test_a_client_that_vanishes_mid_reply_leaves_the_link_clean(self):
        async def go():
            game, broker = await _setup()
            reader, writer = await tuner_client.connect("127.0.0.1", broker.listen_port)
            await tuner_client.send_message(
                writer, tuner_client.TAG_COMMAND, "CMD:210:late"
            )
            await asyncio.sleep(0.1)
            writer.close()  # gone before the game answers
            b = GameConnection("127.0.0.1", broker.listen_port)
            await b.connect()
            assert await b.execute_write("next") == ["echo next"]
            await broker.stop()
            await game.stop()

        run(go())

    def test_a_state_that_stays_busy_does_not_hand_out_another_clients_output(self):
        async def go():
            # The fence gives up after 0.2s; the abandoned command takes 0.6s.
            game, broker = await _setup(idle_timeout=0.2)
            a = GameConnection("127.0.0.1", broker.listen_port)
            b = GameConnection("127.0.0.1", broker.listen_port)
            await a.connect()
            await b.connect()
            assert await a.execute_write("late", timeout=0.1) == []
            # b is hung up on while the state is busy, reconnects, and only
            # ever sees its own reply.
            results = []
            for _ in range(6):
                try:
                    results.append(await b.execute_write("next"))
                    break
                except ConnectionError:
                    await asyncio.sleep(0.2)
            assert results == [["echo next"]]
            await broker.stop()
            await game.stop()

        run(go())

    def test_a_handshake_waits_its_turn_behind_a_slow_command(self):
        async def go():
            game, broker = await _setup()
            a = GameConnection("127.0.0.1", broker.listen_port)
            await a.connect()
            slow = asyncio.create_task(a.execute_write("late"))
            await asyncio.sleep(0.2)
            b = GameConnection("127.0.0.1", broker.listen_port)
            await b.connect()  # APP:/LSQ: queue behind the slow command
            assert b.ingame_index == 210 and b.gamecore_index == 58
            assert await slow == ["echo late"]
            await broker.stop()
            await game.stop()

        run(go())


MENU_TOKENS = ["0", "Main State", "3", "FrontEnd"]  # no GameCore, no InGame


async def _raw_client(port: int):
    """A client that skips the status question and just talks, as an old or
    careless one would."""
    return await tuner_client.connect("127.0.0.1", port)


class TestLeavingAStartingGameAlone:
    """Civ VI can crash if the tuner is spoken to while the game is still
    starting. The broker takes the connection at once and then keeps quiet."""

    def test_the_default_settle_is_thirty_seconds(self):
        assert TunerBroker().settle == 30.0 == tuner_broker.DEFAULT_SETTLE

    def test_nothing_reaches_the_game_during_the_settle_window(self):
        async def go():
            game, broker = await _setup(settle=30.0)
            for _ in range(50):  # the keep-alive takes the connection at once
                if broker.game_connected:
                    break
                await asyncio.sleep(0.02)
            assert broker.game_connected and broker.settling
            assert game.connections == 1  # the connection itself is taken

            # A well-behaved client asks the broker first and is told to wait.
            c = GameConnection("127.0.0.1", broker.listen_port)
            with pytest.raises(ConnectionError, match="leaves a starting game alone"):
                await c.connect()

            # One that just sends a handshake, or a command, is hung up on.
            for tag, payload in (
                (tuner_client.TAG_HANDSHAKE, "APP:"),
                (tuner_client.TAG_HANDSHAKE, "LSQ:"),
                (tuner_client.TAG_COMMAND, 'CMD:58:print("hello")'),
            ):
                reader, writer = await _raw_client(broker.listen_port)
                await tuner_client.send_message(writer, tag, payload)
                assert await reader.read() == b""  # closed, nothing relayed
                writer.close()

            await asyncio.sleep(0.1)
            assert game.received == [] and game.commands == []
            assert broker.refused_settling == 3
            assert broker.game_connected  # and the link is still held
            await broker.stop()
            await game.stop()

        run(go())

    def test_status_says_how_long_the_game_has_been_held(self):
        async def go():
            game, broker = await _setup(settle=0.4)
            for _ in range(50):
                if broker.game_connected:
                    break
                await asyncio.sleep(0.02)
            ask = lambda: asyncio.to_thread(  # noqa: E731
                tuner_broker.query_status, "127.0.0.1", broker.listen_port
            )
            status = await ask()
            assert status["game"] is True and status["settling"] is True
            assert status["settle"] == 0.4 and 0 <= status["game_for"] < 0.4
            assert status["game_states"] is None
            await asyncio.sleep(0.45)
            status = await ask()
            assert status["settling"] is False and status["game_for"] >= 0.4
            assert game.received == []  # asking the broker costs the game nothing

            await game.stop()
            await asyncio.sleep(0.05)
            status = await ask()
            assert status["game"] is False and status["game_for"] is None
            assert status["settling"] is False
            await broker.stop()

        run(go())

    def test_clients_get_through_once_the_window_has_passed(self):
        async def go():
            game, broker = await _setup(settle=0.3)
            c = GameConnection("127.0.0.1", broker.listen_port)
            with pytest.raises(ConnectionError):
                await c.connect()
            await asyncio.sleep(0.35)
            await c.connect()
            assert await c.execute_write("now") == ["echo now"]
            assert game.received[:2] == ["APP:", "LSQ:"]
            await c.disconnect()
            await broker.stop()
            await game.stop()

        run(go())

    def test_a_restarted_game_is_left_alone_again(self):
        async def go():
            game, broker = await _setup(settle=0.3)
            await asyncio.sleep(0.35)
            c = GameConnection("127.0.0.1", broker.listen_port)
            await c.connect()
            port = game.port
            await game.stop()
            await asyncio.sleep(0.05)
            game.received.clear()
            await game.start(port)
            for _ in range(60):  # the keep-alive retakes the connection
                if broker.game_connected:
                    break
                await asyncio.sleep(0.1)
            assert broker.game_connected and broker.settling
            with pytest.raises(ConnectionError):
                await c.execute_write("too soon")
            assert game.received == []
            await asyncio.sleep(0.35)
            assert await c.execute_write("later") == ["echo later"]
            await broker.stop()
            await game.stop()

        run(go())

    def test_the_first_request_cannot_start_the_clock_and_slip_through(self):
        """With no keep-alive yet, a client's request is what makes the
        broker take the game's connection. It must still wait."""

        async def go():
            game = FakeGame()
            await game.start()
            broker = TunerBroker(game_port=game.port, listen_port=0, settle=30.0)
            broker._keepalive = lambda: asyncio.sleep(3600)  # never connects
            await broker.start()
            assert not broker.game_connected
            reader, writer = await _raw_client(broker.listen_port)
            await tuner_client.send_message(writer, tuner_client.TAG_HANDSHAKE, "APP:")
            assert await reader.read() == b""
            assert broker.game_connected and game.received == []
            await broker.stop()
            await game.stop()

        run(go())


class TestHandshakesAtTheMenu:
    def test_many_clients_cost_the_game_one_handshake(self):
        async def go():
            game, broker = await _setup(menu_handshake_interval=60.0)
            game.tokens = list(MENU_TOKENS)
            clients = [
                GameConnection("127.0.0.1", broker.listen_port) for _ in range(4)
            ]
            for c in clients:
                await c.connect()
                assert c.gamecore_index is None and c.app_identity == "FakeCiv6"
                assert c.lua_states == {0: "Main State", 3: "FrontEnd"}
            for c in clients:  # and each asks again, as a waiting client does
                await c.refresh_states()
            assert game.received == ["APP:", "LSQ:"]
            assert broker.handshakes_from_memory == 14  # 7 handshakes x 2 frames
            assert broker.has_game_states is False

            for key, (at, reply) in broker._handshake_replies.items():
                broker._handshake_replies[key] = (at - 61, reply)
            await asyncio.gather(*(client.refresh_states() for client in clients))
            assert game.received == ["APP:", "LSQ:", "APP:", "LSQ:"]
            for c in clients:
                await c.disconnect()
            await broker.stop()
            await game.stop()

        run(go())

    def test_a_game_that_loads_is_noticed_at_the_next_real_handshake(self):
        async def go():
            game, broker = await _setup(menu_handshake_interval=60.0)
            game.tokens = list(MENU_TOKENS)
            c = GameConnection("127.0.0.1", broker.listen_port)
            await c.connect()
            assert not c.has_game_states
            game.tokens = list(TOKENS)  # a save finishes loading
            await c.refresh_states()
            assert not c.has_game_states  # still the remembered answer
            for key, (at, reply) in broker._handshake_replies.items():
                broker._handshake_replies[key] = (at - 61, reply)
            await c.refresh_states()
            assert c.has_game_states and broker.has_game_states is True
            assert await c.execute_read("hi") == ["echo hi"]
            await c.disconnect()
            await broker.stop()
            await game.stop()

        run(go())

    def test_in_a_game_every_handshake_is_passed_on(self):
        async def go():
            game, broker = await _setup(menu_handshake_interval=60.0)
            for _ in range(3):
                c = GameConnection("127.0.0.1", broker.listen_port)
                await c.connect()
                await c.disconnect()
            assert game.received == ["APP:", "LSQ:"] * 3
            assert broker.handshakes_from_memory == 0
            await broker.stop()
            await game.stop()

        run(go())

    def test_the_remembered_answer_goes_with_the_game(self):
        async def go():
            game, broker = await _setup(menu_handshake_interval=60.0)
            game.tokens = list(MENU_TOKENS)
            c = GameConnection("127.0.0.1", broker.listen_port)
            await c.connect()
            port = game.port
            await game.stop()
            await asyncio.sleep(0.05)
            assert broker.has_game_states is None
            game.received.clear()
            game.tokens = list(TOKENS)
            await game.start(port)
            c2 = GameConnection("127.0.0.1", broker.listen_port)
            await c2.connect()  # asked afresh: this is a different game process
            assert c2.has_game_states and game.received == ["APP:", "LSQ:"]
            await broker.stop()
            await game.stop()

        run(go())
