"""Exercise the SET_FOCUS payload and the separate InGame readback."""

import asyncio
from unittest.mock import AsyncMock, call

import pytest
from ruleset_stubs import GATHERING_STORM, run_lua

from civ_mcp import lua as lq
from civ_mcp.game_state import GameState

# Food and gold ignored, production favored. Capture the actual command
# arguments rather than matching the generated Lua source.
CITY = """
local food, prod, gold = {Index=0}, {Index=1}, {Index=2}
GameInfo.Yields = setmetatable({
    YIELD_FOOD=food, YIELD_PRODUCTION=prod, YIELD_GOLD=gold
}, {__call=function()
    local rows, i = {food, prod, gold}, 0
    return function() i = i + 1; return rows[i] end
end})
local city = CityManager.GetCity(0, 0)
function city:GetCitizens()
    return {
        IsFavoredYield=function(_, i) return i == 1 end,
        IsDisfavoredYield=function(_, i) return i == 0 or i == 2 end
    }
end
function CityManager.RequestCommand(c, command, args)
    local t = CityCommandTypes
    assert(c == city and command == t.SET_FOCUS)
    print(args[t.PARAM_YIELD_TYPE], args[t.PARAM_FLAGS], args[t.PARAM_DATA0])
end
"""


@pytest.mark.parametrize(
    "focus, commands",
    [
        ("food", [(0, 1, 0), (1, 0, 0), (0, 0, 1)]),
        ("YIELD_PRODUCTION", []),
        ("default", [(0, 1, 0), (1, 0, 0), (2, 1, 0)]),
    ],
)
def test_focus_commands(focus, commands):
    lines, _ = run_lua(CITY + lq.build_set_yield_focus(65536, focus), GATHERING_STORM)
    assert [tuple(map(int, line.split())) for line in lines[:-2]] == commands
    assert lines[-2].startswith("OK:FOCUS_")
    assert lines[-1] == lq.SENTINEL


SET = ["OK:FOCUS_SET|YIELD_FOOD|favored"]
CLEAR = ["OK:FOCUS_CLEARED|All yield focus cleared"]


def snapshot(**flags):
    yields = ("FOOD", "PRODUCTION", "GOLD", "SCIENCE", "CULTURE", "FAITH")
    return [f"FOCUS|YIELD_{y}|{flags.get(y, 'neutral')}" for y in yields]


def run(focus, ack, *reads):
    conn = AsyncMock()
    conn.execute_write.side_effect = [ack, *reads]
    result = asyncio.run(GameState(conn).set_city_focus(65536, focus))
    assert conn.execute_write.await_args_list == [
        call(lq.build_set_yield_focus(65536, focus)),
        *[call(lq.build_city_yield_focus_query(65536)) for _ in reads],
    ]
    return result


def test_wait_for_focus_without_resending():
    final = snapshot(FOOD="favored", GOLD="disfavored")
    assert run("YIELD_FOOD", SET, snapshot(), final) == "FOCUS_SET|YIELD_FOOD|favored"
    assert run("default", CLEAR, snapshot()) == "FOCUS_CLEARED|All yield focus cleared"


@pytest.mark.parametrize(
    "focus, ack, stale",
    [
        ("food", SET, snapshot()),
        ("food", SET, snapshot(FOOD="disfavored")),
        ("food", SET, snapshot(FOOD="favored", PRODUCTION="favored")),
        ("food", SET, snapshot(FOOD="favored")[:-1]),
        ("food", SET, snapshot(FOOD="favored") + ["FOCUS|YIELD_FOOD|neutral"]),
        ("default", CLEAR, snapshot(GOLD="disfavored")),
    ],
)
def test_ack_alone_is_not_success(focus, ack, stale):
    assert run(focus, ack, stale, stale, stale).startswith("Error: FOCUS_NOT_CONFIRMED")


def test_missing_or_failed_command_skips_readback():
    assert run("food", []).startswith("Error:")
    assert run("food", CLEAR).startswith("Error:")
    assert run("food", ["ERR:CITY_NOT_FOUND"]) == "Error: CITY_NOT_FOUND"
