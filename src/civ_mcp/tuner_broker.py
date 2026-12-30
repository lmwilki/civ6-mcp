"""A broker that shares the game's single tuner connection between clients.

Civ VI accepts one tuner connection at a time and stops listening while it
is held. That makes the MCP server the only program that can talk to the
game, and means restarting the server drops the link. The broker holds the
one connection and lets any number of clients use it:

    game :4318  <--one connection-->  broker :43180  <--many-->  clients

It speaks the tuner's own wire protocol to its clients, so a client is an
ordinary ``GameConnection`` pointed at the broker's port. Requests run one
at a time. A command's output is relayed to the client that sent it until
the sentinel line, an ``ERR:`` reply, that client's next message, or a
period of silence. Output that arrives outside any request (a ``print``
from a game event handler, say) is dropped, as the MCP server drops it.

A starting game is left alone. Talking to the tuner while Civ VI is still
initialising can crash it, so for a settle period after the broker takes the
game's connection (30 seconds unless told otherwise) nothing a client sends
is passed on: the client is hung up on, as it is when there is no game.
While the game is at the main menu, with no game loaded, the handshake is
passed on at most once every 15 seconds and answered from memory in
between, however many clients ask. Taking the connection itself, with
nothing sent, is harmless and happens as soon as the port opens.

Run it with ``civ-mcp-broker`` (or ``python -m civ_mcp.tuner_broker``) and
leave it running. ``GameConnection`` finds it on its own; see
``settings.broker_enabled``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import socket
import struct
import time

from civ_mcp import settings, tuner_client
from civ_mcp.lua._helpers import SENTINEL
from civ_mcp.tuner_client import Message

log = logging.getLogger(__name__)

DEFAULT_BROKER_PORT = 43180
PROTOCOL_VERSION = 1
# Seconds after taking the game's connection before anything is sent on it.
DEFAULT_SETTLE = 30.0
# With no game loaded, how often a client's handshake is passed to the game.
MENU_HANDSHAKE_INTERVAL = 15.0
_HANDSHAKE_REQUESTS = ("APP:", "LSQ:")

# Requests the broker answers itself. They use the handshake tag, and a real
# game ignores them, so a client that mistakes the game for a broker (or the
# other way round) gets silence, not damage.
STATUS_REQUEST = "BRK:"  # reply: "BRK:" + JSON status
RELEASE_REQUEST = "BRK:DONE"  # "I have stopped waiting for my last command"
# Sent to a client when its command leaves the queue and goes to the game, so
# the client can start timing the reply then and not while it was queued.
DISPATCHED_NOTICE = "BRK:GO"

_HANDSHAKE_REPLY_TIMEOUT = 5.0
_FENCE = "BRK-FENCE-"
_RECONNECT_INTERVAL = 2.0


def _is_sentinel(payload: str) -> bool:
    """True for an output message whose printed value is the sentinel."""
    if not payload.startswith("O"):
        return False
    sep = payload.find(": ", 2)
    value = payload[sep + 2 :] if sep >= 0 else payload.lstrip("O").lstrip("\x00")
    return value.strip() == SENTINEL


async def _send(writer: asyncio.StreamWriter, tag: int, payload: str) -> bool:
    """Send to a client. False if the client has gone."""
    try:
        await tuner_client.send_message(writer, tag, payload)
        return True
    except (ConnectionError, OSError):
        return False


def _command_state(payload: str) -> int | None:
    """The Lua state index in a ``CMD:<index>:<lua>`` payload."""
    parts = payload.split(":", 2)
    try:
        return int(parts[1]) if len(parts) == 3 and parts[0] == "CMD" else None
    except ValueError:
        return None


class TunerBroker:
    def __init__(
        self,
        game_host: str = tuner_client.DEFAULT_HOST,
        game_port: int = tuner_client.DEFAULT_PORT,
        listen_host: str = "127.0.0.1",
        listen_port: int = DEFAULT_BROKER_PORT,
        idle_timeout: float = 30.0,
        settle: float = DEFAULT_SETTLE,
        menu_handshake_interval: float = MENU_HANDSHAKE_INTERVAL,
    ):
        self.game_host = game_host
        self.game_port = game_port
        self.listen_host = listen_host
        self.listen_port = listen_port
        # How long a command may stay silent before its turn ends. Clients
        # normally end it sooner: by the sentinel, or by saying they gave up.
        self.idle_timeout = idle_timeout
        # How long after taking the game's connection before the first byte
        # goes to it, and how often a handshake goes to a game at the menu.
        self.settle = max(0.0, settle)
        self.menu_handshake_interval = menu_handshake_interval
        self._up_since: float | None = None  # monotonic time of that connect
        # The game's last answers to APP: and LSQ:, and when LSQ: was asked.
        self._handshake_replies: dict[str, str] = {}
        self._lsq_at = 0.0
        self.has_game_states: bool | None = None  # None: not asked yet
        self.refused_settling = 0
        self.handshakes_from_memory = 0

        self._lock = asyncio.Lock()  # one request on the game link at a time
        self._up_reader: asyncio.StreamReader | None = None
        self._up_writer: asyncio.StreamWriter | None = None
        self._pump_task: asyncio.Task | None = None
        self._inbox: asyncio.Queue[Message | None] = asyncio.Queue()
        self._relaying = False
        # Lua state of a command whose turn ended before its reply did (the
        # client gave up, or it went silent). Its late output must not reach
        # whoever goes next; see _fence.
        self._unfinished_state: int | None = None
        self._fence_seq = 0
        self._server: asyncio.base_events.Server | None = None
        self._keepalive_task: asyncio.Task | None = None
        self._clients = 0
        self._client_writers: set[asyncio.StreamWriter] = set()
        self.requests = 0
        self.strays_dropped = 0
        self.abandoned = 0  # queued requests dropped because the client left

    # -- the one connection to the game -----------------------------------

    @property
    def game_connected(self) -> bool:
        return self._up_writer is not None and not self._up_writer.is_closing()

    async def _connect_game(self) -> bool:
        if self.game_connected:
            return True
        try:
            reader, writer = await tuner_client.connect(
                self.game_host, self.game_port, timeout=2.0
            )
        except (asyncio.TimeoutError, OSError):
            return False
        self._up_reader, self._up_writer = reader, writer
        self._up_since = time.monotonic()
        self._handshake_replies = {}
        self.has_game_states = None
        self._pump_task = asyncio.create_task(self._pump(reader, writer))
        log.info(
            "Connected to the game at %s:%d; sending it nothing for %.0f s",
            self.game_host,
            self.game_port,
            self.settle,
        )
        return True

    @property
    def game_for(self) -> float | None:
        """Seconds since the game's connection was taken; None without one."""
        if not self.game_connected or self._up_since is None:
            return None
        return time.monotonic() - self._up_since

    @property
    def settling(self) -> bool:
        """True while the game is connected but still being left alone."""
        held = self.game_for
        return held is not None and held < self.settle

    def _handshake_from_memory(self, request: str) -> str | None:
        """The remembered answer to APP: or LSQ:, if the game should not be
        asked again yet. Only while it has no game loaded: in a game the
        state list can change under a client, so it is always asked."""
        if request not in _HANDSHAKE_REQUESTS or self.has_game_states is not False:
            return None
        if time.monotonic() - self._lsq_at >= self.menu_handshake_interval:
            return None
        return self._handshake_replies.get(request)

    def _remember_handshake(self, request: str, reply: str) -> None:
        if request not in _HANDSHAKE_REQUESTS:
            return
        self._handshake_replies[request] = reply
        if request == "LSQ:":
            tokens = [t.strip() for t in reply.split("\x00") if t.strip()]
            states = tuner_client.pair_lua_states(tokens)
            self._lsq_at = time.monotonic()
            self.has_game_states = (
                tuner_client.find_lua_state(states, tuner_client.GAMECORE_STATE)
                is not None
                and tuner_client.find_lua_state(states, tuner_client.INGAME_STATE)
                is not None
            )

    async def _pump(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Read everything the game sends; hand it on only during a request."""
        try:
            while True:
                msg = await tuner_client.recv_message(reader)
                if self._relaying:
                    self._inbox.put_nowait(msg)
                else:
                    self.strays_dropped += 1
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        except asyncio.CancelledError:
            raise
        finally:
            if self._up_writer is writer:
                log.info("Lost the connection to the game")
                self._drop_game()
                self._unfinished_state = None
                self._inbox.put_nowait(None)  # wake a request that is waiting
                # The Lua state indexes clients hold belong to the session
                # that just ended. Hang up, so each reconnects and asks again.
                for client in list(self._client_writers):
                    with contextlib.suppress(Exception):
                        client.close()

    def _drop_game(self) -> None:
        writer, self._up_writer, self._up_reader = self._up_writer, None, None
        self._up_since = None
        self._handshake_replies = {}
        self.has_game_states = None
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()

    async def _keepalive(self) -> None:
        """Take the game's connection whenever it is free (e.g. after launch)."""
        while True:
            if not self.game_connected:
                async with self._lock:
                    await self._connect_game()
            await asyncio.sleep(_RECONNECT_INTERVAL)

    # -- clients -----------------------------------------------------------

    def status(self) -> dict:
        return {
            "v": PROTOCOL_VERSION,
            "game": self.game_connected,
            # Seconds the game's connection has been held, and whether the
            # broker is still leaving the game alone (see ``settle``).
            "game_for": None if self.game_for is None else round(self.game_for, 1),
            "settle": self.settle,
            "settling": self.settling,
            # Whether the last handshake found a game in progress
            # (GameCore_Tuner and InGame); None if none has been done yet.
            "game_states": self.has_game_states,
            "game_port": self.game_port,
            "clients": self._clients,
            "requests": self.requests,
            "strays_dropped": self.strays_dropped,
            "abandoned": self.abandoned,
        }

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._clients += 1
        self._client_writers.add(writer)
        # One read is always in flight and is never cancelled part-way: a
        # frame is two reads, and abandoning it between them loses the header.
        next_msg: asyncio.Task[Message] = asyncio.create_task(
            tuner_client.recv_message(reader)
        )
        try:
            while True:
                msg = await next_msg
                next_msg = asyncio.create_task(tuner_client.recv_message(reader))
                if msg.tag == tuner_client.TAG_HANDSHAKE and msg.payload.startswith(
                    STATUS_REQUEST
                ):
                    if msg.payload == STATUS_REQUEST:
                        await tuner_client.send_message(
                            writer,
                            tuner_client.TAG_HANDSHAKE,
                            STATUS_REQUEST + json.dumps(self.status()),
                        )
                    continue  # RELEASE_REQUEST outside a request: nothing to do
                if msg.tag == tuner_client.TAG_HANDSHAKE:
                    remembered = self._handshake_from_memory(msg.payload)
                    if remembered is not None:
                        # The game is at the menu and was asked a moment ago.
                        self.handshakes_from_memory += 1
                        await tuner_client.send_message(
                            writer, tuner_client.TAG_HANDSHAKE, remembered
                        )
                        continue
                async with self._lock:
                    if next_msg.done():
                        # While this request waited its turn the client sent
                        # something else (a release, another request) or hung
                        # up: it is no longer waiting, so do not run it.
                        self.abandoned += 1
                        continue
                    if not await self._connect_game():
                        return  # no game: hang up, as a closed tuner port would
                    if self.settling:
                        # The game may still be starting. Nothing goes to it
                        # yet: hang up, as when there is no game.
                        self.refused_settling += 1
                        return
                    if msg.tag == tuner_client.TAG_HANDSHAKE:
                        # Another client may have asked while this one waited.
                        remembered = self._handshake_from_memory(msg.payload)
                        if remembered is not None:
                            self.handshakes_from_memory += 1
                            await tuner_client.send_message(
                                writer, tuner_client.TAG_HANDSHAKE, remembered
                            )
                            continue
                    if not await self._exchange(msg, next_msg, writer):
                        return
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self._clients -= 1
            self._client_writers.discard(writer)
            next_msg.cancel()
            with contextlib.suppress(BaseException):
                await next_msg
            with contextlib.suppress(Exception):
                writer.close()

    async def _exchange(
        self,
        request: Message,
        next_msg: asyncio.Task[Message],
        writer: asyncio.StreamWriter,
    ) -> bool:
        """Send one request and relay its reply. False if the game went away."""
        assert self._up_writer is not None
        self.requests += 1
        while not self._inbox.empty():
            self._inbox.get_nowait()
        self._relaying = True
        try:
            if self._unfinished_state is not None and not await self._fence():
                return False  # hang up: the link is gone, or not yet clean

            is_command = request.tag == tuner_client.TAG_COMMAND
            try:
                await tuner_client.send_message(
                    self._up_writer, request.tag, request.payload
                )
            except (ConnectionError, OSError):
                self._drop_game()
                return False
            state = _command_state(request.payload) if is_command else None
            if is_command and not await _send(
                writer, tuner_client.TAG_HANDSHAKE, DISPATCHED_NOTICE
            ):
                self._unfinished_state = state  # the game runs it regardless
                return True

            timeout = self.idle_timeout if is_command else _HANDSHAKE_REPLY_TIMEOUT
            while True:
                from_game = asyncio.create_task(self._inbox.get())
                done, _ = await asyncio.wait(
                    {from_game, next_msg},
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if from_game not in done:
                    from_game.cancel()
                    # Silence, or the client has moved on (its next request,
                    # a release, or a hang-up). The game may still be running
                    # the command, so its output has to be fenced off.
                    self._unfinished_state = state
                    return True
                msg = from_game.result()
                if msg is None:
                    return False
                if not is_command:
                    # Only a handshake-tagged frame answers APP:/LSQ:. A late
                    # print or acknowledgement from an earlier command is not it.
                    if msg.tag != tuner_client.TAG_HANDSHAKE:
                        self.strays_dropped += 1
                        continue
                    self._remember_handshake(request.payload, msg.payload)
                    await _send(writer, msg.tag, msg.payload)
                    return True
                finished = msg.payload.startswith("ERR:") or _is_sentinel(msg.payload)
                if not await _send(writer, msg.tag, msg.payload) and not finished:
                    # The client went away mid-reply; the rest is still coming.
                    self._unfinished_state = state
                    return True
                if finished:
                    return True
        finally:
            self._relaying = False

    async def _fence(self) -> bool:
        """Discard what is left of an unfinished command.

        A Lua state runs its commands in order, so a marker printed in the
        same state comes out after everything the unfinished command prints.
        Reading up to the marker leaves the link clean for the next request.

        False means the next request must not be sent: the game went away,
        or the marker did not come back in time because the game is still
        busy with the unfinished command. In the second case the state stays
        marked unfinished, so the next request fences again, and the caller
        hangs up on its client instead of handing it someone else's output.
        """
        assert self._up_writer is not None
        state = self._unfinished_state
        self._fence_seq += 1
        marker = f"{_FENCE}{self._fence_seq}"
        try:
            await tuner_client.send_message(
                self._up_writer,
                tuner_client.TAG_COMMAND,
                f'CMD:{state}:print("{marker}")',
            )
        except (ConnectionError, OSError):
            self._drop_game()
            return False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.idle_timeout
        errored = False
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0 and errored:
                self._unfinished_state = None
                return True
            if remaining <= 0:
                log.warning("State %s is still busy with an abandoned command", state)
                return False
            try:
                msg = await asyncio.wait_for(self._inbox.get(), timeout=remaining)
            except asyncio.TimeoutError:
                continue
            if msg is None:
                return False
            if msg.payload.startswith("ERR:"):
                # Either the unfinished command failed, and the marker still
                # follows, or the state has gone and the marker itself was
                # refused. Give the marker a moment; either way that command
                # is over.
                errored = True
                deadline = min(deadline, loop.time() + 0.5)
                continue
            self.strays_dropped += 1
            if marker in msg.payload:
                self._unfinished_state = None
                return True

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_client, self.listen_host, self.listen_port
        )
        self.listen_port = self._server.sockets[0].getsockname()[1]
        self._keepalive_task = asyncio.create_task(self._keepalive())
        log.info(
            "Broker listening on %s:%d for game %s:%d",
            self.listen_host,
            self.listen_port,
            self.game_host,
            self.game_port,
        )

    async def stop(self) -> None:
        for task in (self._keepalive_task, self._pump_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        if self._server is not None:
            self._server.close()
            for writer in list(self._client_writers):
                writer.close()  # wait_closed() waits for every client
            await self._server.wait_closed()
        self._drop_game()

    async def serve_forever(self) -> None:
        await self.start()
        assert self._server is not None
        async with self._server:
            await self._server.serve_forever()


# -- finding a broker ---------------------------------------------------------


def _frame(tag: int, payload: str) -> bytes:
    data = payload.encode("utf-8") + b"\x00"
    return struct.pack(tuner_client.HEADER_FMT, len(data), tag) + data


def parse_status(payload: str) -> dict | None:
    """The status in a broker's reply to STATUS_REQUEST, or None if not one."""
    if not payload.startswith(STATUS_REQUEST):
        return None
    try:
        status = json.loads(payload[len(STATUS_REQUEST) :])
    except ValueError:
        return None
    return status if isinstance(status, dict) else None


def query_status(
    host: str = "127.0.0.1", port: int = DEFAULT_BROKER_PORT, timeout: float = 0.25
) -> dict | None:
    """Ask a broker for its status (blocking). None if no broker answers."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout * 2)
            sock.sendall(_frame(tuner_client.TAG_HANDSHAKE, STATUS_REQUEST))
            header = _recv_exactly(sock, tuner_client.HEADER_SIZE)
            length, _tag = struct.unpack(tuner_client.HEADER_FMT, header)
            if length > 65536:
                return None
            data = _recv_exactly(sock, length)
    except (OSError, EOFError):
        return None
    return parse_status(data.rstrip(b"\x00").decode("utf-8", errors="replace"))


def _recv_exactly(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError
        buf += chunk
    return buf


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Share Civ VI's single tuner connection between clients."
    )
    ap.add_argument("--port", type=int, default=DEFAULT_BROKER_PORT)
    ap.add_argument("--game-host", default=tuner_client.DEFAULT_HOST)
    ap.add_argument("--game-port", type=int, default=tuner_client.DEFAULT_PORT)
    ap.add_argument("--idle-timeout", type=float, default=30.0)
    ap.add_argument(
        "--settle",
        type=float,
        default=settings.broker_settle(),
        help="seconds to leave the game alone after taking its connection "
        f"(default {DEFAULT_SETTLE:.0f}; ${settings.BROKER_SETTLE_ENV}). A game "
        "that is still starting can crash if it is spoken to.",
    )
    ap.add_argument(
        "--status", action="store_true", help="report on a running broker and exit"
    )
    args = ap.parse_args()

    if args.status:
        status = query_status(port=args.port, timeout=1.0)
        print(json.dumps(status) if status else f"No broker on port {args.port}.")
        raise SystemExit(0 if status else 1)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S"
    )
    broker = TunerBroker(
        game_host=args.game_host,
        game_port=args.game_port,
        listen_port=args.port,
        idle_timeout=args.idle_timeout,
        settle=args.settle,
    )
    try:
        asyncio.run(broker.serve_forever())
    except KeyboardInterrupt:
        pass
    except OSError as e:
        raise SystemExit(f"Cannot listen on port {args.port}: {e}") from e


if __name__ == "__main__":
    main()
