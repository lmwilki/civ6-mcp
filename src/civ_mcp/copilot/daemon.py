"""The co-pilot daemon: one long-lived process beside the game.

    game :4318 <-> civ-mcp-broker :43180 <-+-> civ-mcp-copilot :43181 <- the page
                                           |          ^
                                           +-> MCP servers (one per agent session)
                                                      |  copilot_* tools POST here

Each agent session starts its own MCP server process, so what the page
shows cannot live in any of them. It lives here.

The daemon only reads the game. Every couple of seconds it asks GameCore for
the turn number and an event counter (one tiny call). When the turn changes
it gathers a full brief and the mini-map; when the counter moves during the
player's turn it re-reads only what the player can have changed. It never
commands a unit or city, never dismisses a popup, never ends the turn and
never moves the camera, and it starts neither the popup watcher nor the
camera controller.

It is careful with a game that is starting. Talking to the tuner while Civ
VI is still initialising can crash it, so the daemon first asks only the
broker (which answers by itself) whether the game is connected and for how
long. Until the broker has held the game's connection for a settle period
(30 seconds) the daemon sends the game nothing. After that it does one
handshake to see whether a game is loaded, repeats that at most every 15
seconds while the game sits at the main menu, and sends its first command
only once a game is in progress. Any failure doubles the wait before the
next attempt. It keeps one connection open the whole time. So the daemon,
the broker and the game can be started in any order.

Run it with ``civ-mcp-copilot`` and leave it running. Start
``civ-mcp-broker`` first: the daemon talks to the game through the broker
so that agent sessions can share the link. ``--direct`` lets it take the
game's own tuner port when no broker is running, which shuts everyone else
out until it stops.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import uvicorn

from collections.abc import Callable

from civ_mcp import settings, tuner_broker
from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.copilot import orders as standing_orders
from civ_mcp.copilot import queries
from civ_mcp.copilot.app import close_streams, create_app
from civ_mcp.copilot.brief import Brief, BriefBuilder
from civ_mcp.copilot.state import CONNECTED, NO_GAME, WAITING, DisplayState
from civ_mcp.game_state import GameState
from civ_mcp.run_id import safe_filename_part

log = logging.getLogger(__name__)

TICK_SECONDS = 2.0  # how often the turn number and event counter are read
RETRY_SECONDS = 5.0  # the first wait after a failure; doubles up to MAX_BACKOFF
MAX_BACKOFF = 60.0
# While there is no game to read, how often the broker is asked for its
# status. That request never reaches the game.
STATUS_POLL_SECONDS = 3.0
# With no game loaded (main menu, loading screen), how often the game is
# asked which Lua states it has. This is the only thing sent to it then.
MENU_HANDSHAKE_SECONDS = 15.0
# After a game's Lua states first appear, how long before the first command.
LOADED_SETTLE_SECONDS = 5.0
LIVE_MIN_GAP = 1.5  # at most one mid-turn re-read in this many seconds
LIVE_POLL_SECONDS = 10.0  # mid-turn re-read interval when hooks are not in use
# With hooks, still re-read this often: a reloaded save can leave the counter
# table behind with nothing feeding it.
HOOKED_POLL_SECONDS = 30.0
HOOK_RETRY_SECONDS = 30.0


def game_id(civ_type: str, seed: str | int) -> tuple[str, int]:
    """(civ, seed) as the telemetry files name a game."""
    civ = safe_filename_part(civ_type.replace("CIVILIZATION_", "").lower())
    try:
        return civ, int(seed)
    except (TypeError, ValueError):
        return civ, 0


def _content(brief: dict[str, Any] | None) -> dict[str, Any] | None:
    """A brief without the parts that differ on every gather."""
    if brief is None:
        return None
    return {k: v for k, v in brief.items() if k not in ("timings", "gathered_at")}


class CopilotDaemon:
    def __init__(
        self,
        state: DisplayState,
        gs: GameState,
        *,
        use_hooks: bool = True,
        orders_dir: Path | None = None,
        broker_status: Callable[[], dict[str, Any] | None] | None = None,
        settle: float = 30.0,
        loaded_settle: float = LOADED_SETTLE_SECONDS,
    ) -> None:
        self.state = state
        self.gs = gs
        self.builder = BriefBuilder(gs)
        self.use_hooks = use_hooks
        self.orders_dir = orders_dir
        self.orders: standing_orders.StandingOrders | None = None
        self.brief: Brief | None = None
        self._seed: str | None = None
        self._turn: int | None = None
        self._events = -1
        self._turn_active = True
        self._last_gather = 0.0
        self._failed_at = float("-inf")
        self._lost_reason = ""
        self._last_hook_try = float("-inf")
        self._force = False
        self._wake = asyncio.Event()
        # Asks the broker for its status without touching the game; None
        # when the daemon talks to the game directly and has nobody to ask.
        self._broker_status = broker_status
        self.settle = settle
        self.loaded_settle = loaded_settle
        self._talking = False  # a game is loaded and answering commands
        self._next_contact = 0.0  # monotonic time before which the game is not asked
        self._failures = 0
        self._states_since: float | None = None
        self.game_contacts = 0  # handshakes this daemon has started

    # -- called by the HTTP side ----------------------------------------------

    def request_refresh(self) -> None:
        """Gather a full brief on the next step, without waiting for the tick."""
        self._force = True
        self._wake.set()

    def set_autonomy(self, task: Any, level: Any) -> dict[str, Any]:
        assert self.orders is not None
        if not isinstance(task, str) or not isinstance(level, str):
            raise ValueError("task and level must be text")
        standing_orders.set_autonomy(self.orders, task, level, self.orders_dir)
        self.state.set_orders(self.orders.to_dict())
        return self.orders.to_dict()

    # -- the loop --------------------------------------------------------------

    async def run(self) -> None:
        while True:
            self._wake.clear()
            delay = await self.step()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), delay)

    async def step(self) -> float:
        """One look at the game. Returns how long to wait before the next."""
        try:
            if not self._talking:
                wait = await self._approach()
                if wait is not None:
                    return wait
            tick = await self.builder.tick()
            if tick is None:
                raise LuaError("the game did not answer the turn check")
            if not self._talking:
                log.info("A game is in progress; reading it")
            self._talking = True
            self._failures = 0
            await self._on_tick(tick)
            return TICK_SECONDS
        except (ConnectionError, OSError, asyncio.IncompleteReadError) as e:
            self._lost(str(e))
        except LuaError as e:
            # GameCore is there but not ready: a save is loading or unloading.
            self._lost(f"states not found ({e})")
        except Exception:
            log.exception("Co-pilot step failed")
            self._lost("unexpected error; see the daemon's log")
        # Back off: 5, 10, 20, 40, then 60 seconds between attempts.
        self._failures += 1
        delay = min(MAX_BACKOFF, RETRY_SECONDS * 2 ** (self._failures - 1))
        self._next_contact = time.monotonic() + delay
        return min(delay, STATUS_POLL_SECONDS) if self._broker_status else delay

    def _say(self, state: str, detail: str, via_broker: bool, log_line: str) -> None:
        self.state.set_connection(state, detail, via_broker)
        if log_line != self._lost_reason:  # say it once, not on every poll
            log.info(log_line)
            self._lost_reason = log_line

    async def _approach(self) -> float | None:
        """Get to a loaded game without disturbing one that is starting.

        Returns None when a game is in progress and may be read, otherwise
        how long to wait before looking again. Only the handshake in the
        middle reaches the game, and only after the settle period.
        """
        now = time.monotonic()
        if self._broker_status is not None:
            status = await asyncio.to_thread(self._broker_status)
            if status is None:
                self._states_since = None
                self._say(
                    WAITING,
                    "The tuner broker is not running. Start civ-mcp-broker; "
                    "Civilization VI can be started before or after.",
                    False,
                    "Waiting: no tuner broker is answering",
                )
                return STATUS_POLL_SECONDS
            if not status.get("game"):
                self._states_since = None
                self._say(
                    WAITING,
                    "The tuner broker is running. Waiting for Civilization VI "
                    "to start (with EnableTuner=1).",
                    True,
                    "Waiting: the broker is up, Civilization VI is not",
                )
                return STATUS_POLL_SECONDS
            held = float(status.get("game_for") or 0.0)
            settle = max(self.settle, float(status.get("settle") or 0.0))
            if held < settle:
                left = settle - held
                self._states_since = None
                self._say(
                    WAITING,
                    "Civilization VI is starting. Leaving it alone for about "
                    f"{left:.0f} more seconds.",
                    True,
                    f"Civilization VI appeared; sending it nothing for {settle:.0f} s",
                )
                return min(left + 0.5, STATUS_POLL_SECONDS)

        if now < self._next_contact:
            return min(self._next_contact - now, STATUS_POLL_SECONDS)

        # The one thing sent to a game that has none loaded: which Lua
        # states exist. On the connection already open, if there is one.
        conn = self.gs.conn
        self._next_contact = now + MENU_HANDSHAKE_SECONDS
        self.game_contacts += 1
        await conn.refresh_states()
        self._failures = 0
        if not conn.has_game_states:
            self._states_since = None
            self._say(
                NO_GAME,
                "Civilization VI is running, but no game is loaded yet.",
                conn.via_broker,
                "Civilization VI is at the menu; asking again every "
                f"{MENU_HANDSHAKE_SECONDS:.0f} s",
            )
            return STATUS_POLL_SECONDS
        if self._states_since is None:
            self._states_since = now
        left = self.loaded_settle - (now - self._states_since)
        if left > 0:
            self._next_contact = now  # states are there; no need to ask again
            self._say(
                NO_GAME,
                "A game is loading.",
                conn.via_broker,
                "A game is loading; first read shortly",
            )
            await asyncio.sleep(left)
        return None

    def _lost(self, reason: str) -> None:
        self._turn = None  # gather afresh when the game is back
        self._events = -1
        self._talking = False
        self._states_since = None
        if "states not found" in reason:
            self.state.set_connection(
                NO_GAME,
                "Civilization VI is running, but no game is loaded yet.",
                self.gs.conn.via_broker,
            )
        elif "handshake" in reason:
            self.state.set_connection(
                WAITING,
                "The tuner broker is running, but Civilization VI is not "
                "answering. Start the game (with EnableTuner=1).",
                True,
            )
        else:
            self.state.set_connection(
                WAITING,
                f"Nothing is answering on {self.gs.conn.host}:{self.gs.conn.port}. "
                "Start civ-mcp-broker, then Civilization VI.",
                False,
            )
        line = f"Waiting for the game: {reason}"
        if line != self._lost_reason:  # say it once, not every retry
            log.info(line)
            self._lost_reason = line

    async def _on_tick(self, tick: queries.Tick) -> None:
        conn = self.gs.conn
        self._lost_reason = ""
        self.state.set_connection(
            CONNECTED,
            "Connected through the tuner broker."
            if conn.via_broker
            else "Connected straight to the game.",
            conn.via_broker,
        )
        now = time.monotonic()

        if (
            self.use_hooks
            and tick.hooks_version != queries.HOOKS_VERSION
            and now - self._last_hook_try >= HOOK_RETRY_SECONDS
        ):
            self._last_hook_try = now
            try:
                result = await self.builder.install_hooks()
                log.info("Event hooks: %s", result)
                self._events = -1
            except LuaError as e:
                log.warning("Could not install event hooks: %s", e)

        new_game = tick.seed != self._seed
        new_turn = tick.turn != self._turn
        hooked = tick.hooks_version == queries.HOOKS_VERSION
        became_active = tick.turn_active and not self._turn_active
        self._turn_active = tick.turn_active

        if now - self._failed_at < RETRY_SECONDS and not self._force:
            return  # the last gather could not read the empire; do not hammer
        if self._force or new_game or (new_turn and tick.turn_active):
            await self._gather(tick, full=True)
        elif new_turn:
            pass  # other players are still moving; gather when the turn opens
        elif not tick.turn_active:
            self._mark_turn_active(False)
        elif now - self._last_gather >= LIVE_MIN_GAP and (
            became_active
            or (hooked and tick.events != self._events)
            or now - self._last_gather
            >= (HOOKED_POLL_SECONDS if hooked else LIVE_POLL_SECONDS)
        ):
            await self._gather(tick, full=False)

    def _mark_turn_active(self, active: bool) -> None:
        if self.brief is not None and self.brief.turn_active != active:
            self.brief.turn_active = active
            self.state.set_brief(self.brief.to_dict())

    async def _gather(self, tick: queries.Tick, *, full: bool) -> None:
        # A refresh arriving during the read must get its own full gather.
        self._force = False
        brief = await self.builder.gather(self.brief, full=full, tick=tick)
        self._last_gather = time.monotonic()
        self._events = tick.events
        if not brief.civ_type:
            # The empire read failed, so we do not know whose game this is.
            # Leave turn and seed unset: a later tick tries the lot again.
            self._failed_at = time.monotonic()
            self._turn = None
            if _content(brief.to_dict()) != _content(self.state.brief):
                self.state.set_brief(brief.to_dict())
            return
        self._seed, self._turn = tick.seed, brief.turn
        self.brief = brief

        civ, seed = game_id(brief.civ_type, tick.seed)
        new_game = self.state.set_game(
            {
                "civ": brief.civ,
                "leader": brief.leader,
                "civ_type": brief.civ_type,
                "seed": seed,
                "game_id": f"{civ}_{seed}",
            }
        )
        if new_game or self.orders is None:
            self.orders = standing_orders.load_orders(civ, seed, self.orders_dir)
            self.state.set_orders(self.orders.to_dict())
        self.state.set_turn(brief.turn)
        if _content(brief.to_dict()) != _content(self.state.brief):
            self.state.set_brief(brief.to_dict())

        if full:
            start = time.monotonic()
            try:
                map_data = await self.builder.map()
                ok = map_data is not None
            except LuaError as e:
                log.warning("Map query failed: %s", e)
                map_data, ok = None, False
            ms = int((time.monotonic() - start) * 1000)
            log.info("Map query: %d ms, ok=%s", ms, ok)
            if map_data is not None:
                self.state.set_map({**asdict(map_data), "turn": brief.turn})
            else:
                self._turn = None
                self._failed_at = time.monotonic()
                self.state.set_map(None)
            for t in brief.timings:
                log.info("Query %s: %d ms, ok=%s %s", t.query, t.ms, t.ok, t.error)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    host, port = settings.copilot_endpoint()
    parser = argparse.ArgumentParser(
        prog="civ-mcp-copilot",
        description="Co-pilot daemon: a side-monitor page for a human playing "
        "Civilization VI, driven by an agent through the copilot_* MCP tools. "
        "Reads the game only; never acts on it.",
    )
    parser.add_argument(
        "--host",
        default=host,
        help=f"address to listen on (default {host}; ${settings.COPILOT_HOST_ENV})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=port,
        help=f"port to listen on (default {port}; ${settings.COPILOT_PORT_ENV})",
    )
    parser.add_argument(
        "--direct",
        action="store_true",
        help="connect straight to the game if no broker is running. The game "
        "takes one tuner connection, so nothing else can connect meanwhile.",
    )
    parser.add_argument(
        "--settle",
        type=float,
        default=settings.copilot_settle(),
        help="seconds the game's tuner connection must have been up before "
        f"the daemon sends it anything (default 30; ${settings.COPILOT_SETTLE_ENV}). "
        "A game that is still starting can crash if it is spoken to.",
    )
    parser.add_argument(
        "--no-hooks",
        action="store_true",
        help="do not register event counters in the game; re-read on a timer",
    )
    return parser.parse_args(argv)


async def serve(args: argparse.Namespace) -> None:
    # Pinned to the broker's port, a connection never touches the game's own.
    if args.direct:
        conn = GameConnection()
        broker_status = None
        log.warning(
            "--direct: with no broker to ask, the daemon cannot tell a "
            "starting game from a running one. Start it only once the game "
            "is at the main menu or in a game."
        )
    else:
        port = settings.broker_port()
        conn = GameConnection(port=port)

        def broker_status() -> dict[str, Any] | None:
            return tuner_broker.query_status(conn.host, port, timeout=0.5)

    state = DisplayState()
    daemon = CopilotDaemon(
        state,
        GameState(conn),
        use_hooks=not args.no_hooks,
        broker_status=broker_status,
        settle=args.settle,
    )
    app = create_app(
        state, daemon, allow_remote=not settings.is_loopback_host(args.host)
    )
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=args.host,
            port=args.port,
            log_level="warning",
            timeout_graceful_shutdown=3,
        )
    )
    watcher = asyncio.create_task(daemon.run(), name="copilot-watcher")
    log.info("Co-pilot page: http://%s:%d/", args.host, args.port)

    async def stop_streams_on_exit() -> None:
        while not server.should_exit:
            await asyncio.sleep(0.25)
        close_streams(app)

    closer = asyncio.create_task(stop_streams_on_exit())
    try:
        await server.serve()
    finally:
        for task in (watcher, closer):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await conn.disconnect()


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if (
        not settings.is_loopback_host(args.host)
        and not settings.copilot_remote_allowed()
    ):
        raise SystemExit(
            f"Refusing to listen on {args.host}: the co-pilot API has no "
            f"authentication. Set {settings.COPILOT_ALLOW_REMOTE_ENV}=1 to "
            "expose it to other machines on purpose."
        )
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve(args))


if __name__ == "__main__":
    main()
