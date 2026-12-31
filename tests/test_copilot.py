"""Co-pilot mode: display state, brief, daemon loop, HTTP API, tools, gating."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import socket
import subprocess
import zipfile
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp import Client
from mcp.server.mcpserver import MCPServer

from civ_mcp import lua as lq
from civ_mcp import server, settings, turn_checks
from civ_mcp.connection import LuaError
from civ_mcp.copilot import brief as brief_mod
from civ_mcp.copilot import orders as orders_mod
from civ_mcp.copilot import app as app_mod
from civ_mcp.copilot import queries, tools
from civ_mcp.copilot.app import STATIC_DIR, close_streams, create_app
from civ_mcp.copilot.brief import BriefBuilder
from civ_mcp.copilot.daemon import CopilotDaemon, game_id
from civ_mcp.copilot.state import CONNECTED, NO_GAME, WAITING, DisplayState
from civ_mcp.game_state import GameState
from civ_mcp.turn_checks import Finding

BASE = "http://127.0.0.1:43181"
BRIEF_SOURCE = Path(brief_mod.__file__).read_text(encoding="utf-8")


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# A fake game: canned replies picked by what the Lua asks for
# ---------------------------------------------------------------------------

EMPIRE = [
    "ME|0|Netherlands|Wilhelmina|CIVILIZATION_NETHERLANDS",
    "TURN|206|Atomic Era|1",
    "RES||-1|Cold War|4",
    "CITY|1|Amsterdam|61|34|26||-1|100.0|27.0",
    "CITY|2|Nijmegen|59|29|17|Industrial Zone|2|100.0|29.0",
    "CITY|3|Utrecht|56|32|12|Spaceport|8|100.0|27.0",
    "CITY|4|Ratumacos|66|15|9|Walls|1|24.0|-6.0",
    "WAR|3,63",
    "EMPIRE_END|1793322117|84",
]
OVERVIEW = [
    "206|0|Netherlands|Wilhelmina|50.0|-10.0|300.0|200.0|10.0|None|Cold War"
    "|4|30|900|100|5|64|80.0|90.0"
]
MAP = [
    "MAPP|0|0|Netherlands|me",
    "MAPDIM|4|2",
    "MAPT|0|AAb??aQq",
    "MAPO|0|00......",
    "MAPREV|6",
    "MAPC|1,0,0,26,Amsterdam",
    "MAP_END",
]
# Order matters: the first marker found in the Lua wins.
MARKERS = (
    ("tick", '"TICK|"'),
    ("hooks", "CivMcpCopilot = M"),
    ("empire", '"ME|"'),
    ("map", '"MAPDIM|"'),
    ("blockers", '"BLOCKING|"'),
    ("threats", '"THREAT|"'),
    ("overview", '"EXPLORE|"'),
    ("trade", '"TRCAP|"'),
    ("victory", '"DIPLO_THREAT|"'),
    ("rivals", '"RIVAL|"'),
    ("military", "GetMilitaryStrength"),
)


class FakeConn:
    host, port, via_broker = "127.0.0.1", 43180, True

    def __init__(self) -> None:
        self.turn, self.events, self.hooks, self.active = 206, 0, -1, True
        self.down: Exception | None = None
        self.has_game_states = True  # False: the game is at the main menu
        self.handshakes = 0
        self.calls: list[tuple[str, str]] = []  # (query name, context)
        self.sent: list[str] = []
        self.replies: dict[str, list[str] | Exception] = {
            "hooks": ["HOOKS|installed|8"],
            "empire": list(EMPIRE),
            "map": list(MAP),
            "blockers": [
                "BLOCKING|ENDTURN_BLOCKING_PRODUCTION|Choose Production",
                "BLOCKING|ENDTURN_BLOCKING_SOMETHING_NEW|Read the new thing",
            ],
            "threats": [
                # Barbarian two tiles from Amsterdam: hostile and close.
                "THREAT|63|Barbarian|UNIT_MAN_AT_ARMS|63,34|60/100|CS:45|RS:0|dist:2|cs:0|uid:7",
                # At war with player 3, but nowhere near a city.
                "THREAT|3|Persia|UNIT_TANK|10,5|100/100|CS:80|RS:0|dist:40|cs:0|uid:8",
                # Next to Amsterdam, but we are at peace with player 4.
                "THREAT|4|Egypt|UNIT_KNIGHT|61,35|100/100|CS:50|RS:0|dist:1|cs:0|uid:9",
                "THREATS_END",
            ],
            "overview": list(OVERVIEW),
            "trade": ["TRCAP|7|6"],
            "victory": ["DIPLO_THREAT|Egypt|18", "VICTORY_END"],
            "rivals": [],
            "military": ["100"],
        }

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    async def _reply(self, lua: str, context: str) -> list[str]:
        if self.down is not None:
            raise self.down
        name = next((n for n, marker in MARKERS if marker in lua), None)
        assert name is not None, f"unexpected Lua: {lua[:120]}"
        self.calls.append((name, context))
        self.sent.append(lua)
        if name == "tick" and "tick" not in self.replies:
            return [
                f"TICK|{self.turn}|0|1793322117|{int(self.active)}"
                f"|{self.hooks}|{self.events}"
            ]
        if name == "hooks":
            self.hooks = queries.HOOKS_VERSION
        reply = self.replies[name]
        if isinstance(reply, Exception):
            raise reply
        return list(reply)

    async def refresh_states(self) -> None:
        """One handshake: the only thing sent to a game with none loaded."""
        self.handshakes += 1
        if self.down is not None:
            raise self.down

    async def execute_read(self, lua: str, timeout: float = 5.0) -> list[str]:
        return await self._reply(lua, "gamecore")

    async def execute_write(self, lua: str, timeout: float = 5.0) -> list[str]:
        return await self._reply(lua, "ingame")


def make_daemon(tmp_path, **kw) -> tuple[CopilotDaemon, FakeConn, DisplayState]:
    conn = FakeConn()
    state = DisplayState()
    kw.setdefault("loaded_settle", 0.0)
    daemon = CopilotDaemon(state, GameState(conn), orders_dir=tmp_path, **kw)
    return daemon, conn, state


def again(daemon: CopilotDaemon) -> None:
    """Let the daemon contact the game on its next step, as if time passed."""
    daemon._next_contact = 0.0


def card(brief: dict, card_id: str) -> dict:
    return next(c for c in brief["cards"] if c["id"] == card_id)


# ---------------------------------------------------------------------------
# Display state
# ---------------------------------------------------------------------------


class TestDisplayState:
    def test_changes_bump_seq_and_notify_and_repeats_do_not(self):
        s = DisplayState()
        seen = []
        s.subscribe(lambda: seen.append(s.seq))
        s.show_panel("advice", "Build walls", "Barbarians are close.")
        s.show_panel("advice", "Build walls", "Barbarians are close.")
        assert s.set_connection(WAITING, "x") is True
        assert s.set_connection(WAITING, "x") is False
        assert seen == [1, 2]

    def test_panel_is_replaced_by_name(self):
        s = DisplayState()
        s.show_panel("advice", "One", "a")
        s.show_panel("advice", "Two", items=["x", "y"])
        assert [p["title"] for p in s.snapshot()["panels"]] == ["Two"]
        assert s.snapshot()["panels"][0]["items"] == ["x", "y"]

    @pytest.mark.parametrize(
        "args",
        [
            ("", "Title", "body"),
            ("name", "", "body"),
            ("name", "Title", ""),  # neither body nor items
            ("name", "T" * 81, "body"),
            ("name", "Title", "b" * 2001),
            ("name", "Title", 7),
        ],
    )
    def test_panel_validation(self, args):
        with pytest.raises(ValueError):
            DisplayState().show_panel(*args)

    def test_panel_limit(self):
        s = DisplayState()
        for i in range(6):
            s.show_panel(f"p{i}", "T", "b")
        with pytest.raises(ValueError, match="clear one first"):
            s.show_panel("p6", "T", "b")
        s.show_panel("p0", "Still fine", "replacing is not adding")

    def test_highlights_merge_by_tile_and_replace(self):
        s = DisplayState()
        s.highlight_tiles([{"x": 1, "y": 2, "label": "A", "kind": "suggest"}])
        s.highlight_tiles([{"x": 1, "y": 2, "label": "B"}, {"x": 3, "y": 4}])
        assert s.highlights == [
            {"x": 1, "y": 2, "label": "B", "kind": "info"},
            {"x": 3, "y": 4, "label": "", "kind": "info"},
        ]
        s.highlight_tiles([{"x": 9, "y": 9, "kind": "nonsense"}], replace=True)
        assert s.highlights == [{"x": 9, "y": 9, "label": "", "kind": "info"}]

    @pytest.mark.parametrize(
        "tiles",
        [
            "nope",
            [{"x": 1}],
            [{"x": "1", "y": 2}],
            [{"x": -1, "y": 2}],
            [{"x": True, "y": 2}],
            [{"x": 1, "y": 2, "label": "L" * 25}],
        ],
    )
    def test_tile_validation(self, tiles):
        with pytest.raises(ValueError):
            DisplayState().highlight_tiles(tiles)

    def test_recommendation_counts_down_and_expires(self):
        s = DisplayState()
        s.set_turn(10)
        rec = s.pin_recommendation("Settle the coast", ttl_turns=2)
        assert (rec["id"], rec["turns_left"]) == ("r1", 2)
        s.set_turn(11)
        assert s.snapshot()["recommendations"][0]["turns_left"] == 1
        s.set_turn(12)
        assert s.snapshot()["recommendations"] == []

    def test_recommendation_pinned_before_a_turn_is_known(self):
        s = DisplayState()
        s.pin_recommendation("Explore east", ttl_turns=3)
        assert s.snapshot()["recommendations"][0]["turns_left"] == 3
        s.set_turn(50)
        assert s.snapshot()["recommendations"][0]["turns_left"] == 3
        s.set_turn(52)
        assert s.snapshot()["recommendations"][0]["turns_left"] == 1

    def test_reloading_an_earlier_turn_restarts_the_count(self):
        s = DisplayState()
        s.set_turn(100)
        s.pin_recommendation("Hold the line", ttl_turns=3)
        s.set_turn(90)
        assert s.snapshot()["recommendations"][0]["turns_left"] == 3

    @pytest.mark.parametrize("ttl", [0, -1, 101, "3", True, 1.5])
    def test_ttl_validation(self, ttl):
        with pytest.raises(ValueError):
            DisplayState().pin_recommendation("T", ttl_turns=ttl)

    def test_clear_scopes(self):
        s = DisplayState()
        s.show_panel("a", "A", "x")
        s.show_panel("b", "B", "x")
        s.highlight_tiles([{"x": 1, "y": 1}])
        r1 = s.pin_recommendation("one")
        s.pin_recommendation("two")
        assert s.clear("panel:a") == {
            "panels": 1,
            "highlights": 0,
            "recommendations": 0,
        }
        assert s.clear(f"recommendation:{r1['id']}")["recommendations"] == 1
        assert s.clear("highlights")["highlights"] == 1
        before = s.seq
        assert s.clear("highlights")["highlights"] == 0
        assert s.seq == before  # nothing to clear, nothing pushed
        assert s.clear("all") == {"panels": 1, "highlights": 0, "recommendations": 1}
        with pytest.raises(ValueError, match="Unknown scope"):
            s.clear("brief")

    def test_clear_never_touches_what_the_daemon_wrote(self):
        s = DisplayState()
        s.set_brief({"turn": 1})
        s.set_map({"width": 1})
        s.set_orders({"autonomy": {}})
        s.clear("all")
        assert s.brief and s.map and s.orders

    def test_a_different_game_clears_agent_content(self):
        s = DisplayState()
        s.set_game({"game_id": "rome_1", "civ": "Rome"})
        s.show_panel("a", "A", "x")
        s.pin_recommendation("one")
        s.set_brief({"turn": 5})
        s.set_game({"game_id": "rome_1", "civ": "Rome"})  # same game: kept
        assert s.panels
        s.set_game({"game_id": "egypt_2", "civ": "Egypt"})
        snap = s.snapshot()
        assert snap["panels"] == [] and snap["recommendations"] == []
        assert snap["brief"] is None and snap["game"]["civ"] == "Egypt"

    def test_snapshot_says_fog_is_respected(self):
        assert DisplayState().snapshot()["fog"] == "player_view"


# ---------------------------------------------------------------------------
# Brief
# ---------------------------------------------------------------------------


class TestBrief:
    def gather(self, conn: FakeConn | None = None, **kw):
        conn = conn or FakeConn()
        return run(BriefBuilder(GameState(conn)).gather(**kw)), conn

    def test_cards_come_out_ranked_with_blockers_first(self):
        b, _ = self.gather()
        assert [c.id for c in b.cards] == list(brief_mod.CARD_ORDER)
        assert (b.turn, b.era, b.civ) == (206, "Atomic Era", "Netherlands")

    def test_blockers_in_plain_words(self):
        b, _ = self.gather()
        c = b.card("blockers")
        assert c.status == "attention"
        assert [i.text for i in c.items] == [
            "A city needs something to build",
            "Read the new thing",  # unknown type: the game's own wording
        ]
        assert [i.icon for i in c.items] == ["production", ""]

    def test_no_blockers_is_quiet(self):
        conn = FakeConn()
        conn.replies["blockers"] = ["NONE"]
        b, _ = self.gather(conn)
        assert b.card("blockers").status == "quiet"
        assert b.card("blockers").summary == "Nothing is blocking the turn."

    def test_cities_idle_and_finishing_soon(self):
        b, _ = self.gather()
        texts = [i.text for i in b.card("cities").items]
        assert texts == [
            "Amsterdam is building nothing",
            "Ratumacos finishes Walls this turn",
            "Nijmegen finishes Industrial Zone in 2 turns",
        ]  # Utrecht, 8 turns out, is not mentioned
        assert b.card("cities").summary == "1 city idle, 2 finishing soon"

    def test_many_idle_cities_fold_into_one_row(self):
        conn = FakeConn()
        conn.replies["empire"] = (
            EMPIRE[:3]
            + [f"CITY|{i}|City{i}|{i}|1|5||-1|100.0|1.0" for i in range(5)]
            + EMPIRE[-2:]
        )
        b, _ = self.gather(conn)
        (item,) = b.card("cities").items
        assert item.text == "5 cities are building nothing"
        assert item.detail.startswith("City0, City1")

    def test_research_unset_and_running(self):
        b, _ = self.gather()
        c = b.card("research")
        assert [i.text for i in c.items] == ["No technology chosen"]
        assert c.items[0].icon == "science"
        assert c.summary == "Cold War, 4 turns"

    def test_threats_are_hostile_units_near_a_city(self):
        b, _ = self.gather()
        (t,) = b.threats
        assert (t.unit, t.owner, t.city, t.distance) == (
            "Man At Arms",
            "Barbarian",
            "Amsterdam",
            2,
        )
        (item,) = b.card("threats").items
        assert item.text == "Barbarian Man At Arms 2 tiles from Amsterdam"
        assert (item.detail, item.x, item.y) == ("60/100 HP", 63, 34)
        assert item.icon == "military"

    def test_trade_and_empire_warnings_split(self):
        b, _ = self.gather()
        trade = b.card("trade")
        assert trade.summary == "6 of 7 routes running"
        (slot,) = trade.items
        assert (slot.text, slot.detail, slot.icon) == (
            "1 trade route slot unused",
            "Send an idle Trader, or build one.",
            "trade",
        )
        empire = {i.icon: i for i in b.card("empire").items}
        assert set(empire) == {"loyalty", "trade"}
        assert empire["loyalty"].text == (
            "Ratumacos is losing 6 loyalty a turn and is down to 24. "
            "It revolts in about 4 turns."
        )
        assert (
            empire["loyalty"].detail
            == "A governor or a garrison there would steady it."
        )
        assert empire["loyalty"].tone == "bad"
        assert empire["trade"].text == (
            "You are losing 10 gold a turn with 50 in the treasury. "
            "It runs out in about 5 turns."
        )

    def test_victory_watch(self):
        b, _ = self.gather()
        c = b.card("victory")
        assert c.status == "attention"
        (item,) = c.items
        assert item.text == (
            "Egypt has 18 of 20 diplomatic victory points and wins the moment "
            "it reaches 20."
        )
        assert item.detail == "Vote to take points off it at the next World Congress."
        assert item.icon == "victory"

    def test_glance_totals_come_from_the_warnings_read(self):
        b, conn = self.gather()
        assert b.glance == {
            "science": 300.0,
            "culture": 200.0,
            "gold": 50,
            "gold_per_turn": -10.0,
            "faith": 10,
            "favor": 100,
            "favor_per_turn": 5,
            "cities": 4,
            "population": 64,
            "score": 900,
        }
        assert conn.names().count("overview") == 1  # no extra call for it

    def test_glance_is_missing_not_wrong_when_the_overview_fails(self):
        conn = FakeConn()
        conn.replies["overview"] = ["garbage"]
        b, _ = self.gather(conn)
        assert b.glance is None
        assert b.card("trade").status == "attention"  # the rest still reads

    def test_cities_are_listed_capital_first_then_by_size(self):
        conn = FakeConn()
        conn.replies["empire"] = (
            EMPIRE[:3]
            + [
                "CITY|1|Small|1|1|3|Walls|9|100.0|1.0|0",
                "CITY|2|Big|2|1|20||-1|100.0|1.0|0",
                "CITY|3|Seat|3|1|11|Mint|4|100.0|1.0|1",
            ]
            + EMPIRE[-2:]
        )
        b, _ = self.gather(conn)
        assert [c["name"] for c in b.cities] == ["Seat", "Big", "Small"]
        assert b.cities[0] == {
            "name": "Seat",
            "x": 3,
            "y": 1,
            "population": 11,
            "capital": True,
            "producing": "Mint",
            "turns_left": 4,
        }
        assert (b.cities[1]["producing"], b.cities[1]["turns_left"]) == ("", -1)

    def test_a_failed_query_costs_one_card_not_the_brief(self):
        conn = FakeConn()
        conn.replies["threats"] = LuaError("ERR:Runtime Error: boom")
        b, _ = self.gather(conn)
        assert b.card("threats").status == "unavailable"
        assert b.card("blockers").status == "attention"
        bad = [t for t in b.timings if not t.ok]
        assert [t.query for t in bad] == ["threats"] and "boom" in bad[0].error

    def test_every_query_is_timed(self):
        b, _ = self.gather()
        assert [t.query for t in b.timings] == [
            "empire",
            "blockers",
            "threats",
            "empire_warnings",
            "victory_proximity",
        ]

    def test_live_refresh_reads_only_what_the_player_changes(self):
        first, conn = self.gather()
        conn.calls.clear()
        conn.replies["blockers"] = ["NONE"]
        b = run(BriefBuilder(GameState(conn)).gather(first, full=False))
        assert conn.names() == ["empire", "blockers"]
        assert b.card("blockers").status == "quiet"
        assert b.card("threats") == first.card("threats")  # carried over
        assert b.threats == first.threats
        assert [c.id for c in b.cards] == list(brief_mod.CARD_ORDER)

    def test_connection_loss_is_not_swallowed(self):
        conn = FakeConn()
        conn.down = ConnectionError("gone")
        with pytest.raises(ConnectionError):
            run(BriefBuilder(GameState(conn)).gather())

    def test_hex_distance(self):
        d = brief_mod.hex_distance
        assert d(5, 5, 5, 5) == 0
        # The six neighbours of an odd row and of an even row.
        for x, y in [(6, 5), (4, 5), (5, 4), (6, 4), (5, 6), (6, 6)]:
            assert d(5, 5, x, y) == 1
        for x, y in [(5, 4), (3, 4), (4, 3), (3, 3), (4, 5), (3, 5)]:
            assert d(4, 4, x, y) == 1
        assert d(0, 0, 0, 4) == 4
        assert d(0, 0, 83, 0) == 83
        assert d(0, 0, 83, 0, width=84) == 1  # the map wraps east-west


# Every kind of finding the turn checks can produce, with plausible facts.
FINDINGS = [
    Finding(
        "loyalty_crisis",
        1,
        "city",
        {"city": "Ratumacos", "loyalty": 24.0, "per_turn": -6.0, "turns_left": 4},
    ),
    Finding(
        "loyalty_crisis",
        1,
        "city",
        {"city": "Opango", "loyalty": 7.0, "per_turn": -6.5, "turns_left": 1},
    ),
    Finding(
        "loyalty_warning",
        2,
        "city",
        {"city": "Opango", "loyalty": 25.0, "per_turn": -2.0},
    ),
    Finding(
        "resource_cap",
        3,
        "economy",
        {"resource": "OIL", "amount": 50, "cap": 50, "net": 5},
    ),
    Finding(
        "deficit", 2, "economy", {"gold": 1250.0, "per_turn": -62.5, "turns_left": 20}
    ),
    Finding("idle_trade", 2, "economy", {"idle": 2, "active": 5, "capacity": 7}),
    Finding(
        "science_rank",
        2,
        "scoreboard",
        {
            "science": 300.0,
            "rank": 2,
            "of": 3,
            "leader": "Korea",
            "leader_science": 450.5,
        },
    ),
    Finding(
        "military_gap", 2, "military", {"civ": "Korea", "theirs": 1900, "ours": 400}
    ),
    Finding(
        "religious_imminent",
        1,
        "victory",
        {"civ": "Spain", "religion": "Catholicism", "total": 8},
    ),
    Finding(
        "religious_threat",
        1,
        "victory",
        {"civ": "Arabia", "religion": "Islam", "count": 7, "total": 8},
    ),
    Finding("diplomatic_imminent", 1, "victory", {"civ": "Canada", "points": 20}),
    Finding("diplomatic_close", 1, "victory", {"civ": "Sweden", "points": 18}),
    Finding("diplomatic_threat", 1, "victory", {"civ": "Egypt", "points": 15}),
    Finding("diplomatic_race", 2, "victory", {"civ": "Mali", "points": 12}),
    Finding("science_imminent", 1, "victory", {"civ": "Korea", "done": 3, "needed": 4}),
    Finding("science_race", 2, "victory", {"civ": "Japan", "done": 1, "needed": 4}),
]


class TestPlayerWording:
    def test_every_kind_the_checks_can_emit_is_covered(self):
        documented = set(
            re.findall(r"^ {8}(\w+) +\w", turn_checks.Finding.__doc__, re.M)
        )
        assert documented == {f.kind for f in FINDINGS}
        for f in FINDINGS:
            turn_checks.agent_message(f)  # the agent wording knows it too
            brief_mod.player_message(f)

    @pytest.mark.parametrize("finding", FINDINGS, ids=lambda f: f.kind)
    def test_calm_sentence_case_no_shouting(self, finding):
        text, advice = brief_mod.player_message(finding)
        for sentence in (text, advice):
            assert "!" not in sentence
            assert not re.search(r"\b[A-Z]{2,}\b", sentence), sentence
            assert "~" not in sentence and "/t" not in sentence
            assert not re.search(r"\b(DVP|WC|end_turn|get_\w+)\b", sentence)
        assert text[0].isupper() or text[0].isdigit()
        assert text.endswith((".", " unused"))  # the trade line is a label
        assert advice == "" or (advice[0].isupper() and advice.endswith("."))

    def test_the_rewritten_strings(self):
        say = {f.kind: brief_mod.player_message(f) for f in FINDINGS[2:]}
        assert brief_mod.player_message(FINDINGS[1])[0] == (
            "Opango is losing 6.5 loyalty a turn and is down to 7. "
            "It revolts in about 1 turn."
        )
        assert say["loyalty_warning"] == (
            "Opango is down to 25 loyalty and still falling, 2 a turn.",
            "",
        )
        assert say["resource_cap"] == (
            "Oil is full at 50, so the 5 a turn you gain is going to waste.",
            "Spend some or trade it away.",
        )
        assert say["deficit"][0] == (
            "You are losing 62.5 gold a turn with 1,250 in the treasury. "
            "It runs out in about 20 turns."
        )
        assert say["idle_trade"] == (
            "2 trade route slots unused",
            "Send an idle Trader, or build one.",
        )
        assert say["science_rank"][0] == (
            "Your science, 300 a turn, ranks 2 of 3. Korea leads with 450.5."
        )
        assert say["military_gap"][0] == (
            "Korea's army is 4.8 times the strength of yours (1,900 to 400)."
        )
        assert say["religious_imminent"][0] == (
            "Spain's Catholicism is now the majority religion in all 8 "
            "civilizations, which wins a religious victory."
        )
        assert say["religious_threat"][0] == (
            "Arabia's Islam is the majority religion in 7 of 8 civilizations, "
            "one short of a religious victory."
        )
        assert say["diplomatic_imminent"][0] == (
            "Canada has 20 of 20 diplomatic victory points, enough to win."
        )
        assert say["diplomatic_close"] == (
            "Sweden has 18 of 20 diplomatic victory points and wins the moment "
            "it reaches 20.",
            "Vote to take points off it at the next World Congress.",
        )
        assert say["diplomatic_threat"][0] == (
            "Egypt has 15 of 20 diplomatic victory points."
        )
        assert (
            say["diplomatic_race"][0] == "Mali has 12 of 20 diplomatic victory points."
        )
        assert say["science_imminent"][0] == (
            "Korea has finished 3 of 4 space race projects, one short of a "
            "science victory."
        )
        assert (
            say["science_race"][0] == "Japan has finished 1 of 4 space race projects."
        )

    def test_no_card_text_shouts_whatever_the_game_reports(self):
        conn = FakeConn()
        conn.turn = 210
        conn.replies["empire"] = [x.replace("TURN|206", "TURN|210") for x in EMPIRE]
        conn.replies["rivals"] = [
            "RIVAL|1|Korea|1200|9|80|450.5|200.0|60.0|900|60|40|10.0|1|3|IRON:5",
            "RIVAL|2|Egypt|800|6|50|120.0|150.0|30.0|150|40|30|5.0|0|0|",
        ]
        conn.replies["victory"] = [
            "REL_THREAT|Spain|Catholicism|8|8",
            "DIPLO_THREAT|Canada|20",
            "DIPLO_THREAT|Sweden|18",
            "SCI_THREAT|Korea|3|4",
            "VICTORY_END",
        ]
        b = run(BriefBuilder(GameState(conn)).gather())
        assert len(b.card("empire").items) == 4 and len(b.card("victory").items) == 4
        for name in ("trade", "empire", "victory"):
            c = b.card(name)
            for text in [
                c.summary,
                *(i.text for i in c.items),
                *(i.detail for i in c.items),
            ]:
                assert "!" not in text and not re.search(r"\b[A-Z]{2,}\b", text), text


# ---------------------------------------------------------------------------
# The daemon loop
# ---------------------------------------------------------------------------

# Words that would mean the daemon acted on the game rather than read it.
FORBIDDEN = (
    "RequestOperation",
    "RequestCommand",
    "RequestAction",
    "LookAtPlot",
    "SelectUnit",
    "Dismiss(",
    "RemoveAt",
    "SetHide",
    "UI.",
    "Network.",
    "ACTION_ENDTURN",
)


class TestDaemon:
    def test_first_step_fills_the_display(self, tmp_path):
        d, conn, state = make_daemon(tmp_path)
        run(d.step())
        snap = state.snapshot()
        assert snap["connection"]["state"] == CONNECTED
        assert snap["game"] == {
            "civ": "Netherlands",
            "leader": "Wilhelmina",
            "civ_type": "CIVILIZATION_NETHERLANDS",
            "seed": 1793322117,
            "game_id": "netherlands_1793322117",
        }
        assert snap["turn"] == 206 and snap["brief"]["turn"] == 206
        assert state.map["width"] == 4 and state.map["turn"] == 206
        assert snap["map_rev"] == 1
        assert snap["orders"]["autonomy"] == orders_mod.DEFAULT_AUTONOMY
        assert snap["orders"]["automation_active"] is False
        assert snap["brief"]["glance"]["population"] == 64
        assert snap["brief"]["cities"][0]["name"] == "Amsterdam"  # the largest
        assert conn.names()[:2] == ["tick", "hooks"] and conn.names()[-1] == "map"

    def test_an_unchanged_game_costs_one_tiny_read_per_tick(self, tmp_path):
        d, conn, state = make_daemon(tmp_path)
        run(d.step())
        conn.calls.clear()
        seq = state.seq
        run(d.step())
        run(d.step())
        assert conn.calls == [("tick", "gamecore"), ("tick", "gamecore")]
        assert state.seq == seq

    def test_a_game_event_triggers_a_light_reread(self, tmp_path, monkeypatch):
        monkeypatch.setattr("civ_mcp.copilot.daemon.LIVE_MIN_GAP", 0.0)
        d, conn, state = make_daemon(tmp_path)
        run(d.step())
        conn.calls.clear()
        conn.events += 3  # the player chose production
        conn.replies["blockers"] = ["NONE"]
        run(d.step())
        assert conn.names() == ["tick", "empire", "blockers"]
        assert card(state.brief, "blockers")["status"] == "quiet"
        assert state.map_rev == 1  # the map is per turn, not per event

    def test_a_new_turn_gathers_everything_once(self, tmp_path):
        d, conn, state = make_daemon(tmp_path)
        run(d.step())
        state.pin_recommendation("Short-lived", ttl_turns=1)
        conn.calls.clear()
        conn.turn = 207
        conn.replies["empire"] = [
            line.replace("TURN|206", "TURN|207") for line in EMPIRE
        ]
        run(d.step())
        assert conn.names() == [
            "tick",
            "empire",
            "blockers",
            "threats",
            "overview",
            "trade",
            "victory",
            "map",
        ]
        assert state.turn == 207 and state.map["turn"] == 207
        assert state.snapshot()["recommendations"] == []  # it expired

    def test_nothing_is_gathered_while_other_players_move(self, tmp_path):
        d, conn, state = make_daemon(tmp_path)
        run(d.step())
        conn.calls.clear()
        conn.turn, conn.active = 207, False
        conn.events += 50  # notifications pour in during the AI turns
        run(d.step())
        run(d.step())
        assert conn.names() == ["tick", "tick"]
        assert state.turn == 206

    def test_between_turns_the_page_says_so(self, tmp_path):
        d, conn, state = make_daemon(tmp_path)
        run(d.step())
        conn.active = False
        run(d.step())
        assert state.brief["turn_active"] is False

    def test_without_hooks_nothing_is_written_to_the_game(self, tmp_path):
        d, conn, _ = make_daemon(tmp_path, use_hooks=False)
        run(d.step())
        assert "hooks" not in conn.names()

    def test_only_reads_and_only_the_expected_contexts(self, tmp_path, monkeypatch):
        monkeypatch.setattr("civ_mcp.copilot.daemon.LIVE_MIN_GAP", 0.0)
        d, conn, _ = make_daemon(tmp_path)
        run(d.step())
        conn.events += 1
        run(d.step())
        conn.turn = 210  # a multiple of five: the rival snapshot runs too
        conn.replies["empire"] = [
            line.replace("TURN|206", "TURN|210") for line in EMPIRE
        ]
        run(d.step())
        assert {"rivals", "tick", "map", "empire"} <= set(conn.names())
        for lua in conn.sent:
            assert not [word for word in FORBIDDEN if word in lua], lua[:200]
        gamecore = {name for name, ctx in conn.calls if ctx == "gamecore"}
        assert gamecore == {"tick", "map", "threats"}

    def test_game_going_away_and_coming_back(self, tmp_path):
        d, conn, state = make_daemon(tmp_path)
        run(d.step())
        state.show_panel("advice", "Keep this", "through the outage")

        conn.down = ConnectionError("Cannot connect to Civ 6 at 127.0.0.1:43180.")
        assert run(d.step()) > 2  # backs off
        snap = state.snapshot()
        assert snap["connection"]["state"] == WAITING
        assert "civ-mcp-broker" in snap["connection"]["detail"]
        assert snap["brief"]["turn"] == 206 and snap["panels"]  # last view stays

        conn.down = ConnectionError(
            "Connection to the tuner broker at 127.0.0.1:43180 closed during "
            "the handshake. Is the game running with EnableTuner=1?"
        )
        again(d)
        run(d.step())
        assert "not answering" in state.connection["detail"]

        conn.down = None
        conn.has_game_states = False  # back, at the main menu
        again(d)
        run(d.step())
        assert state.connection["state"] == NO_GAME

        conn.has_game_states = True
        conn.hooks = -1  # the restarted game lost them
        conn.calls.clear()
        again(d)
        run(d.step())
        assert state.connection["state"] == CONNECTED
        assert "empire" in conn.names() and "map" in conn.names()
        assert state.panels  # same game: the agent's panel is still there

    def test_one_handshake_then_commands_and_no_reconnecting(self, tmp_path):
        """FakeConn has no connect/reconnect/disconnect: the daemon keeps the
        one connection and only ever refreshes the state list on it."""
        d, conn, _ = make_daemon(tmp_path)
        for _ in range(5):
            run(d.step())
        assert conn.handshakes == 1 and d.game_contacts == 1

    def test_a_lua_error_on_the_tick_means_no_game_yet(self, tmp_path):
        d, conn, state = make_daemon(tmp_path)
        conn.replies["tick"] = LuaError("ERR:Runtime Error: Game is nil")
        run(d.step())
        assert state.connection["state"] == NO_GAME

    def test_a_failed_empire_read_is_retried_without_hammering(self, tmp_path):
        d, conn, state = make_daemon(tmp_path)
        conn.replies["empire"] = LuaError("ERR: not ready")
        run(d.step())
        assert state.game is None
        assert card(state.brief, "cities")["status"] == "unavailable"
        n = len(conn.calls)
        run(d.step())
        assert len(conn.calls) == n + 1  # just the tick

    def test_refresh_request_forces_a_full_gather(self, tmp_path):
        d, conn, _ = make_daemon(tmp_path)
        run(d.step())
        conn.calls.clear()
        d.request_refresh()
        run(d.step())
        assert "threats" in conn.names() and "map" in conn.names()

    def test_set_autonomy_writes_the_game_file(self, tmp_path):
        d, _, state = make_daemon(tmp_path)
        run(d.step())
        d.set_autonomy("end_turn", "ask")
        path = tmp_path / "copilot_netherlands_1793322117.json"
        assert json.loads(path.read_text())["autonomy"]["end_turn"] == "ask"
        assert state.orders["autonomy"]["end_turn"] == "ask"
        assert state.orders["saved"] is True

    def test_game_id_matches_the_telemetry_scheme(self):
        assert game_id("CIVILIZATION_NETHERLANDS", "17") == ("netherlands", 17)
        assert game_id("CIVILIZATION_../X", "nil") == ("..-x".lstrip("."), 0)


class TestLeavingAStartingGameAlone:
    """The daemon crashed Civ VI at start-up by handshaking with it every few
    seconds from the moment the tuner port opened. These hold it back."""

    def daemon(self, tmp_path, status, **kw):
        self.status = status
        return make_daemon(tmp_path, broker_status=lambda: self.status, **kw)

    def steps(self, d, n=6):
        return [run(d.step()) for _ in range(n)]

    def test_no_broker_nothing_is_sent(self, tmp_path):
        d, conn, state = self.daemon(tmp_path, None)
        waits = self.steps(d)
        assert conn.handshakes == 0 and conn.calls == []
        assert state.connection["state"] == WAITING
        assert "civ-mcp-broker" in state.connection["detail"]
        assert set(waits) == {3.0}

    def test_broker_without_a_game_nothing_is_sent(self, tmp_path):
        d, conn, state = self.daemon(tmp_path, {"game": False, "game_for": None})
        self.steps(d)
        assert conn.handshakes == 0 and conn.calls == []
        assert "Waiting for Civilization VI to start" in state.connection["detail"]
        assert state.connection["via_broker"] is True

    @pytest.mark.parametrize("held", [0.0, 2.0, 14.9, 29.0])
    def test_nothing_is_sent_while_the_game_is_starting(self, tmp_path, held):
        d, conn, state = self.daemon(
            tmp_path, {"game": True, "game_for": held, "settle": 30.0}
        )
        waits = self.steps(d, 10)
        assert conn.handshakes == 0 and conn.calls == []
        assert state.connection["state"] == WAITING
        assert "is starting" in state.connection["detail"]
        assert all(0 < w <= 3.0 for w in waits)

    def test_the_longer_settle_wins(self, tmp_path):
        # The daemon's own settle is longer than the broker's ...
        d, conn, _ = self.daemon(
            tmp_path, {"game": True, "game_for": 20.0, "settle": 5.0}, settle=45.0
        )
        self.steps(d)
        assert conn.handshakes == 0
        # ... and the broker's longer than the daemon's.
        d, conn, _ = self.daemon(
            tmp_path, {"game": True, "game_for": 20.0, "settle": 30.0}, settle=0.0
        )
        self.steps(d)
        assert conn.handshakes == 0
        # A broker too old to say how long it has held the game: wait.
        d, conn, _ = self.daemon(tmp_path, {"game": True})
        self.steps(d)
        assert conn.handshakes == 0

    def test_at_the_menu_one_handshake_per_interval_and_no_commands(self, tmp_path):
        d, conn, state = self.daemon(
            tmp_path, {"game": True, "game_for": 31.0, "settle": 30.0}
        )
        conn.has_game_states = False
        self.steps(d, 12)  # about half a minute of polling at this cadence
        assert conn.handshakes == 1 and conn.calls == []
        assert state.connection["state"] == NO_GAME
        again(d)  # fifteen seconds on
        self.steps(d, 12)
        assert conn.handshakes == 2 and conn.calls == []
        assert "hooks" not in conn.names()  # the hook install cannot fire here

    def test_the_handshake_interval_is_fifteen_seconds(self, tmp_path, monkeypatch):
        from civ_mcp.copilot import daemon as daemon_mod

        assert daemon_mod.MENU_HANDSHAKE_SECONDS == 15.0
        clock = [1000.0]
        monkeypatch.setattr(daemon_mod.time, "monotonic", lambda: clock[0])
        d, conn, _ = self.daemon(
            tmp_path, {"game": True, "game_for": 31.0, "settle": 30.0}
        )
        conn.has_game_states = False
        for _ in range(60):  # two minutes, a step every two seconds
            run(d.step())
            clock[0] += 2.0
        assert conn.handshakes == 8  # at 0, 16, 32, ... seconds

    def test_a_loaded_game_is_read_after_one_handshake(self, tmp_path):
        d, conn, state = self.daemon(
            tmp_path, {"game": True, "game_for": 300.0, "settle": 30.0}
        )
        run(d.step())
        assert conn.handshakes == 1
        assert conn.names()[:2] == ["tick", "hooks"]
        assert state.connection["state"] == CONNECTED and state.brief["turn"] == 206
        # Once reading, the broker is not asked again and no more handshakes.
        self.status = None
        self.steps(d)
        assert conn.handshakes == 1 and state.connection["state"] == CONNECTED

    def test_a_game_that_has_just_loaded_gets_a_moment(self, tmp_path, monkeypatch):
        from civ_mcp.copilot import daemon as daemon_mod

        slept = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        monkeypatch.setattr(daemon_mod.asyncio, "sleep", fake_sleep)
        d, conn, _ = self.daemon(
            tmp_path,
            {"game": True, "game_for": 300.0, "settle": 30.0},
            loaded_settle=5.0,
        )
        run(d.step())
        assert slept == [5.0] and conn.names()[0] == "tick"

    def test_failures_back_off_exponentially(self, tmp_path, monkeypatch):
        from civ_mcp.copilot import daemon as daemon_mod

        clock = [1000.0]
        monkeypatch.setattr(daemon_mod.time, "monotonic", lambda: clock[0])
        d, conn, _ = make_daemon(tmp_path)  # talking to the game directly
        conn.down = ConnectionError("gone")
        waits = []
        for _ in range(7):
            waits.append(run(d.step()))
            clock[0] += waits[-1]
        assert waits == [5.0, 10.0, 20.0, 40.0, 60.0, 60.0, 60.0]
        assert conn.handshakes == 7  # one attempt per wait, never more
        conn.down = None
        clock[0] += 60
        run(d.step())
        conn.down = ConnectionError("gone again")
        assert run(d.step()) == 5.0  # success reset the backoff

    def test_backoff_holds_the_handshake_but_not_the_status_poll(
        self, tmp_path, monkeypatch
    ):
        from civ_mcp.copilot import daemon as daemon_mod

        clock = [1000.0]
        monkeypatch.setattr(daemon_mod.time, "monotonic", lambda: clock[0])
        d, conn, _ = self.daemon(
            tmp_path, {"game": True, "game_for": 300.0, "settle": 30.0}
        )
        conn.down = ConnectionError("handshake closed")
        for _ in range(40):  # two minutes
            clock[0] += run(d.step())
        # Attempts at 0 s, then after 5, 10, 20, 40 and 60 s waits.
        assert conn.handshakes == 5
        assert conn.calls == []

    def test_when_the_game_dies_the_daemon_goes_back_to_asking_the_broker(
        self, tmp_path
    ):
        d, conn, state = self.daemon(
            tmp_path, {"game": True, "game_for": 300.0, "settle": 30.0}
        )
        run(d.step())
        conn.down = ConnectionError("Connection lost")
        self.status = {"game": False, "game_for": None}
        run(d.step())  # the failing tick
        before = conn.handshakes
        conn.calls.clear()
        self.steps(d, 8)
        assert conn.handshakes == before and conn.calls == []
        assert state.connection["state"] == WAITING
        # The game is relaunched: left alone, then approached once.
        conn.down = None
        self.status = {"game": True, "game_for": 4.0, "settle": 30.0}
        self.steps(d, 8)
        assert conn.handshakes == before and conn.calls == []
        self.status = {"game": True, "game_for": 31.0, "settle": 30.0}
        again(d)
        run(d.step())
        assert conn.handshakes == before + 1
        assert state.connection["state"] == CONNECTED


# ---------------------------------------------------------------------------
# Standing orders
# ---------------------------------------------------------------------------


class TestStandingOrders:
    def test_defaults_match_the_owners_decisions(self, tmp_path):
        o = orders_mod.load_orders("rome", 5, tmp_path)
        assert o.autonomy == {
            "scouts": "do_and_report",
            "builders": "do_and_report",
            "trade_routes": "do_and_report",
            "production_queues": "ask",
            "popups": "off",
            "end_turn": "off",
        }
        assert o.never_touch == {"units": [], "cities": []} and o.plans == []
        assert o.saved is False
        assert not list(tmp_path.iterdir())  # loading writes nothing
        assert o.to_dict()["automation_active"] is False

    def test_round_trip(self, tmp_path):
        o = orders_mod.load_orders("rome", 5, tmp_path)
        orders_mod.set_autonomy(o, "popups", "do_and_report", tmp_path)
        again = orders_mod.load_orders("rome", 5, tmp_path)
        assert again.autonomy["popups"] == "do_and_report" and again.saved
        assert orders_mod.load_orders("rome", 6, tmp_path).autonomy["popups"] == "off"

    def test_bad_names_are_refused(self, tmp_path):
        o = orders_mod.load_orders("rome", 5, tmp_path)
        with pytest.raises(ValueError, match="Unknown task"):
            orders_mod.set_autonomy(o, "nukes", "ask", tmp_path)
        with pytest.raises(ValueError, match="Unknown level"):
            orders_mod.set_autonomy(o, "scouts", "always", tmp_path)
        assert not list(tmp_path.iterdir())

    def test_a_hand_edited_file_cannot_grant_unknown_things(self, tmp_path):
        orders_mod.orders_path("rome", 5, tmp_path).write_text(
            json.dumps(
                {
                    "autonomy": {"end_turn": "always", "nukes": "do_and_report"},
                    "never_touch": {"units": [65536], "cities": "all"},
                    "plans": [{"title": "Go wide"}, "junk"],
                }
            )
        )
        o = orders_mod.load_orders("rome", 5, tmp_path)
        assert o.autonomy == orders_mod.DEFAULT_AUTONOMY
        assert o.never_touch == {"units": [65536], "cities": []}
        assert o.plans == [{"title": "Go wide"}]

    def test_an_unreadable_file_is_kept_aside_not_overwritten(self, tmp_path):
        path = orders_mod.orders_path("rome", 5, tmp_path)
        path.write_text("{not json")
        o = orders_mod.load_orders("rome", 5, tmp_path)
        assert o.problem and o.autonomy == orders_mod.DEFAULT_AUTONOMY
        orders_mod.set_autonomy(o, "scouts", "off", tmp_path)
        assert path.with_suffix(".json.unreadable").read_text() == "{not json"
        assert json.loads(path.read_text())["autonomy"]["scouts"] == "off"

    def test_file_name_cannot_leave_the_directory(self, tmp_path):
        path = orders_mod.orders_path("../../etc", 5, tmp_path)
        assert path.parent == tmp_path


# ---------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------


@pytest.fixture
def api(tmp_path):
    daemon, conn, state = make_daemon(tmp_path)
    client = TestClient(create_app(state, daemon), base_url=BASE)
    client.daemon, client.conn, client.display = daemon, conn, state
    return client


class TestHttpApi:
    def test_page_needs_no_network_and_builds_no_html(self, api):
        page = api.get("/")
        assert page.status_code == 200 and "Co-pilot" in page.text
        shipped = page.text
        for name in ("copilot.css", "copilot.js", "icons.js"):
            shipped += api.get(f"/static/{name}").text
        # The only absolute URLs are the SVG namespace and the icon credit.
        for allowed in ("http://www.w3.org/2000/svg", "https://lucide.dev"):
            shipped = shipped.replace(allowed, "")
        assert "http://" not in shipped and "https://" not in shipped
        assert "innerHTML" not in shipped

    def test_every_referenced_asset_exists_and_is_served(self, api):
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        css = (STATIC_DIR / "copilot.css").read_text(encoding="utf-8")
        js = (STATIC_DIR / "copilot.js").read_text(encoding="utf-8")
        refs = set(re.findall(r'(?:href|src)="(/static/[^"]+)"', html))
        refs |= {
            f"/static/{u}"
            for u in re.findall(r'url\("([^")]+)"\)', css)
            if not u.startswith("data:")
        }
        refs |= set(re.findall(r'"(/static/[\w./-]+\.\w+)"', js))
        assert len(refs) >= 10 and "/static/fonts/lora-500-latin.woff2" in refs
        for ref in sorted(refs):
            assert (STATIC_DIR / ref.removeprefix("/static/")).is_file(), ref
            assert api.get(ref).status_code == 200, ref
        # Nothing is shipped that the page does not use (notices aside).
        on_disk = {
            "/static/" + f.relative_to(STATIC_DIR).as_posix()
            for f in STATIC_DIR.rglob("*")
            if f.is_file()
        }
        extra = on_disk - refs - {"/static/index.html", "/static/NOTICE.md"}
        assert all(e.startswith("/static/fonts/OFL-") for e in extra), extra
        assert len(extra) == 4  # one licence text per typeface

    def test_no_artwork_is_in_the_package(self):
        packaged = [f.name for f in STATIC_DIR.rglob("*") if f.is_file()]
        assert not [n for n in packaged if n.endswith((".webp", ".png", ".jpg"))]
        assert not (STATIC_DIR / "images").exists()

    def test_every_icon_the_page_draws_is_in_the_sprite(self, api):
        js = (STATIC_DIR / "copilot.js").read_text(encoding="utf-8")
        sprite = (STATIC_DIR / "icons.js").read_text(encoding="utf-8")
        icons = json.loads(sprite[sprite.index("const ICONS = ") + 14 :].rstrip(";\n"))
        called = set(re.findall(r'icon\(\s*"([a-z0-9-]+)"', js))
        assert len(called) >= 10 and called <= set(icons), called - set(icons)
        unused = {name for name in icons if f'"{name}"' not in js}
        assert not unused  # no icon is shipped that the page never names
        assert "ISC License" in sprite
        # Every domain the brief can name has a glyph on the page.
        named = set(re.findall(r'icon="(\w+)"', BRIEF_SOURCE))
        named |= {v for _, v in brief_mod._BLOCKER_ICONS}
        named |= set(brief_mod._FINDING_ICONS.values()) | {"victory"}
        row_glyphs = js[js.index("const ROW_GLYPH") : js.index("const TASK_GLYPH")]
        assert named and all(f"{name}:" in row_glyphs for name in named), named
        # Every total in the glance block is a key the brief provides.
        glance = js[js.index("const GLANCE") : js.index("function icon(")]
        keys = set(re.findall(r'\["(\w+)", "', glance))
        provided = brief_mod.glance_from_overview(lq.parse_overview_response(OVERVIEW))
        assert keys and keys <= set(provided)

    def test_leader_and_civ_lookup_matches_the_site(self):
        registry = json.loads((STATIC_DIR / "civs.json").read_text(encoding="utf-8"))
        assert registry["civs"]["netherlands"]["symbol"] == "netherlands.webp"
        assert registry["civs"]["netherlands"]["colors"] == ["#FF8112", "#004FCE"]
        assert registry["civs"]["maori"]["name"] == "Maori"  # the game says Māori
        assert registry["leaders"]["wilhelmina"]["portrait"] == "wilhelmina.webp"
        # A leader of two civilizations is found under either.
        assert "eleanor of aquitaine|france" in registry["leaders"]
        assert "eleanor of aquitaine|england" in registry["leaders"]

    def test_the_wheel_ships_the_page_and_no_artwork(self, tmp_path):
        uv = shutil.which("uv")
        if uv is None:
            pytest.skip("uv is not on PATH")
        repo = STATIC_DIR.parents[3]
        built = subprocess.run(
            [uv, "build", "--wheel", "--out-dir", str(tmp_path), str(repo)],
            capture_output=True,
            text=True,
        )
        assert built.returncode == 0, built.stderr
        (wheel,) = tmp_path.glob("*.whl")
        with zipfile.ZipFile(wheel) as z:
            packed = set(z.namelist())
        for f in STATIC_DIR.rglob("*"):
            if f.is_file():
                name = "civ_mcp/copilot/static/" + f.relative_to(STATIC_DIR).as_posix()
                assert name in packed, name
        assert not [n for n in packed if n.endswith((".webp", ".png", ".jpg"))]
        assert not [n for n in packed if "/static/images/" in n]
        assert wheel.stat().st_size < 800_000  # fonts and icons add about 0.2 MB

    def test_health(self, api):
        assert api.get("/api/health").json()["service"] == "civ-mcp-copilot"


def artwork(tmp_path) -> Path:
    """A folder laid out like web/public/images, with two real names."""
    for kind, name in (("leaders", "wilhelmina.webp"), ("civs", "netherlands.webp")):
        (tmp_path / kind).mkdir(exist_ok=True)
        (tmp_path / kind / name).write_bytes(b"RIFF" + kind.encode())
    (tmp_path / "secret.txt").write_text("not for serving")
    (tmp_path / "leaders" / "notes.txt").write_text("nor this")
    return tmp_path


class TestArtwork:
    def client(self) -> TestClient:
        return TestClient(create_app(DisplayState()), base_url=BASE)

    def test_served_from_the_override_folder(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CIV_MCP_COPILOT_IMAGES", str(artwork(tmp_path)))
        c = self.client()
        assert c.get("/api/health").json()["artwork"] is True
        r = c.get("/static/images/leaders/wilhelmina.webp")
        assert r.status_code == 200 and r.content == b"RIFFleaders"
        assert c.get("/static/images/civs/netherlands.webp").content == b"RIFFcivs"
        # A name the registry knows, but the folder does not hold.
        assert c.get("/static/images/civs/egypt.webp").status_code == 404

    def test_served_from_a_source_checkout_by_default(self, monkeypatch):
        monkeypatch.delenv("CIV_MCP_COPILOT_IMAGES", raising=False)
        checkout = STATIC_DIR.parents[3] / "web" / "public" / "images"
        if not (checkout / "leaders").is_dir():
            pytest.skip("not running from a checkout with web/public/images")
        assert app_mod.images_dir() == checkout
        c = self.client()
        r = c.get("/static/images/leaders/wilhelmina.webp")
        assert r.status_code == 200 and r.content[:4] == b"RIFF"
        assert r.content == (checkout / "leaders" / "wilhelmina.webp").read_bytes()

    def test_missing_folder_is_a_clean_404(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CIV_MCP_COPILOT_IMAGES", str(tmp_path / "nowhere"))
        assert app_mod.images_dir() is None
        c = self.client()
        assert c.get("/api/health").json()["artwork"] is False
        r = c.get("/static/images/leaders/wilhelmina.webp")
        assert r.status_code == 404 and r.json() == {"error": "No such image."}
        # A folder without both subfolders does not count either.
        (tmp_path / "half" / "civs").mkdir(parents=True)
        monkeypatch.setenv("CIV_MCP_COPILOT_IMAGES", str(tmp_path / "half"))
        assert app_mod.images_dir() is None

    @pytest.mark.parametrize(
        "path",
        [
            "/static/images/leaders/notes.txt",  # in the folder, not in the registry
            "/static/images/leaders/..%2Fsecret.txt",
            "/static/images/leaders/%2e%2e%2fsecret.txt",
            "/static/images/leaders/..%5Csecret.txt",
            "/static/images/../secret.txt",
            "/static/images/%2e%2e/secret.txt",
            "/static/images/secret.txt",
            "/static/images/other/wilhelmina.webp",  # not a kind we serve
            "/static/images/civs/wilhelmina.webp",  # right name, wrong kind
            "/static/images/leaders/wilhelmina.webp%00.txt",
            "/static/images/leaders/C:%5CWindows%5Cwin.ini",
        ],
    )
    def test_only_registered_names_are_served(self, tmp_path, monkeypatch, path):
        monkeypatch.setenv("CIV_MCP_COPILOT_IMAGES", str(artwork(tmp_path)))
        r = self.client().get(path)
        assert r.status_code == 404, path
        assert b"not for serving" not in r.content and b"nor this" not in r.content

    def test_every_served_name_comes_from_the_lookup(self):
        names = app_mod.known_images()
        assert "wilhelmina.webp" in names["leaders"]
        assert "netherlands.webp" in names["civs"]
        for kind in names.values():
            assert all(re.fullmatch(r"[a-z0-9-]+\.webp", n) for n in kind)

    def test_state_before_any_game(self, api):
        s = api.get("/api/state").json()
        assert s["connection"]["state"] == "waiting"
        assert s["brief"] is None and s["game"] is None
        assert api.get("/api/map").json() == {"map_rev": 0, "map": None}

    def test_agent_posts_show_up_in_state(self, api):
        assert (
            api.post(
                "/api/panel", json={"name": "advice", "title": "T", "body": "b"}
            ).json()["panel"]["name"]
            == "advice"
        )
        api.post("/api/highlights", json={"tiles": [{"x": 1, "y": 2}]})
        rec = api.post(
            "/api/recommendations", json={"title": "Do it", "ttl_turns": 2}
        ).json()["recommendation"]
        assert rec["turns_left"] == 2
        s = api.get("/api/state").json()
        assert len(s["panels"]) == len(s["highlights"]) == 1
        assert s["recommendations"][0]["id"] == rec["id"]
        assert api.post("/api/clear", json={"scope": "all"}).json()["removed"] == {
            "panels": 1,
            "highlights": 1,
            "recommendations": 1,
        }

    def test_bad_input_is_a_400_with_a_reason(self, api):
        r = api.post("/api/panel", json={"name": "a", "title": ""})
        assert r.status_code == 400 and "title is required" in r.json()["error"]
        r = api.post("/api/clear", json={"scope": "everything"})
        assert r.status_code == 400
        r = api.post(
            "/api/panel",
            content="{nope",
            headers={"Content-Type": "application/json"},
        )
        assert r.status_code == 400
        r = api.post("/api/panel", json=["a list"])
        assert r.status_code == 400

    def test_autonomy_needs_a_game_then_saves(self, api, tmp_path):
        body = {"task": "builders", "level": "ask"}
        assert api.post("/api/orders/autonomy", json=body).status_code == 409
        run(api.daemon.step())
        r = api.post("/api/orders/autonomy", json=body)
        assert r.json()["orders"]["autonomy"]["builders"] == "ask"
        assert (tmp_path / "copilot_netherlands_1793322117.json").exists()
        bad = api.post("/api/orders/autonomy", json={"task": "x", "level": "ask"})
        assert bad.status_code == 400

    def test_refresh_marks_the_daemon(self, api):
        assert api.post("/api/refresh", json={}).json() == {"ok": True}
        assert api.daemon._force is True

    def test_only_loopback_hosts_are_answered(self, api):
        r = api.get("/api/state", headers={"Host": "evil.example:43181"})
        assert r.status_code == 403
        assert api.get("/api/state", headers={"Host": "localhost:43181"}).is_success
        assert api.get("/api/state", headers={"Host": "[::1]:43181"}).is_success

    def test_a_web_page_cannot_post_blind(self, api):
        form = api.post(
            "/api/clear",
            content='{"scope":"all"}',
            headers={"Content-Type": "text/plain"},
        )
        assert form.status_code == 415
        cross = api.post(
            "/api/clear",
            json={"scope": "all"},
            headers={"Origin": "https://evil.example"},
        )
        assert cross.status_code == 403
        same = api.post("/api/clear", json={"scope": "all"}, headers={"Origin": BASE})
        assert same.status_code == 200

    def test_remote_mode_drops_the_host_check(self):
        client = TestClient(
            create_app(DisplayState(), allow_remote=True),
            base_url="http://192.168.1.20:43181",
        )
        assert client.get("/api/state").status_code == 200


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LiveServer:
    """The app on a real socket, for the event stream and the tools."""

    def __init__(self, tmp_path) -> None:
        self.daemon, self.conn, self.state = make_daemon(tmp_path)
        self.app = create_app(self.state, self.daemon)
        self.port = free_port()
        self.server = uvicorn.Server(
            uvicorn.Config(
                self.app, host="127.0.0.1", port=self.port, log_level="error"
            )
        )

    async def __aenter__(self) -> "LiveServer":
        self.task = asyncio.create_task(self.server.serve())
        while not self.server.started:
            await asyncio.sleep(0.01)
        return self

    async def __aexit__(self, *exc) -> None:
        close_streams(self.app)
        self.server.should_exit = True
        await self.task


async def read_event(reader: asyncio.StreamReader) -> dict:
    """The next "state" event on an event stream (keep-alives skipped)."""
    while True:
        line = (await asyncio.wait_for(reader.readline(), 5)).decode()
        if line.startswith("data: "):
            return json.loads(line[6:])


class TestEventStream:
    def test_a_change_is_pushed_to_an_open_stream(self, tmp_path):
        async def scenario():
            async with LiveServer(tmp_path) as live:
                reader, writer = await asyncio.open_connection("127.0.0.1", live.port)
                writer.write(
                    f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:{live.port}\r\n"
                    "Accept: text/event-stream\r\n\r\n".encode()
                )
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
                assert b"200 OK" in head and b"text/event-stream" in head

                first = await read_event(reader)
                assert first["panels"] == [] and first["seq"] == 0

                live.state.show_panel("advice", "Walls first", "Barbarians.")
                pushed = await read_event(reader)
                assert pushed["panels"][0]["title"] == "Walls first"
                assert pushed["seq"] == 1

                # The daemon's own writes arrive the same way.
                await live.daemon.step()
                while True:
                    pushed = await read_event(reader)
                    if pushed["brief"]:
                        break
                assert pushed["brief"]["turn"] == 206 and pushed["map_rev"] == 1
                writer.close()
                return len(live.state._listeners)

        run(scenario())

    def test_a_closed_stream_stops_listening(self, tmp_path):
        async def scenario():
            async with LiveServer(tmp_path) as live:
                reader, writer = await asyncio.open_connection("127.0.0.1", live.port)
                writer.write(
                    f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:{live.port}\r\n\r\n".encode()
                )
                await read_event(reader)
                assert len(live.state._listeners) == 1
                writer.close()
                await writer.wait_closed()
                for _ in range(100):
                    live.state.show_panel("p", "T", f"tick {_}")
                    await asyncio.sleep(0.02)
                    if not live.state._listeners:
                        return True
                return False

        assert run(scenario())


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------


class TestTools:
    def test_daemon_down_says_how_to_start_it(self, monkeypatch):
        monkeypatch.setenv("CIV_MCP_COPILOT_PORT", str(free_port()))
        for coro in (
            tools.copilot_status(),
            tools.copilot_show_panel("a", "T", "b"),
            tools.copilot_highlight_tiles([{"x": 1, "y": 1}]),
            tools.copilot_pin_recommendation("T"),
            tools.copilot_clear(),
            tools.copilot_set_autonomy("scouts", "off"),
        ):
            reply = run(coro)
            assert "civ-mcp-copilot" in reply and "civ-mcp-broker" in reply
            assert "not answering" in reply

    def test_tools_drive_a_running_daemon(self, tmp_path, monkeypatch):
        async def scenario():
            async with LiveServer(tmp_path) as live:
                monkeypatch.setenv("CIV_MCP_COPILOT_PORT", str(live.port))
                out = [await tools.copilot_status()]
                await live.daemon.step()
                out.append(await tools.copilot_show_panel("advice", "Walls", "Now."))
                out.append(
                    await tools.copilot_highlight_tiles(
                        [{"x": 61, "y": 34, "label": "Here", "kind": "suggest"}]
                    )
                )
                out.append(
                    await tools.copilot_pin_recommendation("Build walls", ttl_turns=2)
                )
                out.append(await tools.copilot_set_autonomy("end_turn", "ask"))
                out.append(await tools.copilot_show_panel("advice", "", "x"))
                out.append(await tools.copilot_set_autonomy("end_turn", "always"))
                out.append(await tools.copilot_status())
                out.append(await tools.copilot_clear("panels"))
                out.append(await tools.copilot_clear("panels"))
                return out, live.state.snapshot()

        out, snap = run(scenario())
        assert out[0].startswith("Page is up, game not connected")
        assert out[1] == "Showing panel 'advice'."
        assert out[2] == "1 tile highlighted."
        assert out[3] == "Pinned as r1 for 2 turns."
        assert out[4].startswith("Saved: end_turn is now ask. Not acted on yet")
        assert out[5].startswith("Not shown: panel title is required")
        assert out[6].startswith("Not shown: Unknown level")
        status = out[7]
        assert "Netherlands, turn 206, Atomic Era." in status
        assert "Before you can end the turn: A city needs something to build" in status
        assert "Panels: advice (Walls)" in status
        assert "Pinned r1: Build walls (2 turns left)" in status
        assert "(61,34) Here" in status
        assert "not acted on yet" in status and "end_turn ask" in status
        assert len(status.splitlines()) <= 14  # short enough to say aloud
        assert out[8] == "Cleared 1 panel."
        assert out[9] == "Nothing to clear."
        assert snap["highlights"] and snap["recommendations"]

    def test_status_names_what_is_withheld(self):
        text = tools.narrate_status(
            DisplayState().snapshot(), {"end_turn": ["end_turn"]}
        )
        assert "Off while a person plays: end_turn." in text


# ---------------------------------------------------------------------------
# Tool gating
# ---------------------------------------------------------------------------

REAL_TOOLS = {t.name for t in run(server.mcp.list_tools())}
GATED = {name for group in tools.HUMAN_PLAY_GATES.values() for name in group}


CALLED: list[str] = []


def stand_in_server() -> MCPServer:
    """A server with the real tool names, so the real one is never edited.

    Each stand-in records that it ran, as the real tool would reach the game.
    """
    mcp = MCPServer("stand-in")
    CALLED.clear()

    def make(name: str):
        async def tool(save_name: str = "") -> str:
            CALLED.append(name)
            return f"{name} ran"

        return tool

    for name in sorted(REAL_TOOLS):
        mcp.add_tool(make(name), name=name, description=f"Does {name}.")
    return mcp


def names(mcp: MCPServer) -> set[str]:
    return {t.name for t in run(mcp.list_tools())}


def call(mcp: MCPServer, name: str, args: dict | None = None) -> str:
    async def go() -> str:
        async with Client(mcp) as client:
            result = await client.call_tool(name, args or {})
            return result.content[0].text

    return run(go())


COPILOT_TOOL_NAMES = {
    "copilot_status",
    "copilot_show_panel",
    "copilot_highlight_tiles",
    "copilot_pin_recommendation",
    "copilot_clear",
    "copilot_set_autonomy",
}


class TestToolGating:
    def test_the_table_names_real_tools(self):
        assert GATED <= REAL_TOOLS
        assert set(tools.HUMAN_PLAY_GATES) == set(tools.GATE_REASONS)
        assert set(tools.HUMAN_PLAY_GATES) == {
            "end_turn",
            "popups",
            "lifecycle",
            "diplomacy",
        }
        assert {
            "end_turn",
            "skip_remaining_units",
            "dismiss_popup",
            "kill_game",
            "launch_game",
            "restart_and_load",
            "load_save",
            "load_game_save",
            "load_save_from_menu",
            "respond_to_diplomacy",
            "respond_to_trade",
        } == GATED

    def test_default_mode_is_unchanged(self):
        mcp = stand_in_server()
        before = {t.name: t.description for t in run(mcp.list_tools())}
        assert tools.configure(mcp, {}) == {}
        assert tools.configure(mcp, {"CIV_MCP_COPILOT": "0"}) == {}
        # Opt-ins mean nothing without co-pilot mode.
        assert tools.configure(mcp, {"CIV_MCP_COPILOT_ALLOW": "end_turn"}) == {}
        assert {t.name: t.description for t in run(mcp.list_tools())} == before
        assert call(mcp, "end_turn") == "end_turn ran"
        assert {"list_map_pins", "set_map_pins", "clear_map_pins"} <= REAL_TOOLS
        assert not any(n.startswith("copilot_") for n in REAL_TOOLS)

    def test_the_real_server_is_untouched_by_default(self):
        assert tools.configure(server.mcp, {}) == {}
        listed = run(server.mcp.list_tools())
        assert {t.name for t in listed} == REAL_TOOLS
        assert not any("OFF while" in t.description for t in listed)
        assert server.mcp.instructions == tools.DEFAULT_INSTRUCTIONS

    def test_gated_tools_stay_listed_and_refuse(self):
        mcp = stand_in_server()
        withheld = tools.configure(mcp, {"CIV_MCP_COPILOT": "1"})
        assert withheld == {g: list(t) for g, t in tools.HUMAN_PLAY_GATES.items()}
        assert names(mcp) == REAL_TOOLS | COPILOT_TOOL_NAMES

        for group, gated in tools.HUMAN_PLAY_GATES.items():
            for name in gated:
                reply = call(mcp, name, {"save_name": "x"})
                assert reply == tools.refusal_message(name, group)
                assert reply.startswith(f"{name} is off: a person is playing")
                assert "Nothing was done" in reply
                assert f"CIV_MCP_COPILOT_ALLOW={group}" in reply
                assert len(reply) < 260  # short enough to relay aloud
        assert CALLED == []  # not one of them reached its real body

        # Everything else, run_lua included, still runs.
        assert call(mcp, "get_units") == "get_units ran"
        assert call(mcp, "run_lua") == "run_lua ran"
        assert call(mcp, "unit_action") == "unit_action ran"
        assert CALLED == ["get_units", "run_lua", "unit_action"]

    def test_the_real_tool_bodies_are_never_entered(self, monkeypatch):
        """The server's own functions, on a server with no game behind it.

        Any of them that got as far as its first line would fail on the
        missing lifespan context, and _logged would have been called.
        """
        logged = []
        monkeypatch.setattr(server, "_logged", lambda *a, **k: logged.append(a))
        monkeypatch.setattr(server, "_get_game", lambda ctx: logged.append(ctx))
        mcp = MCPServer("real functions, no game")
        for name in sorted(GATED):
            mcp.add_tool(getattr(server, name))
        tools.configure(mcp, {"CIV_MCP_COPILOT": "1"})
        real = {t.name: t for t in run(server.mcp.list_tools())}
        listed = {t.name: t for t in run(mcp.list_tools())}
        args = {
            "end_turn": dict.fromkeys(
                ("tactical", "strategic", "tooling", "planning", "hypothesis"), "x"
            ),
            "load_save": {"save_index": 1},
            "load_game_save": {"save_name": "x"},
            "respond_to_diplomacy": {"other_player_id": 1, "response": "POSITIVE"},
            "respond_to_trade": {"other_player_id": 1, "accept": True},
        }
        for name in sorted(GATED):
            assert listed[name].input_schema == real[name].input_schema
            assert "is off" in call(mcp, name, args.get(name))
        assert logged == []

    def test_a_refusing_tool_keeps_its_arguments_and_says_it_is_off(self):
        plain = {t.name: t for t in run(stand_in_server().list_tools())}
        mcp = stand_in_server()
        tools.configure(mcp, {"CIV_MCP_COPILOT": "1"})
        gated = {t.name: t for t in run(mcp.list_tools())}
        for name in GATED:
            assert gated[name].input_schema == plain[name].input_schema
            assert gated[name].description.startswith("OFF while a person is playing")
            assert gated[name].description.endswith(f"Does {name}.")
        assert gated["get_units"].description == "Does get_units."

    @pytest.mark.parametrize("group", sorted(tools.HUMAN_PLAY_GATES))
    def test_each_opt_in_restores_its_group_only(self, group):
        mcp = stand_in_server()
        env = {"CIV_MCP_COPILOT": "1", "CIV_MCP_COPILOT_ALLOW": f" {group.upper()} "}
        withheld = tools.configure(mcp, env)
        assert group not in withheld
        allowed = set(tools.HUMAN_PLAY_GATES[group])
        for name in sorted(GATED):
            reply = call(mcp, name)
            if name in allowed:
                assert reply == f"{name} ran"
            else:
                assert "is off" in reply
        assert sorted(CALLED) == sorted(allowed)
        listed = {t.name: t.description for t in run(mcp.list_tools())}
        assert all(listed[name] == f"Does {name}." for name in allowed)

    def test_all_opt_ins_restore_everything(self):
        mcp = stand_in_server()
        allow = ",".join(tools.HUMAN_PLAY_GATES)
        env = {"CIV_MCP_COPILOT": "1", "CIV_MCP_COPILOT_ALLOW": allow}
        assert tools.configure(mcp, env) == {}
        for name in sorted(GATED):
            assert call(mcp, name) == f"{name} ran"

    def test_a_gated_tool_removed_by_another_switch_is_skipped(self):
        mcp = stand_in_server()
        mcp.remove_tool("dismiss_popup")
        tools.configure(mcp, {"CIV_MCP_COPILOT": "1"})
        assert "dismiss_popup" not in names(mcp)

    def test_instructions_default(self):
        assert tools.server_instructions({}) == tools.DEFAULT_INSTRUCTIONS
        assert "get_game_overview" in tools.DEFAULT_INSTRUCTIONS

    def test_instructions_in_copilot_mode(self):
        text = tools.server_instructions({"CIV_MCP_COPILOT": "1"})
        assert "a person is playing" in text and "You advise" in text
        assert "copilot_status" in text and "side display" in text
        for group, gated in tools.HUMAN_PLAY_GATES.items():
            assert f"CIV_MCP_COPILOT_ALLOW={group}" in text
            assert all(name in text for name in gated)
        assert "Do not use run_lua" in text

    def test_instructions_leave_out_groups_that_are_allowed(self):
        env = {"CIV_MCP_COPILOT": "1", "CIV_MCP_COPILOT_ALLOW": "end_turn,popups"}
        text = tools.server_instructions(env)
        assert "skip_remaining_units" not in text and "dismiss_popup" not in text
        assert "kill_game" in text and "respond_to_diplomacy" in text
        everything = {**env, "CIV_MCP_COPILOT_ALLOW": ",".join(tools.GATE_REASONS)}
        text = tools.server_instructions(everything)
        assert "are off" not in text and "run_lua" not in text
        assert "a person is playing" in text

    def test_copilot_tools_are_described_and_annotated(self):
        mcp = stand_in_server()
        tools.configure(mcp, {"CIV_MCP_COPILOT": "1"})
        added = [t for t in run(mcp.list_tools()) if t.name.startswith("copilot_")]
        assert all(t.description for t in added)
        status = next(t for t in added if t.name == "copilot_status")
        assert status.annotations.read_only_hint is True

    def test_watchers_do_not_start_when_a_person_is_playing(self, monkeypatch):
        class Service:
            started = False

            def start(self) -> None:
                self.started = True

        monkeypatch.delenv("CIV_MCP_COPILOT", raising=False)
        camera, popups = Service(), Service()
        assert server._start_spectator_services(camera, popups) is True
        assert camera.started and popups.started

        monkeypatch.setenv("CIV_MCP_COPILOT", "1")
        camera, popups = Service(), Service()
        assert server._start_spectator_services(camera, popups) is False
        assert not camera.started and not popups.started


class TestSettings:
    def test_endpoint_defaults_and_overrides(self):
        assert settings.copilot_endpoint({}) == ("127.0.0.1", 43181)
        env = {"CIV_MCP_COPILOT_HOST": "localhost", "CIV_MCP_COPILOT_PORT": "5000"}
        assert settings.copilot_endpoint(env) == ("localhost", 5000)
        assert settings.copilot_endpoint({"CIV_MCP_COPILOT_PORT": "x"})[1] == 43181
        assert settings.copilot_endpoint({"CIV_MCP_COPILOT_PORT": "0"})[1] == 43181

    def test_loopback(self):
        assert settings.is_loopback_host("127.0.0.1")
        assert settings.is_loopback_host("LocalHost")
        assert settings.is_loopback_host("::1")
        assert not settings.is_loopback_host("0.0.0.0")
        assert not settings.is_loopback_host("192.168.1.20")

    def test_daemon_refuses_a_public_bind_unless_told(self, monkeypatch):
        from civ_mcp.copilot import daemon

        monkeypatch.delenv("CIV_MCP_COPILOT_ALLOW_REMOTE", raising=False)
        with pytest.raises(SystemExit, match="no authentication"):
            daemon.main(["--host", "0.0.0.0"])

    def test_the_daemon_is_pinned_to_the_broker_port_by_default(self, monkeypatch):
        """Without --direct a connection can never reach the game's own port."""
        from civ_mcp.copilot import daemon

        seen = {}

        class Stop(Exception):
            pass

        def fake_connection(*args, **kwargs):
            seen["kwargs"] = kwargs
            raise Stop

        monkeypatch.setattr(daemon, "GameConnection", fake_connection)
        monkeypatch.setenv("CIV_MCP_BROKER_PORT", "43999")
        with pytest.raises(Stop):
            run(daemon.serve(daemon._parse_args([])))
        assert seen["kwargs"] == {"port": 43999}
        with pytest.raises(Stop):
            run(daemon.serve(daemon._parse_args(["--direct"])))
        assert seen["kwargs"] == {}


