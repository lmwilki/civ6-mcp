"""Minimal FireTuner TCP client for Civilization VI.

Implements the Firaxis Nexus wire protocol to connect to Civ 6's tuner port,
discover Lua states, and execute arbitrary Lua code in the game.

Wire format: [4-byte LE uint32 length][4-byte LE int32 tag][null-terminated payload]
Default port: 4318
"""

from __future__ import annotations

import asyncio
import struct
import sys
from dataclasses import dataclass

# Wire format constants
HEADER_FMT = "<Ii"  # little-endian: unsigned 32-bit length, signed 32-bit tag
HEADER_SIZE = struct.calcsize(HEADER_FMT)

# Tag values
TAG_HANDSHAKE = 4
TAG_COMMAND = 3
TAG_HELP = 1

# Default connection
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4318

# Upper bound on the wait for a message body once its header has arrived.
BODY_TIMEOUT_SECONDS = 5.0

# How long drain_buffered waits for the rest of a message that has started
# to arrive (header and body together). The rest is normally only
# microseconds behind.
PARTIAL_MESSAGE_TIMEOUT_SECONDS = 0.5

# Event loop passes drain_buffered yields for. On both asyncio event loops
# (selector and proactor), bytes that reached the socket while the loop was
# busy are only noticed in the first pass and copied into the reader's
# buffer in the second.
_LOOP_PASSES = 2


@dataclass
class Message:
    tag: int
    payload: str


async def send_message(writer: asyncio.StreamWriter, tag: int, payload: str) -> None:
    """Send a framed message to the game."""
    data = payload.encode("utf-8") + b"\x00"
    header = struct.pack(HEADER_FMT, len(data), tag)
    writer.write(header + data)
    await writer.drain()


def _decode(tag: int, data: bytes) -> Message:
    # Strip trailing null bytes and decode
    payload = data.rstrip(b"\x00").decode("utf-8", errors="replace")
    return Message(tag=tag, payload=payload)


async def recv_message(reader: asyncio.StreamReader) -> Message:
    """Read a single framed message from the game."""
    header = await reader.readexactly(HEADER_SIZE)
    length, tag = struct.unpack(HEADER_FMT, header)
    data = await reader.readexactly(length)
    return _decode(tag, data)


def _unread(reader: asyncio.StreamReader, data: bytes) -> None:
    """Put bytes already read back at the front of the stream."""
    buf = getattr(reader, "_buffer", None)  # CPython StreamReader internal
    if isinstance(buf, bytearray):
        buf[:0] = data


async def recv_message_timeout(
    reader: asyncio.StreamReader, timeout: float = 2.0
) -> Message | None:
    """Read a message with a timeout. Returns None on timeout.

    The timeout applies to the wait for the message to start (its header).
    Once the header is in, the body is read with at least
    BODY_TIMEOUT_SECONDS, so a short timeout cannot leave the stream between
    a header and its body (readexactly only consumes complete reads). If the
    body has still not come by then, the header is put back: the stream
    starts at that message again, and mid_message() reports it.
    """
    try:
        header = await asyncio.wait_for(
            reader.readexactly(HEADER_SIZE), timeout=timeout
        )
    except asyncio.TimeoutError:
        return None
    length, tag = struct.unpack(HEADER_FMT, header)
    try:
        data = await asyncio.wait_for(
            reader.readexactly(length), timeout=max(timeout, BODY_TIMEOUT_SECONDS)
        )
    except asyncio.TimeoutError:
        # Without its header, the rest of the message would be read as the
        # start of the next one.
        _unread(reader, header)
        return None
    return _decode(tag, data)


async def drain_messages(
    reader: asyncio.StreamReader, timeout: float = 0.5
) -> list[Message]:
    """Read all available messages until timeout (for consuming unsolicited output)."""
    messages = []
    while True:
        msg = await recv_message_timeout(reader, timeout=timeout)
        if msg is None:
            break
        messages.append(msg)
    return messages


