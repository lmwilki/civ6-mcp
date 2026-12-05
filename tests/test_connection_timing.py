"""Round-trip timing of GameConnection, and the end_turn polling schedule.

No game is involved: the connection reads from an asyncio.StreamReader that
a fake writer feeds with the replies it scripts for each command.
"""

import asyncio
import socket
import struct
import sys
import time

import pytest

from civ_mcp import lua as lq
from civ_mcp import tuner_client
from civ_mcp.connection import SETTLE_SECONDS, GameConnection, LuaError, _needs_settle
from civ_mcp.end_turn import (
    PHASE1_POLL_SECONDS,
    PHASE1_POLLS,
    PHASE2_WAITS,
    _phase2_steps,
)
from civ_mcp.lua._helpers import SENTINEL

# Windows' monotonic clock ticks every ~15.6 ms, and asyncio may fire a timer
# up to one tick early.
TICK = 0.03

READ = f'print(Game.GetCurrentGameTurn()); print("{SENTINEL}")'
MOVE = (
    f'UnitManager.RequestOperation(unit, op, params); print("OK"); print("{SENTINEL}")'
)


def frame(payload: str, tag: int = tuner_client.TAG_COMMAND) -> bytes:
    data = payload.encode("utf-8") + b"\x00"
    return struct.pack(tuner_client.HEADER_FMT, len(data), tag) + data


def out(value: str) -> bytes:
    """A print() line as the game sends it."""
    return frame(f"O\x00InGame: {value}")


def reply(*lines: str) -> list[tuple[float, bytes]]:
    """Immediate reply: the lines, the sentinel and the trailing empty ack."""
    return [(0, out(line)) for line in lines] + [(0, out(SENTINEL)), (0, frame(""))]


class FakeGame:
    """The writer half: answers each CMD by feeding the connection's reader.

    ``script(lua)`` returns [(delay, frame bytes), ...]. Frames with no delay
    are buffered before the command's reply is read.
    """

    def __init__(self, script):
        self.reader = asyncio.StreamReader()
        self.script = script
        self.sent: list[tuple[float, str]] = []  # (loop time, lua)

    def write(self, data: bytes) -> None:
        loop = asyncio.get_running_loop()
        length, _tag = struct.unpack_from(tuner_client.HEADER_FMT, data)
        body = data[tuner_client.HEADER_SIZE : tuner_client.HEADER_SIZE + length]
        _, _state, lua = body.rstrip(b"\x00").decode("utf-8").split(":", 2)
        self.sent.append((loop.time(), lua))
        for delay, chunk in self.script(lua):
            if delay > 0:
                loop.call_later(delay, self.reader.feed_data, chunk)
            else:
                self.reader.feed_data(chunk)

    async def drain(self) -> None:
        pass

    def is_closing(self) -> bool:
        return False


def make_conn(script=lambda lua: reply("42")) -> tuple[GameConnection, FakeGame]:
    game = FakeGame(script)
    conn = GameConnection()
    conn._reader = game.reader
    conn._writer = game
    conn.gamecore_index = 1
    conn.ingame_index = 2
    return conn, game


def now() -> float:
    return asyncio.get_running_loop().time()


# ---------------------------------------------------------------------------
# Which Lua opens a settle window
# ---------------------------------------------------------------------------