def test_lifted_turn_checks_are_the_ones_end_turn_uses():
    from civ_mcp import end_turn, turn_checks

    assert end_turn._check_empire_warnings is turn_checks.check_empire_warnings
    assert end_turn._check_victory_proximity is turn_checks.check_victory_proximity
    assert end_turn.read_end_turn_blockers is turn_checks.read_end_turn_blockers

    class Conn:
        async def execute_write(self, lua, timeout=5.0):
            assert lua == lq.build_end_turn_blocking_query()
            return ["BLOCKING|ENDTURN_BLOCKING_UNITS|Command Units"]

    blockers = run(turn_checks.read_end_turn_blockers(GameState(Conn())))
    assert blockers == [("ENDTURN_BLOCKING_UNITS", "Command Units")]


def test_recovery_respects_lifecycle_permission():
    env = {"CIV_MCP_COPILOT": "1", "CIV_MCP_AUTO_RECOVER": "1"}
    assert not settings.auto_recover_enabled(env)
    env["CIV_MCP_COPILOT_ALLOW"] = "lifecycle"
    assert settings.auto_recover_enabled(env)
    env["CIV_MCP_AUTO_RECOVER"] = "0"
    assert not settings.auto_recover_enabled(env)


@pytest.mark.parametrize("bind,host", [("0.0.0.0", "127.0.0.1"), ("::", "::1")])
def test_client_uses_loopback_for_wildcards(bind, host, monkeypatch):
    from civ_mcp.copilot import client

    monkeypatch.setenv(settings.COPILOT_HOST_ENV, bind)
    assert client._client_endpoint()[0] == host
    assert host in client.base_url()


