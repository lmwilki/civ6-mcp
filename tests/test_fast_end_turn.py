"""CIV_MCP_FAST_END_TURN is an opt-in switch, off unless set to a true value."""

import pytest

from civ_mcp.settings import FAST_END_TURN_ENV, fast_end_turn_enabled


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, False),
        ("", False),
        ("0", False),
        ("false", False),
        ("off", False),
        ("1", True),
        ("true", True),
    ],
)
def test_flag(value, expected):
    env = {} if value is None else {FAST_END_TURN_ENV: value}
    assert fast_end_turn_enabled(env) is expected


def test_off_when_unset_in_the_process_environment(monkeypatch):
    monkeypatch.delenv(FAST_END_TURN_ENV, raising=False)
    assert fast_end_turn_enabled() is False