class TestNeedsSettle:
    @pytest.mark.parametrize(
        "lua",
        [
            MOVE,
            "UI.RequestPlayerOperation(me, PlayerOperations.RESEARCH, t)",
            "CityManager.RequestOperation(city, op, params)",
            "DiplomacyManager.AddResponse(sid, me, 'POSITIVE')",
            "Network.SaveGame(gf)",
            "pPlayer:GetTechs():SetResearchingTech(idx)",
            "ContextPtr:LookUpControl('/InGame/X'):SetHide(true)",
            "local ok = pcall(Close); if not ok then pcall(OnClose) end",
            "LuaEvents.ExclusivePopupManager_Close()",
            "NotificationManager.Dismiss(me, nID)",
            "UI.SetInterfaceMode(InterfaceModeTypes.SELECTION)",
            lq.build_end_turn(),
            lq.build_sleep_unit(3),
        ],
    )
    def test_state_changes(self, lua):
        assert _needs_settle(lua)

    @pytest.mark.parametrize(
        "lua",
        [
            READ,
            "local c = ContextPtr:LookUpControl('/InGame/X') "
            f"if c and not c:IsHidden() then print('Y') end print('{SENTINEL}')",
            "print(p:GetDiplomacy():GetCloseness(other))",  # 'Close' inside a word
            lq.build_units_query(),
            lq.build_cities_query(),
            lq.build_overview_query(),
            lq.build_tech_civics_query(),
            lq.build_notifications_query(),
            lq.build_threat_scan_query(),
        ],
    )
    def test_reads(self, lua):
        assert not _needs_settle(lua)

    def test_code_after_the_sentinel(self):
        assert _needs_settle(f'print("{SENTINEL}") print("late")')
        assert _needs_settle(f'print("{SENTINEL}"); foo()')

    def test_harmless_tail(self):
        assert not _needs_settle(f'if x then print("{SENTINEL}") end\n')
        assert not _needs_settle(f'print("{SENTINEL}"); return -- done')


# ---------------------------------------------------------------------------
# tuner_client reads
# ---------------------------------------------------------------------------


LOOP_FACTORIES = [asyncio.SelectorEventLoop] + (
    [asyncio.ProactorEventLoop] if sys.platform == "win32" else []
)