def test_failed_save_does_not_change_orders(tmp_path, monkeypatch):
    d, _, state = make_daemon(tmp_path)
    run(d.step())
    before = d.orders.autonomy.copy()

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(orders_mod, "save_orders", fail)
    with pytest.raises(OSError):
        d.set_autonomy("scouts", "off")
    assert d.orders.autonomy == before == state.orders["autonomy"]


def test_first_gather_at_clock_zero_and_wrapped_threat(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        "civ_mcp.copilot.daemon.time", SimpleNamespace(monotonic=lambda: 0)
    )
    d, conn, _ = make_daemon(tmp_path)
    conn.replies["empire"] = [x.replace("Amsterdam|61", "Amsterdam|0") for x in EMPIRE]
    conn.replies["threats"] = [
        conn.replies["threats"][0].replace("63,34", "83,34"),
        "THREATS_END",
    ]
    run(d.step())
    assert conn.names()[:2] == ["tick", "hooks"]
    assert d.brief.threats[0].distance == 1


@pytest.mark.parametrize("reply", [EMPIRE[:-1], EMPIRE, LuaError("loading")])
def test_bad_read_after_game_change_keeps_previous_identity(tmp_path, reply):
    d, conn, state = make_daemon(tmp_path)
    run(d.step())
    old = state.game.copy()
    state.show_panel("advice", "Plan", "Keep this")
    conn.replies["tick"] = ["TICK|206|0|222|1|1|0"]
    conn.replies["empire"] = reply
    run(d.step())
    assert state.game == old and state.panels and d._turn is None
    conn.calls.clear()
    run(d.step())
    assert conn.names() == ["tick"]
    conn.replies["empire"] = EMPIRE[:-1] + ["EMPIRE_END|222|84"]
    d._failed_at = float("-inf")
    run(d.step())
    assert state.game["seed"] == 222 and not state.panels


