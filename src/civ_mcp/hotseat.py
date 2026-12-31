"""Hotseat turn hand-off, for a server running on the hotseat bridge.

In a hotseat game the players share one PC and one local-player slot:

* When a seat ends its turn the game shows the next human seat's hand-off
  screen ("<PLAYER> - Save Game / Start Turn"). ``Game.GetLocalPlayer()`` is
  already that next seat, and the game is paused until Start Turn.
* The game turn number only goes up after the last human seat has played
  and the AI players have moved. Ending a turn usually leaves it unchanged.

So "wait for the turn number to advance", which is how single player ends a
turn, never finishes here. This module supplies the hotseat version: ask who
is at the keyboard (``get_status``), wait for the hand-off after an end-turn
request (``EndTurn.wait``), and press Start Turn when the seat comes round
(``begin_turn``). All of it goes through the bridge mod's named commands
``status`` and ``begin_turn``; none of it is used on the FireTuner
transport, where ``end_turn_guard`` returns None and nothing changes.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from civ_mcp import narrate as nr
from civ_mcp.connection import LuaError
from civ_mcp.mod_bridge import ModBridgeConnection, SeatNotLocalError

if TYPE_CHECKING:
    from civ_mcp.game_state import GameState

log = logging.getLogger(__name__)

# What end_turn's result starts with when the seat's turn ended and the game
# moved on to another seat. The server keys on it; it deliberately contains
# no "->", which is how the server recognises a single-player turn advance.
HANDOFF_PREFIX = "HOTSEAT: turn"

SCREEN_NONE = "none"
SCREEN_HANDOFF = "handoff"  # "<PLAYER> - Save Game / Start Turn"
SCREEN_WAIT = "wait"  # "please wait" while turns are processed
SCREEN_UNKNOWN = "unknown"


@dataclass(frozen=True)
class HotseatStatus:
    """Who is at the keyboard and what the hand-off screen is doing."""

    seat: int  # Game.GetLocalPlayer()
    turn: int
    turn_active: bool | None  # is that seat's turn active; None = could not tell
    screen: str  # one of the SCREEN_* values
    has_password: bool | None  # that seat has a hotseat password; None = could not tell
    paused: bool | None
    human_seats: tuple[int, ...] = field(default=())
    leader: str = ""

    @property
    def at_handoff(self) -> bool:
        return self.screen == SCREEN_HANDOFF

    def who(self) -> str:
        return f"seat {self.seat}" + (f" ({self.leader})" if self.leader else "")


def _tri(value: str) -> bool | None:
    return {"yes": True, "no": False}.get(value)


def parse_status(lines: list[str]) -> HotseatStatus:
    """Parse the one line the mod's ``status`` command prints."""
    if not lines:
        raise LuaError("ERR:hotseat bridge status command printed nothing")
    fields = dict(part.partition("=")[::2] for part in lines[0].split("|"))
    try:
        seat = int(fields["seat"])
        turn = int(fields["turn"])
    except (KeyError, ValueError):
        raise LuaError(f"ERR:hotseat bridge status is malformed: {lines[0]}") from None
    screen = fields.get("screen", SCREEN_UNKNOWN)
    if screen not in (SCREEN_NONE, SCREEN_HANDOFF, SCREEN_WAIT):
        screen = SCREEN_UNKNOWN
    humans = tuple(
        int(x) for x in fields.get("humans", "").split(",") if x.strip().isdigit()
    )
    leader = fields.get("leader", "")
    return HotseatStatus(
        seat=seat,
        turn=turn,
        turn_active=_tri(fields.get("active", "")),
        screen=screen,
        has_password=_tri(fields.get("password", "")),
        paused=_tri(fields.get("paused", "")),
        human_seats=humans,
        leader="" if leader == "unknown" else leader,
    )


def bridge(conn: object) -> ModBridgeConnection | None:
    """``conn`` if it is the hotseat bridge, else None (FireTuner)."""
    return conn if isinstance(conn, ModBridgeConnection) else None


async def get_status(conn: ModBridgeConnection, timeout: float = 5.0) -> HotseatStatus:
    """Ask the game who is local. Answers whoever's turn it is (not pinned)."""
    return parse_status(await conn.call("status", timeout=timeout, pinned=False))


def describe(status: HotseatStatus, my_seat: int | None) -> str:
    """The state in plain words, for the hotseat_status tool."""
    mine = my_seat is None or status.seat == my_seat
    lines = [
        f"Hotseat: {status.who()} is at the keyboard, game turn {status.turn}.",
    ]
    if my_seat is not None:
        lines.append(
            f"This server plays seat {my_seat}: "
            + ("that is you." if mine else "that is NOT you; your tools are locked.")
        )
    else:
        lines.append(
            "This server is not pinned to a seat (CIV_MCP_BRIDGE_SEAT is not set): "
            "it acts for whoever is at the keyboard."
        )
    if status.screen == SCREEN_HANDOFF:
        if not mine:
            lines.append("Their Start Turn screen is up; they have not started yet.")
        elif status.has_password:
            lines.append(
                "Your Start Turn screen is up and your seat has a hotseat password: "
                "a person must type it at the PC. The server will not enter or "
                "skip it."
            )
        else:
            lines.append("Your Start Turn screen is up: call begin_hotseat_turn.")
    elif status.screen == SCREEN_WAIT:
        lines.append("The game is processing turns (please-wait screen).")
    elif status.screen == SCREEN_NONE:
        if status.turn_active:
            lines.append(
                "Your turn is in progress." if mine else "Their turn is in progress."
            )
        elif status.turn_active is False:
            lines.append("That seat's turn is not active; the game is between turns.")
    else:
        lines.append("The hand-off screen's state could not be read.")
    if status.human_seats:
        lines.append("Human seats: " + ", ".join(str(s) for s in status.human_seats))
    return "\n".join(lines)