class TestTunerReads:
    @pytest.mark.parametrize("cut", [5, tuner_client.HEADER_SIZE + 3])
    def test_drain_buffered_finishes_a_started_message(self, cut):
        """The rest of a half-arrived message must not open the next reply."""

        async def go():
            reader = asyncio.StreamReader()
            third = out("c")
            reader.feed_data(out("a") + out("b") + third[:cut])
            asyncio.get_running_loop().call_later(0.05, reader.feed_data, third[cut:])
            drained = await tuner_client.drain_buffered(reader)
            return [m.payload for m in drained], bytes(reader._buffer)

        drained, left = asyncio.run(go())
        assert drained == ["O\x00InGame: a", "O\x00InGame: b", "O\x00InGame: c"]
        assert left == b""

    @pytest.mark.parametrize("cut", [5, tuner_client.HEADER_SIZE + 3])
    def test_drain_buffered_leaves_a_stalled_message_untouched(self, monkeypatch, cut):
        """The header and body share one timeout, and a timeout consumes nothing."""
        monkeypatch.setattr(tuner_client, "PARTIAL_MESSAGE_TIMEOUT_SECONDS", 0.05)
        stalled = out("b")[:cut]

        async def go():
            reader = asyncio.StreamReader()
            reader.feed_data(out("a") + stalled)
            start = now()
            drained = await tuner_client.drain_buffered(reader)
            took = now() - start
            return [m.payload for m in drained], took, reader

        drained, took, reader = asyncio.run(go())
        assert drained == ["O\x00InGame: a"]
        assert took < 0.5
        assert bytes(reader._buffer) == stalled
        assert tuner_client.mid_message(reader)

    def test_drain_buffered_takes_a_message_completed_as_time_runs_out(
        self, monkeypatch
    ):
        """The rest arriving just as the timeout fires is not left behind.

        Left in the buffer, the message would look finished, so mid_message()
        would not report it and the next command would read it.
        """
        late = out("late")
        cut = tuner_client.HEADER_SIZE + 3

        async def go():
            reader = asyncio.StreamReader()
            reader.feed_data(late[:cut])

            async def times_out_as_the_rest_arrives(aw, timeout):
                aw.close()
                reader.feed_data(late[cut:])
                raise asyncio.TimeoutError

            with monkeypatch.context() as m:
                m.setattr(asyncio, "wait_for", times_out_as_the_rest_arrives)
                drained = await tuner_client.drain_buffered(reader)
            return [msg.payload for msg in drained], reader

        drained, reader = asyncio.run(go())
        assert drained == ["O\x00InGame: late"]
        assert bytes(reader._buffer) == b""
        assert not tuner_client.mid_message(reader)

    @pytest.mark.parametrize(
        "cut", [tuner_client.HEADER_SIZE, tuner_client.HEADER_SIZE + 3]
    )
    def test_a_timed_read_puts_back_the_header_of_a_stalled_message(
        self, monkeypatch, cut
    ):
        """A body that does not come leaves the stream at its message's start."""
        monkeypatch.setattr(tuner_client, "BODY_TIMEOUT_SECONDS", 0.05)
        stalled = out("stalled")

        async def go():
            reader = asyncio.StreamReader()
            reader.feed_data(out("a") + stalled[:cut])
            drained = await tuner_client.drain_messages_until(reader, now() + 0.02)
            left = bytes(reader._buffer)
            stuck = tuner_client.mid_message(reader)
            reader.feed_data(stalled[cut:])
            late = await tuner_client.recv_message_timeout(reader, timeout=0.1)
            return [m.payload for m in drained], left, stuck, late.payload

        drained, left, stuck, late = asyncio.run(go())
        assert drained == ["O\x00InGame: a"]
        assert left == stalled[:cut]
        assert stuck
        assert late == "O\x00InGame: stalled"

    def test_mid_message(self):
        async def go():
            reader = asyncio.StreamReader()
            seen = [tuner_client.mid_message(reader)]  # empty
            reader.feed_data(out("a"))
            seen.append(tuner_client.mid_message(reader))  # a whole message
            reader.feed_data(out("b")[:5])
            seen.append(tuner_client.mid_message(reader))  # starts with a whole one
            await tuner_client.recv_message(reader)
            seen.append(tuner_client.mid_message(reader))  # only the cut one left
            return seen

        assert asyncio.run(go()) == [False, False, False, True]

    def test_drain_buffered_stops_at_a_closed_connection(self):
        """EOF mid-message ends the drain instead of raising after a sentinel."""

        async def go():
            reader = asyncio.StreamReader()
            reader.feed_data(out("a") + out("b")[:5])
            reader.feed_eof()
            return [m.payload for m in await tuner_client.drain_buffered(reader)]

        assert asyncio.run(go()) == ["O\x00InGame: a"]

    @pytest.mark.parametrize("loop_factory", LOOP_FACTORIES, ids=lambda f: f.__name__)
    def test_drain_buffered_takes_what_the_socket_already_received(self, loop_factory):
        """A message that reached the socket while the loop was busy counts.

        One asyncio.sleep(0) is not enough for this on either event loop: the
        loop only notices the socket in that pass and fills the reader's
        buffer in the next.
        """

        async def go():
            ours, game = socket.socketpair()
            try:
                reader, writer = await asyncio.open_connection(sock=ours)
                await asyncio.sleep(0.05)  # the loop is now waiting on the socket
                game.sendall(out("stale"))
                time.sleep(0.05)  # block the loop while the bytes arrive
                drained = await tuner_client.drain_buffered(reader)
                writer.close()
                return [m.payload for m in drained]
            finally:
                game.close()

        assert asyncio.run(go(), loop_factory=loop_factory) == ["O\x00InGame: stale"]

    def test_drain_buffered_does_not_wait(self):
        async def go():
            reader = asyncio.StreamReader()
            start = now()
            assert await tuner_client.drain_buffered(reader) == []
            return now() - start

        assert asyncio.run(go()) < 0.05

    def test_short_timeout_does_not_split_a_message(self):
        """A header that arrives in time is read together with its body."""

        async def go():
            reader = asyncio.StreamReader()
            msg = out("whole")
            reader.feed_data(msg[: tuner_client.HEADER_SIZE])
            asyncio.get_running_loop().call_later(
                0.1, reader.feed_data, msg[tuner_client.HEADER_SIZE :] + out("next")
            )
            first = await tuner_client.recv_message_timeout(reader, timeout=0.02)
            second = await tuner_client.recv_message_timeout(reader, timeout=0.5)
            return first.payload, second.payload

        assert asyncio.run(go()) == ("O\x00InGame: whole", "O\x00InGame: next")

    def test_timeout_without_data(self):
        async def go():
            reader = asyncio.StreamReader()
            return await tuner_client.recv_message_timeout(reader, timeout=0.05)

        assert asyncio.run(go()) is None