def test_truncated_map_retried_in_same_turn(tmp_path):
    d, conn, state = make_daemon(tmp_path)
    conn.replies["map"] = MAP[:-1]
    run(d.step())
    assert state.map is None
    conn.replies["map"] = MAP
    run(d.step())
    assert conn.names().count("map") == 1
    d._failed_at = float("-inf")
    run(d.step())
    assert state.map and conn.names().count("map") == 2


def test_refresh_during_gather_is_preserved(tmp_path, monkeypatch):
    d, conn, _ = make_daemon(tmp_path)
    original = d.builder.gather

    async def request_during_read(*args, **kwargs):
        d.request_refresh()
        return await original(*args, **kwargs)

    monkeypatch.setattr(d.builder, "gather", request_during_read)
    run(d.step())
    run(d.step())
    assert conn.names().count("map") == 2


@pytest.mark.parametrize(
    "query,card_id",
    [
        ("overview", "empire"),
        ("trade", "trade"),
        ("rivals", "empire"),
        ("blockers", "blockers"),
    ],
)
def test_failed_checks_are_not_quiet(query, card_id):
    conn = FakeConn()
    conn.replies["empire"] = [
        x.replace("TURN|206", "TURN|210") for x in EMPIRE[:3] + EMPIRE[-2:]
    ]
    conn.replies["overview"] = [OVERVIEW[0].replace("-10.0", "10.0")]
    conn.replies[query] = [] if query in ("blockers", "trade") else LuaError("oops")
    b = run(BriefBuilder(GameState(conn)).gather())
    assert b.card(card_id).status == "unavailable"
    assert any(not t.ok for t in b.timings)
    if query == "blockers":
        assert run(turn_checks.read_end_turn_blockers(GameState(conn))) == []