async def begin_turn(gs: GameState) -> str:
    """Press Start Turn on this server's own hand-off screen."""
    conn = bridge(gs.conn)
    if conn is None:
        return "Not a hotseat session: this server is connected through FireTuner."
    status = await get_status(conn)
    my_seat = conn.required_seat
    if my_seat is not None and status.seat != my_seat:
        raise SeatNotLocalError(my_seat, status.seat)
    if status.screen != SCREEN_HANDOFF:
        if status.screen == SCREEN_NONE and status.turn_active:
            return (
                f"Nothing to start: {status.who()}'s turn {status.turn} is already "
                "in progress."
            )
        return (
            f"Nothing to start: no Start Turn screen is showing "
            f"(screen: {status.screen}, {status.who()}, turn {status.turn})."
        )
    if status.has_password:
        return (
            f"Cannot start the turn: seat {status.seat} has a hotseat password. A "
            "person must type it on the Start Turn screen; the server will not "
            "enter or skip it."
        )
    # Pinned when a pin is set: the mod then refuses unless the seat is ours.
    lines = await conn.call("begin_turn")
    reply = lines[0] if lines else ""
    if reply.startswith("STARTED|"):
        # A new turn for this seat: whatever end-turn request was in flight
        # belonged to the last one.
        gs._pending_end_turn = False
        gs._pending_end_turn_from = None
        return (
            f"Turn {status.turn} started for {status.who()}. The Start Turn screen "
            "is closed and the game is unpaused."
        )
    if reply.startswith("PASSWORD_REQUIRED"):
        return (
            f"Cannot start the turn: seat {status.seat} has a hotseat password. A "
            "person must type it on the Start Turn screen."
        )
    if reply.startswith("NOT_AT_HANDOFF"):
        return "Nothing to start: the Start Turn screen is no longer showing."
    raise LuaError(f"ERR:unexpected reply from the bridge's begin_turn: {lines}")


# ---------------------------------------------------------------------------
# End of turn
# ---------------------------------------------------------------------------


