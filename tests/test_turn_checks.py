"""The turn checks: wording for agents is fixed, facts are structured.

``end_turn`` reports these strings to agents, so they must not drift. The
expected text below was produced by the functions as they were before they
were split into "find the facts" and "word them".
"""

from __future__ import annotations

import asyncio

from civ_mcp import lua as lq
from civ_mcp import turn_checks
from civ_mcp.game_state import GameState

OVERVIEW = (
    "{turn}|0|Netherlands|Wilhelmina|50.0|-10.0|300.0|200.0|10.0|None|Cold War"
    "|4|30|900|100|5|64|80.0|90.0"
)
RIVALS = [
    "RIVAL|1|Korea|1200|9|80|450.5|200.0|60.0|900|60|40|10.0|1|3|IRON:5",
    "RIVAL|2|Egypt|800|6|50|120.0|150.0|30.0|150|40|30|5.0|0|0|",
]
VICTORY = [
    "REL_THREAT|Spain|Catholicism|8|8",
    "REL_THREAT|Arabia|Islam|7|8",
    "REL_THREAT|India|Hinduism|3|8",
    "DIPLO_THREAT|Canada|20",
    "DIPLO_THREAT|Sweden|18",
    "DIPLO_THREAT|Egypt|15",
    "DIPLO_THREAT|Mali|12",
    "SCI_THREAT|Korea|3|4",
    "SCI_THREAT|Japan|1|4",
]


class Conn:
    def __init__(self, turn: int = 205, trade: str = "TRCAP|7|6", victory=None):
        self.turn, self.trade = turn, trade
        self.victory = VICTORY if victory is None else victory
        self.asked: list[str] = []

    async def execute_write(self, lua: str, timeout: float = 5.0) -> list[str]:
        for marker, name, reply in (
            ('"EXPLORE|"', "overview", [OVERVIEW.format(turn=self.turn)]),
            ('"TRCAP|"', "trade", [self.trade]),
            ('"RIVAL|"', "rivals", RIVALS),
            ('"DIPLO_THREAT|"', "victory", self.victory),
        ):
            if marker in lua:
                self.asked.append(name)
                return list(reply)
        raise AssertionError(lua[:80])

    async def execute_read(self, lua: str, timeout: float = 5.0) -> list[str]:
        assert "GetMilitaryStrength" in lua
        self.asked.append("military")
        return ["400"]


def snapshot(turn: int = 205) -> lq.TurnSnapshot:
    cities = [
        lq.CitySnapshot(
            1, "Ratumacos", 9, "Walls", loyalty=24.0, loyalty_per_turn=-6.0
        ),
        lq.CitySnapshot(2, "Opango", 6, "Campus", loyalty=25.0, loyalty_per_turn=-2.0),
        lq.CitySnapshot(3, "Amsterdam", 26, "", loyalty=100.0, loyalty_per_turn=8.0),
    ]
    return lq.TurnSnapshot(
        turn=turn,
        units={},
        cities={c.city_id: c for c in cities},
        current_research="",
        current_civic="",
        stockpiles=[
            lq.ResourceStockpile("Oil", 50, 50, 6, 2, 1),
            lq.ResourceStockpile("Iron", 10, 50, 3, 0, 0),
        ],
    )


def run(coro):
    return asyncio.run(coro)


def dump(events) -> list[tuple[int, str, str]]:
    return [(e.priority, e.category, e.message) for e in events]


CRISIS = (
    "LOYALTY CRISIS: Ratumacos losing -6.0/t (loyalty 24) — will rebel in ~4 turns!"
)
WARNING = "LOYALTY WARNING: Opango at 25 loyalty (-2.0/t)"
CAP = "RESOURCE CAP: Oil 50/50 (+5/t) — excess is wasted. Trade surplus or spend it."
DEFICIT = "DEFICIT: Gold -10/t with 50 in treasury — bankrupt in ~5 turns."


def test_empire_warnings_wording_on_a_scoreboard_turn():
    conn = Conn(205, "TRCAP|7|6")
    events, score = run(turn_checks.check_empire_warnings(GameState(conn), snapshot()))
    assert score == 900
    assert conn.asked == ["overview", "trade", "rivals", "military"]
    assert dump(events) == [
        (1, "city", CRISIS),
        (2, "city", WARNING),
        (3, "economy", CAP),
        (2, "economy", DEFICIT),
        (
            2,
            "economy",
            "IDLE TRADE ROUTE: 1 unused route capacity (6/7 active). "
            "Build a Trader or assign an idle one.",
        ),
        (
            2,
            "scoreboard",
            "SCOREBOARD: Your science (300.0/t) ranks 2 of 3. Leader: Korea at 450.5/t.",
        ),
        (2, "military", "MILITARY WARNING: Korea has 900 military (2.2x ours at 400)."),
    ]