async def drain_messages_until(
    reader: asyncio.StreamReader, deadline: float
) -> list[Message]:
    """Read and return messages until the event loop clock reaches ``deadline``."""
    loop = asyncio.get_running_loop()
    messages = []
    while (remaining := deadline - loop.time()) > 0:
        msg = await recv_message_timeout(reader, timeout=remaining)
        if msg is None:
            break
        messages.append(msg)
    return messages


def _complete_message_buffered(reader: asyncio.StreamReader) -> bool:
    """True if the reader's buffer starts with at least one whole message."""
    buf = reader._buffer  # CPython StreamReader internal (bytearray)
    if len(buf) < HEADER_SIZE:
        return False
    length, _tag = struct.unpack_from(HEADER_FMT, buf)
    return len(buf) >= HEADER_SIZE + length


def mid_message(reader: asyncio.StreamReader) -> bool:
    """True if the stream holds the start of a message whose rest is missing.

    After drain_buffered(), or a timed read that returned None, this means a
    message stopped arriving partway: whatever is read next would continue it.
    """
    buf = getattr(reader, "_buffer", None)  # CPython StreamReader internal
    return (
        isinstance(buf, bytearray)
        and len(buf) > 0
        and not _complete_message_buffered(reader)
    )


async def _read_whole_message(
    reader: asyncio.StreamReader, timeout: float
) -> Message | None:
    """Read the message at the start of the buffer once all of it is in.

    Nothing is consumed unless all of the message is in when ``timeout``
    runs out, so on a timeout (None) the stream still starts at that message.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while len(reader._buffer) < HEADER_SIZE:  # rare: the header itself is split
        if loop.time() >= deadline:
            return None
        await asyncio.sleep(0.005)
    length, tag = struct.unpack_from(HEADER_FMT, reader._buffer)
    try:
        # readexactly consumes nothing until all the bytes are there.
        data = await asyncio.wait_for(
            reader.readexactly(HEADER_SIZE + length),
            timeout=max(deadline - loop.time(), 0),
        )
    except asyncio.TimeoutError:
        if not _complete_message_buffered(reader):
            return None
        # The rest came just as the time ran out. Left in the buffer, the
        # message would look finished, so mid_message() would not report it
        # and the next command would read it as part of its reply.
        data = await reader.readexactly(HEADER_SIZE + length)
    return _decode(tag, data[HEADER_SIZE:])


async def drain_buffered(reader: asyncio.StreamReader) -> list[Message]:
    """Read and return the messages that have already arrived, without waiting.

    Unlike drain_messages() this does not wait for a timeout when nothing is
    pending, so it costs nothing when there is nothing to drain. Data the OS
    has already received counts as arrived. A message that has started to
    arrive is read once the rest is in, waiting up to
    PARTIAL_MESSAGE_TIMEOUT_SECONDS in all. If the rest does not come, the
    message is left in the buffer untouched and mid_message() reports it.
    """
    if not isinstance(getattr(reader, "_buffer", None), bytearray):
        # Not CPython's StreamReader: fall back to a short timed drain.
        return await drain_messages(reader, timeout=0.01)
    messages = []
    while True:
        for _ in range(_LOOP_PASSES):
            await asyncio.sleep(0)
        if not reader._buffer:  # bytes received but not yet read
            return messages
        while reader._buffer:
            try:
                msg = await _read_whole_message(reader, PARTIAL_MESSAGE_TIMEOUT_SECONDS)
            except asyncio.IncompleteReadError:
                # The game closed the connection mid-message. Leave that to
                # the next read: raising here, after a command's sentinel,
                # would make execute() reconnect and run the command again.
                return messages
            if msg is None:
                return messages  # the rest never came: see mid_message()
            messages.append(msg)


async def connect(
    host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, timeout: float = 5.0
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Open a TCP connection to the game's tuner port."""
    return await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)