# ---------------------------------------------------------------------------
# GameConnection round trips
# ---------------------------------------------------------------------------


class TestRoundTrips:
    def test_reads_do_not_wait(self):
        """Each round trip used to spend >= 0.3 s in drain timeouts."""

        async def go():
            conn, _game = make_conn()
            start = now()
            for _ in range(5):
                assert await conn.execute_read(READ) == ["42"]
            return now() - start

        assert asyncio.run(go()) < 0.25

    def test_late_ack_is_ignored(self):
        """An ack that trails the sentinel lands in the next read and is skipped."""
        replies = iter(
            [
                [(0, out("42")), (0, out(SENTINEL)), (0.02, frame(""))],
                [(0.05, out("43")), (0.05, out(SENTINEL))],
            ]
        )

        async def go():
            conn, _game = make_conn(lambda lua: next(replies))
            return await conn.execute_read(READ), await conn.execute_read(READ)

        assert asyncio.run(go()) == (["42"], ["43"])

    def test_state_change_delays_the_next_command(self):
        async def go():
            conn, game = make_conn(lambda lua: reply("OK"))
            assert await conn.execute_write(MOVE) == ["OK"]
            done = conn._last_done
            await conn.execute_read(READ)
            await conn.execute_read(READ)
            return game.sent[1][0] - done, game.sent[2][0] - game.sent[1][0]

        after_move, after_read = asyncio.run(go())
        assert after_move >= SETTLE_SECONDS - TICK
        assert after_read < 0.1

    def test_settle_override(self):
        async def go():
            conn, game = make_conn(lambda lua: reply("OK"))
            await conn.execute_write(MOVE, settle=False)
            await conn.execute_read(READ, settle=True)
            done = conn._last_done
            await conn.execute_read(READ)
            return game.sent[1][0] - game.sent[0][0], game.sent[2][0] - done

        after_unsettled_write, after_settled_read = asyncio.run(go())
        assert after_unsettled_write < 0.1
        assert after_settled_read >= SETTLE_SECONDS - TICK

    def test_require_settle_after_the_fact(self):
        """dismiss_popup runs its checks unsettled and settles if it closed something."""

        async def go():
            conn, game = make_conn(lambda lua: reply("DISMISSED|X"))
            await conn.execute_write("print('x')", settle=False)
            conn.require_settle()
            done = conn._last_done
            await conn.execute_read(READ)
            return game.sent[1][0] - done

        assert asyncio.run(go()) >= SETTLE_SECONDS - TICK

    def test_settle_extra_keeps_the_old_total(self):
        """settle(x) = x on top of the window, and the next send adds nothing."""

        async def go():
            conn, game = make_conn(lambda lua: reply("OK"))
            await conn.execute_write(MOVE)
            done = conn._last_done
            await conn.settle(0.2)
            waited = now() - done
            await conn.execute_read(READ)
            return waited, game.sent[1][0] - done

        waited, sent_after = asyncio.run(go())
        assert waited >= SETTLE_SECONDS + 0.2 - TICK
        assert sent_after < SETTLE_SECONDS + 0.2 + 0.1

    def test_output_after_the_sentinel_is_drained(self):
        def script(lua):
            if "late" in lua:
                return [(0, out(SENTINEL)), (0.1, out("late"))]
            return reply("fresh")

        async def go():
            conn, _game = make_conn(script)
            assert await conn.execute_write(f'print("{SENTINEL}") print("late")') == []
            return await conn.execute_read(READ)

        assert asyncio.run(go()) == ["fresh"]

    def test_timeout_drains_late_output(self):
        def script(lua):
            if "slow" in lua:
                return [(0.3, out("slow")), (0.3, out(SENTINEL))]
            return reply("fresh")

        async def go():
            conn, _game = make_conn(script)
            lines = await conn.execute_write(
                f'print("slow"); print("{SENTINEL}")', timeout=0.2
            )
            resync = conn._resync
            return lines, resync, await conn.execute_read(READ)

        assert asyncio.run(go()) == ([], True, ["fresh"])

    def test_lua_error_resyncs_before_the_next_command(self):
        def script(lua):
            if "boom" in lua:
                return [(0, frame("ERR:Runtime Error: boom")), (0.05, out("stale"))]
            return reply("fresh")

        async def go():
            conn, _game = make_conn(script)
            with pytest.raises(LuaError):
                await conn.execute_write(f'boom(); print("{SENTINEL}")')
            assert conn._resync
            return await conn.execute_read(READ), conn._resync

        assert asyncio.run(go()) == (["fresh"], False)


