#!/usr/bin/env python
"""Audit the hotseat bridge against a live hotseat game.

Connects through the bridge mod (never FireTuner), honouring the seat pin,
and calls every read-only ``GameState`` query it can find (the ``get_*``,
``list_*`` and ``check_*`` methods, plus the end-turn snapshot), with
arguments taken from earlier answers: a unit, a city, the tiles around the
capital. One line per query:

    OK    get_units                     212ms  list[3]
    PART  check_game_over               410ms  NoneType  (1 Lua error swallowed)
            ERR:runtime: c6hb:55: function expected instead of nil
            lua:55  local v = Game.TestVictory(...)
    FAIL  get_tech_civics               230ms  LuaError
            ERR:runtime: c6hb:17: function expected instead of nil
            lua:17  civicTurns = cu:GetTurnsLeftOnCurrentCivic()
    SKIP  get_trade_destinations               no trader unit in this game

FAIL is a query that raised. PART is one that returned but hit a Lua error
on the way that the code swallowed (often a fallback that then worked, but
sometimes a silently shorter answer). The ``lua:N`` line is line N of the Lua
that was sent, which is what ``c6hb:N`` in the error refers to.

Read-only by default: it sends no command that changes the game, moves the
camera or closes a popup, and it does not press Start Turn.

    uv run python scripts/hotseat_bridge_audit.py              # read-only audit
    uv run python scripts/hotseat_bridge_audit.py --seat 0     # pin to seat 0
    uv run python scripts/hotseat_bridge_audit.py --actions    # THROWAWAY GAME ONLY

``--actions`` then also plays a few moves for the local seat: start the
turn, found a city with the starting settler, set research and production,
move and fortify a warrior, skip a unit, end the turn, and press Start Turn
for the next seat. Only use it on a game you are happy to throw away.

The seat pin comes from ``--seat`` or ``CIV_MCP_BRIDGE_SEAT``; the mod and log
locations from ``CIV_MCP_MODS_DIR`` and ``CIV_MCP_LUA_LOG``. Stop the MCP
server first: only one process may drive the bridge.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from civ_mcp import hotseat  # noqa: E402
from civ_mcp.connection import LuaError  # noqa: E402
from civ_mcp.game_state import GameState  # noqa: E402
from civ_mcp.mod_bridge import (  # noqa: E402
    ModBridgeConnection,
    SeatNotLocalError,
    create_connection,
)

READ_PREFIXES = ("get_", "list_", "check_")
# Reads that are not queries of the running game.
NOT_GAME_QUERIES = {"list_saves"}
EXTRA_READS = ("_take_snapshot",)
QUERY_TIMEOUT = 90.0

_LINE_RE = re.compile(r"c6hb:(\d+):")


class Recorder:
    """Wraps the connection's execute methods: remembers the Lua that was
    sent and every Lua error that came back, including ones the caller of
    the query swallows."""

    def __init__(self, conn: ModBridgeConnection):
        self.conn = conn
        self.errors: list[tuple[str, str]] = []  # (error text, Lua sent)
        self.sent = 0
        for name in ("execute_read", "execute_write"):
            setattr(conn, name, self._wrap(getattr(conn, name)))

    def _wrap(self, fn):
        async def run(lua_code: str, timeout: float = 5.0) -> list[str]:
            self.sent += 1
            try:
                return await fn(lua_code, timeout=timeout)
            except LuaError as e:
                self.errors.append((str(e), lua_code))
                raise

        return run

    def reset(self) -> None:
        self.errors = []


def lua_line(error: str, code: str) -> str | None:
    """The line of ``code`` that a ``c6hb:N:`` error points at."""
    m = _LINE_RE.search(error)
    if not m:
        return None
    n = int(m.group(1))
    lines = code.split("\n")
    if not 1 <= n <= len(lines):
        return f"lua:{n}  (the Lua sent has only {len(lines)} lines)"
    return f"lua:{n}  {lines[n - 1].strip()[:140]}"


def summarize(value: object) -> str:
    """A few words on what came back: its type and size."""
    if isinstance(value, str):
        first = value.strip().split("\n", 1)[0][:60]
        return f"str[{len(value)}] {first!r}"
    if isinstance(value, (list, dict, set)):
        return f"{type(value).__name__}[{len(value)}]"
    if isinstance(value, tuple):
        return "tuple(" + ", ".join(summarize(v) for v in value) + ")"
    return type(value).__name__


def short_error(error: BaseException | str) -> str:
    text = str(error).replace("\n", " / ")
    cut = text.find(" / stack traceback")
    if cut > 0:
        text = text[:cut]
    return text[:300]


class Audit:
    def __init__(self, gs: GameState, recorder: Recorder, out=print):
        self.gs = gs
        self.recorder = recorder
        self.out = out
        self.counts = {"OK": 0, "PART": 0, "FAIL": 0, "SKIP": 0}
        self.failed: list[str] = []
        self.units: list = []
        self.cities: list = []
        self.civs: list = []
        self.techs = None
        self.other_seat_local = False

    # -- one call ----------------------------------------------------------

    def _report_errors(self) -> None:
        for error, code in self.recorder.errors[:3]:
            self.out(f"        {short_error(error)}")
            where = lua_line(error, code)
            if where:
                self.out(f"        {where}")
        extra = len(self.recorder.errors) - 3
        if extra > 0:
            self.out(f"        (+{extra} more Lua errors)")

    async def call(self, label: str, fn, *args) -> object:
        """Run one query, print its line, return its value (None on failure)."""
        self.recorder.reset()
        started = time.monotonic()
        try:
            value = await asyncio.wait_for(fn(*args), QUERY_TIMEOUT)
        except SeatNotLocalError as e:
            self.other_seat_local = True
            self.out(f"WAIT  {label:<34}        {e}")
            return None
        except Exception as e:  # noqa: BLE001 - every failure is a result here
            ms = int((time.monotonic() - started) * 1000)
            self.counts["FAIL"] += 1
            self.failed.append(label)
            self.out(f"FAIL  {label:<34}{ms:>5}ms  {type(e).__name__}")
            if not self.recorder.errors:
                self.out(f"        {short_error(e) or repr(e)}")
            self._report_errors()
            return None
        ms = int((time.monotonic() - started) * 1000)
        swallowed = len(self.recorder.errors)
        if swallowed:
            self.counts["PART"] += 1
            self.failed.append(label)
            plural = "" if swallowed == 1 else "s"
            self.out(
                f"PART  {label:<34}{ms:>5}ms  {summarize(value)}  "
                f"({swallowed} Lua error{plural} swallowed)"
            )
            self._report_errors()
        else:
            self.counts["OK"] += 1
            self.out(f"OK    {label:<34}{ms:>5}ms  {summarize(value)}")
        return value

    def skip(self, label: str, why: str) -> None:
        self.counts["SKIP"] += 1
        self.out(f"SKIP  {label:<34}        {why}")

    # -- arguments ---------------------------------------------------------

    def _unit(self, *type_parts: str):
        for unit in self.units:
            if any(part in unit.unit_type for part in type_parts):
                return unit
        return None

    def _anchor(self) -> tuple[int, int] | None:
        """Somewhere this seat can see: its first city, else its first unit."""
        if self.cities:
            return self.cities[0].x, self.cities[0].y
        if self.units:
            return self.units[0].x, self.units[0].y
        return None

    def arguments(self, name: str, params: list[str]) -> tuple[list | None, str]:
        """Arguments for a read query, or (None, why not)."""
        args: list = []
        anchor = self._anchor()
        for param in params:
            if param in ("unit_index", "unit_id"):
                unit = self.units[0] if self.units else None
                if name == "get_settle_advisor":
                    unit = self._unit("SETTLER")
                elif name == "get_trade_destinations":
                    unit = self._unit("TRADER")
                elif name == "get_gp_advisor":
                    unit = self._unit("GREAT_")
                if unit is None:
                    kind = {
                        "get_settle_advisor": "settler",
                        "get_trade_destinations": "trader unit",
                        "get_gp_advisor": "great person",
                    }.get(name, "unit")
                    return None, f"no {kind} in this game"
                args.append(unit.unit_id if param == "unit_id" else unit.unit_index)
            elif param == "city_id":
                if not self.cities:
                    return None, "no city yet"
                args.append(self.cities[0].city_id)
            elif param in ("center_x", "target_x", "x"):
                if anchor is None:
                    return None, "no city or unit to take coordinates from"
                args.append(anchor[0] + (1 if param == "target_x" else 0))
            elif param in ("center_y", "target_y", "y"):
                if anchor is None:
                    return None, "no city or unit to take coordinates from"
                args.append(anchor[1])
            elif param == "radius":
                args.append(2)
            elif param == "other_player_id":
                met = [c for c in self.civs if getattr(c, "has_met", False)]
                if not met:
                    return None, "no other civilization met yet"
                args.append(met[0].player_id)
            elif param == "district_type":
                args.append("DISTRICT_CAMPUS")
            elif param == "wonder_name":
                args.append("BUILDING_PYRAMIDS")
            else:
                return None, f"no rule for argument '{param}'"
        return args, ""

    # -- the audit ---------------------------------------------------------

    async def reads(self) -> None:
        gs = self.gs
        # First the queries whose answers supply arguments for the rest.
        await self.call("get_game_overview", gs.get_game_overview)
        if self.other_seat_local:
            return
        self.units = await self.call("get_units", gs.get_units) or []
        cities = await self.call("get_cities", gs.get_cities)
        self.cities = cities[0] if cities else []
        self.civs = await self.call("get_diplomacy", gs.get_diplomacy) or []
        self.techs = await self.call("get_tech_civics", gs.get_tech_civics)
        done = {
            "get_game_overview",
            "get_units",
            "get_cities",
            "get_diplomacy",
            "get_tech_civics",
        }
        names = [
            name
            for name, fn in inspect.getmembers(GameState, inspect.iscoroutinefunction)
            if name.startswith(READ_PREFIXES) or name in EXTRA_READS
        ]
        for name in names:
            if name in done:
                continue
            if name in NOT_GAME_QUERIES:
                self.skip(name, "not a query of the running game")
                continue
            fn = getattr(gs, name)
            params = [
                p.name
                for p in inspect.signature(fn).parameters.values()
                if p.default is inspect.Parameter.empty
            ]
            args, why = self.arguments(name, params)
            if args is None:
                self.skip(name, why)
                continue
            shown = f"{name}({', '.join(map(str, args))})" if args else name
            await self.call(shown, fn, *args)
            if self.other_seat_local:
                return

    async def actions(self) -> None:
        """A few real moves for the local seat. Throwaway games only."""
        gs = self.gs
        self.out("--- actions (this changes the game) ---")
        await self.call("begin_turn", hotseat.begin_turn, gs)
        self.units = await self.call("get_units", gs.get_units) or []
        settler = self._unit("SETTLER")
        if settler is None:
            self.skip("found_city", "no settler")
        else:
            await self.call(
                f"found_city({settler.unit_index})", gs.found_city, settler.unit_index
            )
        cities = await self.call("get_cities", gs.get_cities)
        self.cities = cities[0] if cities else []
        techs = await self.call("get_tech_civics", gs.get_tech_civics)
        options = getattr(techs, "available_techs", None) or []
        if options:
            tech = options[0].tech_type
            await self.call(f"set_research({tech})", gs.set_research, tech)
        else:
            self.skip("set_research", "no available technology listed")
        if self.cities:
            city_id = self.cities[0].city_id
            choices = await self.call(
                f"list_city_production({city_id})", gs.list_city_production, city_id
            )
            unit_choice = next(
                (c for c in choices or [] if c.category == "UNIT" and not c.is_repair),
                None,
            )
            if unit_choice is None:
                self.skip("set_city_production", "no unit offered")
            else:
                await self.call(
                    f"set_city_production({city_id}, UNIT, {unit_choice.item_name})",
                    gs.set_city_production,
                    city_id,
                    "UNIT",
                    unit_choice.item_name,
                )
        else:
            self.skip("set_city_production", "no city")
        self.units = await self.call("get_units", gs.get_units) or []
        warrior = self._unit("WARRIOR")
        if warrior is None:
            self.skip("move_unit / fortify_unit", "no warrior")
        else:
            await self.call(
                f"move_unit({warrior.unit_index}, {warrior.x + 1}, {warrior.y})",
                gs.move_unit,
                warrior.unit_index,
                warrior.x + 1,
                warrior.y,
            )
            await self.call(
                f"fortify_unit({warrior.unit_index})",
                gs.fortify_unit,
                warrior.unit_index,
            )
        others = [u for u in self.units if u is not warrior and u.moves_remaining > 0]
        if others:
            await self.call(
                f"skip_unit({others[0].unit_index})", gs.skip_unit, others[0].unit_index
            )
        else:
            self.skip("skip_unit", "no other unit with moves left")
        await self.call("skip_remaining_units", gs.skip_remaining_units)
        result = await self.call("end_turn", gs.end_turn)
        if isinstance(result, str):
            self.out(f"        end_turn said: {result[:400]}")
        conn = self.gs.conn
        status = await self.call("status after end_turn", hotseat.get_status, conn)
        if status is not None:
            self.out(f"        {status}")
            if status.at_handoff and not status.has_password:
                # The next seat's Start Turn, pressed without the pin: this is
                # the one thing here an agent's server never does.
                started = await self.call(
                    "begin_turn for the next seat (unpinned)",
                    lambda: conn.call("begin_turn", pinned=False),
                )
                self.out(f"        {started}")
                status = await self.call(
                    "status after begin_turn", hotseat.get_status, conn
                )
                self.out(f"        {status}")


async def run(conn: ModBridgeConnection, actions: bool = False, out=print) -> Audit:
    recorder = Recorder(conn)
    audit = Audit(GameState(conn), recorder, out)
    await conn.connect()
    status = await hotseat.get_status(conn)
    mode = conn.status.mode if conn.status else "?"
    pin = (
        "not pinned"
        if conn.required_seat is None
        else f"pinned to seat {conn.required_seat}"
    )
    out(f"bridge: {conn.app_identity}; {pin}; mode {mode}")
    out(
        f"game:   seat {status.seat} ({status.leader or '?'}) local, turn {status.turn}, "
        f"turn active: {status.turn_active}, screen: {status.screen}, "
        f"password: {status.has_password}, paused: {status.paused}, "
        f"human seats: {list(status.human_seats)}"
    )
    if conn.required_seat is None:
        out("note:   no seat pin; this audit reads whatever the local seat can see.")
    if conn.required_seat is not None and status.seat != conn.required_seat:
        out(
            f"Seat {status.seat} is at the keyboard, not seat {conn.required_seat}: "
            "nothing to audit until that seat's turn. (This is the expected refusal.)"
        )
    if status.at_handoff and not actions:
        out("note:   the Start Turn screen is up and was left alone (read-only run).")
    await audit.reads()
    if actions and not audit.other_seat_local:
        await audit.actions()
    c = audit.counts
    out(
        f"--- {c['OK']} ok, {c['PART']} partial, {c['FAIL']} failed, {c['SKIP']} skipped; "
        f"{recorder.sent} Lua chunks sent ---"
    )
    if audit.failed:
        out("not clean: " + ", ".join(audit.failed))
    return audit


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--seat", type=int, help="pin to this player id (else CIV_MCP_BRIDGE_SEAT)"
    )
    parser.add_argument(
        "--actions",
        action="store_true",
        help="also issue a short list of game-changing commands (throwaway game only)",
    )
    args = parser.parse_args()
    env = dict(os.environ)
    env["CIV_MCP_TRANSPORT"] = "modbridge"
    if args.seat is not None:
        env["CIV_MCP_BRIDGE_SEAT"] = str(args.seat)
    conn = create_connection(env)
    try:
        audit = asyncio.run(run(conn, actions=args.actions))
    except ConnectionError as e:
        print(f"Cannot reach the hotseat bridge: {e}")
        return 2
    return 1 if audit.counts["FAIL"] or audit.counts["PART"] else 0


if __name__ == "__main__":
    sys.exit(main())