def test_no_military_claim_between_comparisons():
    conn = FakeConn()
    conn.replies["empire"] = EMPIRE[:3] + EMPIRE[-2:]
    conn.replies["overview"] = [OVERVIEW[0].replace("-10.0", "10.0")]
    b = run(BriefBuilder(GameState(conn)).gather())
    assert "military" not in b.card("empire").summary


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_nonfinite_settle_uses_default(value):
    assert settings.broker_settle({settings.BROKER_SETTLE_ENV: value}) == 30
    assert settings.copilot_settle({settings.COPILOT_SETTLE_ENV: value}) == 30


def test_failed_tick_after_handshake_still_backs_off(tmp_path):
    d, conn, _ = make_daemon(tmp_path)
    conn.replies["tick"] = LuaError("not ready")
    for expected in (5, 10, 20, 40, 60, 60):
        again(d)
        assert run(d.step()) == expected
    assert conn.handshakes == 6
    d._failures = 1024
    again(d)
    assert run(d.step()) == 60


def test_refresh_on_inactive_turn_still_gathers_when_it_opens(tmp_path):
    d, conn, _ = make_daemon(tmp_path)
    conn.active = False
    d.request_refresh()
    run(d.step())
    conn.calls.clear()
    conn.active = True
    run(d.step())
    assert {"map", "victory", "threats"} <= set(conn.names())


@pytest.mark.parametrize(
    ("query", "complete"), [("threats", "NO_THREATS"), ("victory", "VICTORY_END")]
)
def test_all_clear_requires_complete_scan(query, complete):
    conn = FakeConn()
    builder = BriefBuilder(GameState(conn))
    for reply in (conn.replies[query][:-1], []):
        conn.replies[query] = reply
        assert run(builder.gather()).card(query).status == "unavailable"
    conn.replies[query] = [complete]
    assert run(builder.gather()).card(query).status == "quiet"


def test_science_target_reached():
    conn = FakeConn()
    conn.replies["victory"] = ["SCI_THREAT|Korea|4|4", "VICTORY_END"]
    result = run(BriefBuilder(GameState(conn)).gather()).card("victory")
    assert "finished all 4" in str(result.items)
    assert "one short" not in str(result.items)