class TestStuckStream:
    """A stale message that stops arriving partway must not reach a reply."""

    @staticmethod
    def reconnect_to(conn: GameConnection, fresh: FakeGame) -> list[None]:
        """Make conn.reconnect() switch to ``fresh``. Returns its calls."""
        calls = []

        async def reconnect():
            calls.append(None)
            conn._reader, conn._writer = fresh.reader, fresh
            conn._resync = False

        conn.reconnect = reconnect
        return calls

    def test_reconnects_before_sending_and_runs_nothing_twice(self, monkeypatch):
        monkeypatch.setattr(tuner_client, "PARTIAL_MESSAGE_TIMEOUT_SECONDS", 0.05)
        stale = out("stale")
        cut = tuner_client.HEADER_SIZE + 3

        def old_script(lua):
            # The reply, then a stale message whose rest comes far too late.
            return reply("first") + [(0, stale[:cut]), (0.3, stale[cut:])]

        first_lua = f'print("first"); print("{SENTINEL}")'  # read-only: no settle

        async def go():
            conn, old = make_conn(old_script)
            fresh = FakeGame(lambda lua: reply("second"))
            reconnects = self.reconnect_to(conn, fresh)
            first = await conn.execute_read(first_lua)
            second = await conn.execute_read(READ)
            await asyncio.sleep(0.35)  # the stale rest lands on the old stream
            return first, second, len(reconnects), old.sent, fresh.sent

        first, second, reconnects, old_sent, fresh_sent = asyncio.run(go())
        assert (first, second) == (["first"], ["second"])
        assert reconnects == 1
        assert [lua for _, lua in old_sent] == [first_lua]
        assert [lua for _, lua in fresh_sent] == [READ]

    def test_a_body_that_stalls_during_the_settle_drain(self, monkeypatch):
        """The settle drain reads a header whose body does not come.

        The header goes back on the stream, so the next command sees the
        stuck message and is sent on a fresh connection, once.
        """
        monkeypatch.setattr(tuner_client, "BODY_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(tuner_client, "PARTIAL_MESSAGE_TIMEOUT_SECONDS", 0.05)
        stale = out("stale")
        header, rest = (
            stale[: tuner_client.HEADER_SIZE],
            stale[tuner_client.HEADER_SIZE :],
        )

        def old_script(lua):
            # The header comes in the settle window, its body far too late.
            return reply("OK") + [(0.1, header), (1.0, rest)]

        async def go():
            conn, old = make_conn(old_script)
            fresh = FakeGame(lambda lua: reply("second"))
            reconnects = self.reconnect_to(conn, fresh)
            first = await conn.execute_write(MOVE)
            second = await conn.execute_read(READ)
            return first, second, len(reconnects), old.sent, fresh.sent

        first, second, reconnects, old_sent, fresh_sent = asyncio.run(go())
        assert (first, second) == (["OK"], ["second"])
        assert reconnects == 1
        assert [lua for _, lua in old_sent] == [MOVE]
        assert [lua for _, lua in fresh_sent] == [READ]

    def test_no_reconnect_when_the_stream_is_clean(self):
        async def go():
            conn, _game = make_conn()

            async def reconnect():
                raise AssertionError("reconnected")

            conn.reconnect = reconnect
            return [await conn.execute_read(READ) for _ in range(3)]

        assert asyncio.run(go()) == [["42"]] * 3


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------


async def cancel_at(monkeypatch, name: str, nth: int, call) -> None:
    """Run ``call()`` and cancel it while it awaits the nth tuner_client.<name>()."""
    real = getattr(tuner_client, name)
    reached = asyncio.Event()
    count = 0

    async def stall(*args, **kwargs):
        nonlocal count
        count += 1
        if count == nth:
            reached.set()
            await asyncio.Event().wait()  # until cancelled
        return await real(*args, **kwargs)

    monkeypatch.setattr(tuner_client, name, stall)
    task = asyncio.create_task(call())
    await reached.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.setattr(tuner_client, name, real)


class TestCancellation:
    """A cancelled tool call stops at whatever it is awaiting, so what keeps
    the next command safe must already be recorded by then."""

    def test_after_the_sentinel_the_settle_and_resync_stay(self, monkeypatch):
        async def go():
            conn, game = make_conn(lambda lua: reply("OK"))
            # drain_buffered: 1st call before sending, 2nd after the sentinel
            await cancel_at(
                monkeypatch, "drain_buffered", 2, lambda: conn.execute_write(MOVE)
            )
            done, resync = conn._last_done, conn._resync
            assert await conn.execute_read(READ) == ["OK"]
            return resync, game.sent[1][0] - done

        resync, gap = asyncio.run(go())
        assert resync
        assert gap >= SETTLE_SECONDS - TICK

    def test_after_a_timeout_the_resync_stays(self, monkeypatch):
        """The timed-out command's late reply must not answer the next one."""

        def script(lua):
            if "slow" in lua:
                return [(0.15, out("slow")), (0.15, out(SENTINEL))]
            return [(0.1, out("fresh")), (0.1, out(SENTINEL))]

        async def go():
            conn, _game = make_conn(script)
            slow = f'print("slow"); print("{SENTINEL}")'
            # drain_messages: 1st call is the drain after the timeout
            await cancel_at(
                monkeypatch,
                "drain_messages",
                1,
                lambda: conn.execute_read(slow, timeout=0.1),
            )
            return conn._resync, await conn.execute_read(READ)

        assert asyncio.run(go()) == (True, ["fresh"])

    def test_during_the_resync_drain_the_resync_stays(self, monkeypatch):
        async def go():
            conn, game = make_conn()
            conn._resync = True  # the previous command was cut short
            await cancel_at(
                monkeypatch, "drain_messages", 1, lambda: conn.execute_read(READ)
            )
            return conn._resync, game.sent

        assert asyncio.run(go()) == (True, [])

    def test_mid_reply_a_state_change_still_settles(self, monkeypatch):
        def script(lua):
            if "RequestOperation" in lua:
                return [(0.5, out("OK")), (0.5, out(SENTINEL))]
            return reply("42")

        async def go():
            conn, game = make_conn(script)
            await cancel_at(
                monkeypatch,
                "recv_message_timeout",
                1,
                lambda: conn.execute_write(MOVE),
            )
            done, resync = conn._last_done, conn._resync
            assert await conn.execute_read(READ) == ["42"]
            return resync, game.sent[1][0] - done

        resync, gap = asyncio.run(go())
        assert resync
        assert gap >= SETTLE_SECONDS - TICK


# ---------------------------------------------------------------------------
# end_turn polling
# ---------------------------------------------------------------------------

# The Phase 2 waits before this change; the InGame checks run after each one.
OLD_PHASE2_WAITS = (
    [2.0, 2.0, 3.0, 3.0, 5.0, 5.0] + [10.0] * 6 + [15.0] * 4 + [20.0] * 4 + [30.0] * 11
)


class TestEndTurnPolling:
    def test_phase1_covers_the_same_four_seconds(self):
        assert PHASE1_POLLS * PHASE1_POLL_SECONDS == pytest.approx(4.0)

    def test_phase2_ingame_checks_keep_their_schedule(self):
        assert list(PHASE2_WAITS) == OLD_PHASE2_WAITS
        assert sum(PHASE2_WAITS) == pytest.approx(550.0)

    @pytest.mark.parametrize("wait", sorted(set(OLD_PHASE2_WAITS)))
    def test_phase2_steps(self, wait):
        steps = _phase2_steps(wait)
        assert sum(steps) == pytest.approx(wait)
        assert 1 <= len(steps) <= 5
        assert min(steps) >= 1.0  # the GameCore turn query at most once a second