async def handshake(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> tuple[str, list[str]]:
    """Perform the FireTuner handshake. Returns (app_identity, lua_states)."""
    # Drain any unsolicited messages first
    await drain_messages(reader, timeout=0.3)

    # APP: — get game identity
    await send_message(writer, TAG_HANDSHAKE, "APP:")
    app_msg = await recv_message_timeout(reader, timeout=5.0)
    app_identity = app_msg.payload if app_msg else "<no response>"

    # LSQ: — list Lua states
    await send_message(writer, TAG_HANDSHAKE, "LSQ:")
    lsq_msg = await recv_message_timeout(reader, timeout=5.0)
    lua_states = []
    if lsq_msg:
        # States come as null-separated or newline-separated entries
        raw = lsq_msg.payload
        lua_states = [s.strip() for s in raw.split("\x00") if s.strip()]
        if len(lua_states) <= 1 and "\n" in raw:
            lua_states = [s.strip() for s in raw.split("\n") if s.strip()]

    return app_identity, lua_states


# Lua states that only exist while a game is in progress (not at the main menu).
GAMECORE_STATE = "GameCore_Tuner"  # game-core context: read game state
INGAME_STATE = "InGame"  # UI context: issue commands


def pair_lua_states(tokens: list[str]) -> dict[int, str]:
    """Pair the raw LSQ tokens returned by handshake() into {index: name}.

    The LSQ reply is a flat list of alternating [index, name] tokens, so it
    holds twice as many entries as there are Lua states. The index is the
    number to use in ``CMD:<index>:<lua>``. A token that is not a number
    where an index is expected is skipped, to resynchronise.
    """
    states: dict[int, str] = {}
    i = 0
    while i + 1 < len(tokens):
        try:
            idx = int(tokens[i])
        except ValueError:
            i += 1
            continue
        states[idx] = tokens[i + 1]
        i += 2
    return states


def find_lua_state(states: dict[int, str], name: str) -> int | None:
    """Return the index of the first state called ``name``, or None.

    State names are not unique (e.g. SaveGameMenu is listed more than once).
    """
    for idx, state_name in states.items():
        if state_name == name:
            return idx
    return None


async def execute_lua(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    state_index: int,
    code: str,
    timeout: float = 5.0,
) -> str | None:
    """Execute Lua code in the given state. Returns response payload or None."""
    await send_message(writer, TAG_COMMAND, f"CMD:{state_index}:{code}")
    msg = await recv_message_timeout(reader, timeout=timeout)
    return msg.payload if msg else None


async def interactive_repl(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    lua_states: list[str],
) -> None:
    """Interactive Lua REPL over the tuner connection."""
    state_index = 0
    print(
        f"\nUsing Lua state {state_index}. Type 'states' to list, 'use N' to switch, 'quit' to exit.\n"
    )

    while True:
        try:
            line = await asyncio.get_running_loop().run_in_executor(
                None, lambda: input(f"[{state_index}]> ")
            )
        except (EOFError, KeyboardInterrupt):
            break

        line = line.strip()
        if not line:
            continue
        if line == "quit":
            break
        if line == "states":
            for i, s in enumerate(lua_states):
                print(f"  {i}: {s}")
            continue
        if line.startswith("use "):
            try:
                state_index = int(line.split()[1])
                print(f"Switched to state {state_index}")
            except (ValueError, IndexError):
                print("Usage: use <number>")
            continue

        result = await execute_lua(reader, writer, state_index, line)
        if result:
            print(result)
        else:
            print("(no response)")

        # Drain any extra messages (e.g. print() output)
        extras = await drain_messages(reader, timeout=0.3)
        for msg in extras:
            print(msg.payload)


async def main() -> None:
    host = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_HOST
    port = int(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_PORT

    print(f"Connecting to Civ 6 tuner at {host}:{port}...")
    try:
        reader, writer = await connect(host, port)
    except ConnectionRefusedError:
        print(f"Connection refused. Is Civ 6 running with EnableTuner=1?")
        sys.exit(1)
    except OSError as e:
        print(f"Connection failed: {e}")
        sys.exit(1)

    print("Connected! Performing handshake...\n")
    app_identity, lua_states = await handshake(reader, writer)

    print(f"Game: {app_identity}")
    print(f"Lua states ({len(lua_states)}):")
    for i, state in enumerate(lua_states):
        print(f"  {i}: {state}")

    await interactive_repl(reader, writer, lua_states)

    writer.close()
    await writer.wait_closed()
    print("\nDisconnected.")


if __name__ == "__main__":
    asyncio.run(main())
