"""Reaching the main menu on a cold start, and auto-boot's load retry.

No game is involved: OCR results are scripted screens and clicks are
recorded. The screens are trimmed from a real Windows run, where the copyright
splash sat for 90 seconds waiting for a click on its "Continue" button.
"""

import asyncio

import pytest

from civ_mcp import game_launcher, server

SPLASH = [
    ("SID MEIER'S", 1900, 600, 200, 30),
    ("CIVILIZATION YI", 1900, 660, 600, 60),
    (
        "2023 Take-Two Interactive Software, Inc. Developed by Firaxis Games.",
        1900,
        900,
        900,
        20,
    ),
    ("Continue", 1921, 1277, 100, 17),
]
MAIN_MENU = [
    ("CIVILIZATION", 1900, 660, 600, 60),
    ("Single Player", 1845, 973, 154, 27),
    ("Q) Multiplayer", 1845, 1010, 154, 27),
    ("Exit to Desktop", 1845, 1300, 154, 27),
]
LEADER_SCREEN = [
    ("Hammurabi", 1600, 400, 300, 40),
    ("CONTINUE GAME", 1612, 1631, 200, 30),
]


@pytest.fixture
def screens(monkeypatch):
    """Feed _wait_for_main_menu a script of screens; record clicks.

    A click on the splash's "Continue" advances to the next screen, the way
    the game does. Without a click the screen stays put.
    """
    state = {"script": [], "clicks": []}

    def ocr(_win=None):
        return state["script"][0]

    def click(x, y):
        state["clicks"].append((x, y))
        if len(state["script"]) > 1:
            state["script"].pop(0)

    monkeypatch.setattr(game_launcher, "_require_gui_deps", lambda: None)
    monkeypatch.setattr(game_launcher, "_find_game_window", lambda: object())
    monkeypatch.setattr(game_launcher, "_ocr_game_window", ocr)
    monkeypatch.setattr(game_launcher, "_ocr_fullscreen", ocr)
    monkeypatch.setattr(game_launcher, "_bring_to_front", lambda pid=None: None)
    monkeypatch.setattr(game_launcher, "_click", click)
    monkeypatch.setattr(game_launcher.time, "sleep", lambda _s: None)
    return state


def test_clicks_through_the_startup_splash(screens):
    screens["script"] = [SPLASH, MAIN_MENU]
    match = game_launcher._wait_for_main_menu(timeout=5)
    assert match is not None and match[0] == "Single Player"
    assert screens["clicks"] == [(1921, 1277)]


def test_main_menu_needs_no_click(screens):
    screens["script"] = [MAIN_MENU]
    assert game_launcher._wait_for_main_menu(timeout=5)[0] == "Single Player"
    assert screens["clicks"] == []


def test_never_clicks_continue_game(screens):
    # "CONTINUE GAME" belongs to the leader screen; only the splash's exact
    # "Continue" is clicked, so this times out without a click.
    screens["script"] = [LEADER_SCREEN]
    assert game_launcher._wait_for_main_menu(timeout=0.01) is None
    assert screens["clicks"] == []


def test_stops_clicking_a_splash_that_does_not_advance(screens, monkeypatch):
    screens["script"] = [SPLASH]
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(game_launcher.time, "time", lambda: next(clock))
    assert game_launcher._wait_for_main_menu(timeout=200) is None
    assert len(screens["clicks"]) == 3


@pytest.mark.parametrize(
    ("result", "failed"),
    [
        ("FAILED: Could not find 'Single Player' on main menu.", True),
        ("Error: Save 'X' not found in Lua query or on filesystem.", True),
        ("Save loading (49s). Steps: Clicked Single Player", False),
        ("Loading save: X. Game will reload", False),
    ],
)
def test_load_failed(result, failed):
    assert server._load_failed(result) is failed


def test_auto_boot_retries_a_failed_load_then_stops(monkeypatch):
    """A failed load is retried once; a second failure ends auto-boot
    before the leader-screen CONTINUE click."""
    loads = []

    async def load(conn, name):
        loads.append(name)
        return "FAILED: Could not find 'Single Player' on main menu."

    class Conn:
        gamecore_index = None

        async def connect(self):
            return None

    async def no_sleep(_s):
        return None

    clicked = []
    monkeypatch.setattr("civ_mcp.game_lifecycle.load_game_save", load)
    monkeypatch.setattr("civ_mcp.game_lifecycle.clear_mcp_autosaves", lambda: None)
    monkeypatch.setattr(game_launcher, "_launch_game_sync", lambda: "running")
    monkeypatch.setattr(game_launcher, "_click_text", lambda *a, **k: clicked.append(a))
    monkeypatch.setattr(server.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(server.heartbeat, "write", lambda *_a, **_k: None)

    asyncio.run(server._auto_boot(Conn(), "0A_GROUND_CONTROL"))
    assert loads == ["0A_GROUND_CONTROL", "0A_GROUND_CONTROL"]
    assert clicked == []


def test_auto_boot_skips_continue_the_loader_already_clicked(monkeypatch):
    """Menu loads click CONTINUE GAME themselves. Auto-boot must not hunt for
    it again: on a live map that ends in blind positional clicks."""

    async def load(conn, name):
        return (
            "Save loading (54s). Steps: Clicked Single Player, Clicked Load "
            "Game, Selected save 0A_GROUND_CONTROL, Clicked CONTINUE"
        )

    class Conn:
        gamecore_index = None

        async def connect(self):
            return None

        async def reconnect(self):
            self.gamecore_index = 1

        async def execute_read(self, lua, timeout=5.0):
            raise ConnectionError("stop after the ready check")

    async def no_sleep(_s):
        return None

    clicks = []
    monkeypatch.setattr("civ_mcp.game_lifecycle.load_game_save", load)
    monkeypatch.setattr("civ_mcp.game_lifecycle.clear_mcp_autosaves", lambda: None)
    monkeypatch.setattr(game_launcher, "_launch_game_sync", lambda: "running")
    monkeypatch.setattr(game_launcher, "_click_text", lambda *a, **k: clicks.append(a))
    monkeypatch.setattr(
        game_launcher, "_click_continue_positional", lambda: clicks.append("grid")
    )
    monkeypatch.setattr(server.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(server.heartbeat, "write", lambda *_a, **_k: None)

    try:
        asyncio.run(server._auto_boot(Conn(), "0A_GROUND_CONTROL"))
    except ConnectionError:
        pass
    assert clicks == []