def test_empire_warnings_wording_on_an_ordinary_turn():
    conn = Conn(203, "TRCAP|7|5")
    events, _ = run(turn_checks.check_empire_warnings(GameState(conn), snapshot(203)))
    assert conn.asked == ["overview", "trade"]
    assert dump(events)[-1] == (
        2,
        "economy",
        "IDLE TRADE ROUTE: 2 unused route capacities (5/7 active). "
        "Build a Trader or assign an idle one.",
    )
    assert len(events) == 5


def test_empire_warnings_without_a_snapshot():
    conn = Conn()
    events, score = run(turn_checks.check_empire_warnings(GameState(conn), None))
    assert score == 900 and conn.asked == ["overview", "trade"]
    assert [e.message.split(":")[0] for e in events] == ["DEFICIT", "IDLE TRADE ROUTE"]


def test_victory_proximity_wording():
    events = run(turn_checks.check_victory_proximity(GameState(Conn())))
    assert dump(events) == [
        (
            1,
            "victory",
            "!!! RELIGIOUS VICTORY IMMINENT: Spain's Catholicism is majority in "
            "ALL 8 civilizations!",
        ),
        (
            1,
            "victory",
            "!! RELIGIOUS VICTORY THREAT: Arabia's Islam is majority in 7/8 civilizations!",
        ),
        (
            1,
            "victory",
            "!!! DIPLOMATIC VICTORY IMMINENT: Canada has 20/20 DVP — wins "
            "immediately, does NOT wait for World Congress!",
        ),
        (
            1,
            "victory",
            "!! DIPLOMATIC VICTORY THREAT: Sweden has 18/20 DVP — wins IMMEDIATELY "
            "at 20, does not wait for WC. Must strip DVP at next World Congress "
            "BEFORE they reach 20.",
        ),
        (1, "victory", "!! DIPLOMATIC VICTORY THREAT: Egypt has 15/20 DVP!"),
        (2, "victory", "Diplomatic race: Mali has 12/20 DVP."),
        (
            1,
            "victory",
            "!! SCIENCE VICTORY IMMINENT: Korea has 3/4 space race projects!",
        ),
        (2, "victory", "Science race: Japan has 1/4 space race projects."),
    ]


def test_victory_proximity_with_victories_switched_off():
    """As before the split: the VENABLED line is matched whole."""
    one = Conn(victory=VICTORY + ["VENABLED|VICTORY_TECHNOLOGY"])
    events = run(turn_checks.check_victory_proximity(GameState(one)))
    assert [e.message.split(":")[0] for e in events] == [
        "!! SCIENCE VICTORY IMMINENT",
        "Science race",
    ]
    two = Conn(victory=VICTORY + ["VENABLED|VICTORY_TECHNOLOGY,VICTORY_CONQUEST"])
    assert run(turn_checks.check_victory_proximity(GameState(two))) == []


def test_findings_carry_the_facts():
    report = run(turn_checks.empire_warning_findings(GameState(Conn()), snapshot()))
    found, overview = report.findings, report.overview
    by_kind = {f.kind: f for f in found}
    assert set(by_kind) == {
        "loyalty_crisis",
        "loyalty_warning",
        "resource_cap",
        "deficit",
        "idle_trade",
        "science_rank",
        "military_gap",
    }
    assert by_kind["loyalty_crisis"].facts == {
        "city": "Ratumacos",
        "loyalty": 24.0,
        "per_turn": -6.0,
        "turns_left": 4,
    }
    assert by_kind["idle_trade"].facts == {"idle": 1, "active": 6, "capacity": 7}
    assert by_kind["military_gap"].facts == {"civ": "Korea", "theirs": 900, "ours": 400}
    assert (overview.science_yield, overview.gold, overview.total_population) == (
        300.0,
        50.0,
        64,
    )
    kinds = [
        f.kind for f in run(turn_checks.victory_proximity_findings(GameState(Conn())))
    ]
    assert kinds == [
        "religious_imminent",
        "religious_threat",
        "diplomatic_imminent",
        "diplomatic_close",
        "diplomatic_threat",
        "diplomatic_race",
        "science_imminent",
        "science_race",
    ]