class EndTurn:
    """The hotseat half of one end_turn call. See ``execute_end_turn``."""

    # How long after the request a turn that is still active counts as "the
    # request did not take" (a blocker), and how long to wait in all for the
    # hand-off when the turn did end (the AI players move after the last
    # human seat, which can take minutes).
    settle_seconds = 8.0
    total_seconds = 600.0
    status_every = 15.0

    def __init__(self, conn: ModBridgeConnection, seat: int):
        self.conn = conn
        self.seat = seat
        self._turn_lines = conn.turn_lines

    def mark(self) -> None:
        """Call just before the end-turn request is sent."""
        self._turn_lines = self.conn.turn_lines

    def _handed_off(self, turn_before: int | None, status: HotseatStatus) -> str:
        ended = "?" if turn_before is None else str(turn_before)
        if status.seat == self.seat:
            # Every other human seat is gone or was skipped: ours again.
            return (
                f"{HANDOFF_PREFIX} {ended} ended for seat {self.seat}. Turn "
                f"{status.turn} has begun and it is your seat again: the Start "
                "Turn screen is up. Call begin_hotseat_turn."
            )
        if turn_before is not None and status.turn > turn_before:
            moved = (
                f"The other players have moved and game turn {status.turn} has "
                f"begun with {status.who()} at the keyboard."
            )
        else:
            moved = (
                f"S{status.who()[1:]} is now at the keyboard; the game turn "
                f"is still {status.turn} until every human seat has played."
            )
        return (
            f"{HANDOFF_PREFIX} {ended} ended for seat {self.seat}. {moved} Your "
            "tools are locked until your seat comes round: check with "
            "hotseat_status, then call begin_hotseat_turn."
        )

    async def recheck(self, turn_before: int | None) -> str | None:
        """One more look: the hand-off message if the turn has now ended."""
        try:
            status = await get_status(self.conn)
        except (ConnectionError, LuaError):
            return None
        if status.seat != self.seat or (
            turn_before is not None and status.turn > turn_before
        ):
            return self._handed_off(turn_before, status)
        return None

    async def wait(
        self, gs: GameState, turn_before: int | None
    ) -> tuple[str | None, bool]:
        """Wait for the game to leave this seat's turn after an end-turn request.

        Returns ``(message, ended)``. A message means the call is over: the
        turn was handed off (the message starts with HANDOFF_PREFIX), the
        game ended, diplomacy paused play, or the hand-off never came. ``(None, False)`` means the
        seat's turn is still active, so the request did not take and the
        caller should report what is blocking it.

        While waiting it reads Lua.log for the mod's turn-began line and
        only sends a status command every so often: nothing is injected
        into the game in a tight loop while AI players are moving.
        """
        start = time.monotonic()
        next_status = start + 1.0
        ended = False
        while True:
            now = time.monotonic()
            elapsed = now - start
            if elapsed >= self.total_seconds:
                break
            got_line = await self.conn.wait_for_turn_line(
                self._turn_lines, timeout=max(0.05, min(1.0, next_status - now))
            )
            if got_line:
                self._turn_lines = self.conn.turn_lines
            if not got_line and time.monotonic() < next_status:
                continue
            elapsed = time.monotonic() - start
            next_status = time.monotonic() + (
                1.5 if elapsed < self.settle_seconds else self.status_every
            )
            try:
                status = await get_status(self.conn)
            except (ConnectionError, LuaError) as e:
                # Busy between turns; the next look will tell.
                log.debug("Hotseat status failed while waiting for hand-off: %s", e)
                continue
            if status.seat != self.seat or (
                turn_before is not None and status.turn > turn_before
            ):
                return self._handed_off(turn_before, status), True
            if status.turn_active is False:
                ended = True
            elif not ended and elapsed >= self.settle_seconds:
                return None, False
            if ended and elapsed >= self.settle_seconds:
                # Our turn is over and nobody else is local yet: the AI
                # players are moving. A win or loss can land here.
                try:
                    gameover = await gs.check_game_over()
                except SeatNotLocalError:
                    continue  # handed off this instant; the next status says so
                if gameover is not None:
                    gs._last_game_over = gameover
                    return _game_over_text(gameover), True
                # Unlike FireTuner the bridge stays in the UI context. Check
                # only on the slow status poll and never answer for the player.
                try:
                    sessions = await gs.get_diplomacy_sessions()
                    if sessions:
                        return (
                            "Turn paused for diplomacy. Use respond_to_diplomacy "
                            "or respond_to_trade, then call end_turn again.\n"
                            + nr.narrate_diplomacy_sessions(sessions)
                        ), True
                except SeatNotLocalError:
                    continue
                except (ConnectionError, LuaError, ValueError):
                    log.debug("Hotseat diplomacy probe failed", exc_info=True)
                try:
                    deals = await gs.get_pending_deals()
                    if deals:
                        return (
                            "Turn paused for trade. Use respond_to_trade, then "
                            "call end_turn again.\n" + nr.narrate_pending_deals(deals)
                        ), True
                except SeatNotLocalError:
                    continue
                except (ConnectionError, LuaError, ValueError):
                    log.debug("Hotseat deal probe failed", exc_info=True)
        waited = int(time.monotonic() - start)
        if not ended:
            return None, False
        return (
            f"End turn was accepted for seat {self.seat} (turn "
            f"{'?' if turn_before is None else turn_before}), but the game has not "
            f"handed off to another seat after {waited}s. The other players' turns "
            "may still be running. Check with hotseat_status."
        ), True


def _game_over_text(gameover: object) -> str:
    vtype = gameover.victory_type.replace("VICTORY_", "").replace("_", " ").title()
    if gameover.is_defeat:
        return (
            f"GAME OVER — DEFEAT. {gameover.winner_leader} of "
            f"{gameover.winner_name} won a {vtype} victory. The game has ended. "
            "No further actions are possible."
        )
    return f"GAME OVER — VICTORY! You won a {vtype} victory! The game has ended."


async def end_turn_guard(gs: GameState) -> tuple[EndTurn | None, str | None]:
    """Hotseat checks before end_turn does anything.

    ``(None, None)`` on FireTuner. On the bridge, either an ``EndTurn`` to
    wait with, or a message that ends the call at once: another seat is at
    the keyboard, or this seat has not pressed Start Turn yet.
    """
    conn = bridge(gs.conn)
    if conn is None:
        return None, None
    status = await get_status(conn)
    seat = conn.required_seat if conn.required_seat is not None else status.seat
    if status.seat != seat:
        raise SeatNotLocalError(seat, status.seat)
    if status.at_handoff:
        if status.has_password:
            return None, (
                f"Cannot end turn: seat {seat}'s Start Turn screen is up and the "
                "seat has a hotseat password. A person must type it at the PC."
            )
        return None, (
            f"Cannot end turn: seat {seat}'s Start Turn screen is still up, so "
            "the turn has not started. Call begin_hotseat_turn first."
        )
    if gs._pending_end_turn and gs._pending_end_turn_from not in (None, status.turn):
        # A request from an earlier game turn cannot still be in flight.
        gs._pending_end_turn = False
        gs._pending_end_turn_from = None
    return EndTurn(conn, seat), None


__all__ = [
    "HANDOFF_PREFIX",
    "EndTurn",
    "HotseatStatus",
    "begin_turn",
    "bridge",
    "describe",
    "end_turn_guard",
    "get_status",
    "parse_status",
]
