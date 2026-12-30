"""Co-pilot mode for the MCP server: the copilot_* tools and the tool gate.

With ``CIV_MCP_COPILOT=1`` a person is playing and the agent advises. The
server then:

* adds the ``copilot_*`` tools, which drive the side-monitor page by posting
  to the co-pilot daemon;
* turns off the tools in ``HUMAN_PLAY_GATES`` that would take the game out
  of the player's hands, unless ``CIV_MCP_COPILOT_ALLOW`` names their group.
  They stay listed; a call does nothing and says how to allow the tool;
* tells the agent so in the server's instructions;
* does not start the popup watcher or the camera controller (see
  ``server.lifespan``).

Without it nothing here is registered and the tool list is unchanged.

The replies are short on purpose: the reader is a voice agent.
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from civ_mcp import settings
from civ_mcp.copilot import client

# Tools that act for the player in ways a person at the keyboard would not
# expect, by group. In co-pilot mode a group's tools refuse to run unless
# CIV_MCP_COPILOT_ALLOW lists the group. run_lua is not gated here: it keeps
# its own switch (CIV_MCP_DISABLE_LUA), and the instructions tell the agent
# not to use it to get round a gate.
HUMAN_PLAY_GATES: dict[str, tuple[str, ...]] = {
    # Ends the turn, resolving blockers and dismissing popups on the way;
    # skip_remaining_units uses up every unit's moves.
    "end_turn": ("end_turn", "skip_remaining_units"),
    # Closes whatever popup the player may be reading.
    "popups": ("dismiss_popup",),
    # Loads over, kills or relaunches the game the player is in.
    "lifecycle": (
        "load_save",
        "load_game_save",
        "load_save_from_menu",
        "kill_game",
        "launch_game",
        "restart_and_load",
    ),
    # Answers another leader on the player's behalf.
    "diplomacy": ("respond_to_diplomacy", "respond_to_trade"),
}


# Why each group is off, for the refusal and the instructions.
GATE_REASONS: dict[str, str] = {
    "end_turn": "it would end the turn or use up units' moves for them",
    "popups": "it would close a popup they may be reading",
    "lifecycle": "it would load over, close or relaunch their game",
    "diplomacy": "it would answer another leader for them",
}

DEFAULT_INSTRUCTIONS = (
    "Read game state and issue commands to a running Civ 6 game. "
    "Call get_game_overview first to orient yourself."
)


def refusal_message(tool: str, group: str) -> str:
    """What a gated tool returns in place of running."""
    return (
        f"{tool} is off: a person is playing this game and "
        f"{GATE_REASONS[group]}. Nothing was done. To allow it, set "
        f"{settings.COPILOT_ALLOW_ENV}={group} in the MCP server's environment "
        "and restart the server."
    )


def server_instructions(environ: Mapping[str, str] | None = None) -> str:
    """The MCP server's instructions: the usual ones, or the co-pilot brief."""
    if not settings.copilot_enabled(environ):
        return DEFAULT_INSTRUCTIONS
    lines = [
        "Co-pilot mode: a person is playing this Civ 6 game themselves. You "
        "advise; you do not play. Read the game with the get_* tools and put "
        "what you say on their side display with the copilot_* tools. Call "
        "copilot_status first to see the turn brief and what is already on "
        "screen. Act on the game only when the player asks you to.",
    ]
    off = withheld_tools(environ)
    if off:
        lines.append("These tools are off and refuse when called:")
        lines += [
            f"- {', '.join(tools)}: {GATE_REASONS[group]}. "
            f"Allowed with {settings.COPILOT_ALLOW_ENV}={group}."
            for group, tools in off.items()
        ]
        lines.append(
            f"{settings.COPILOT_ALLOW_ENV} takes a comma-separated list of "
            "groups; the player sets it and restarts the server. Do not use "
            "run_lua to do what a tool that is off would have done."
        )
    return "\n".join(lines)


def withheld_tools(environ: Mapping[str, str] | None = None) -> dict[str, list[str]]:
    """group -> tools turned off under the current settings ({} outside co-pilot mode)."""
    if not settings.copilot_enabled(environ):
        return {}
    allowed = settings.copilot_allowed_groups(environ)
    return {
        group: list(tools)
        for group, tools in HUMAN_PLAY_GATES.items()
        if group not in allowed
    }


# ---------------------------------------------------------------------------
# The tools
# ---------------------------------------------------------------------------


async def _send(
    path: str, payload: dict[str, Any], done: Callable[[dict[str, Any]], str]
) -> str:
    try:
        return done(await client.call("POST", path, payload))
    except client.DaemonUnavailable:
        return client.not_running_message()
    except ValueError as e:
        return f"Not shown: {e}"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def narrate_status(state: dict[str, Any], withheld: dict[str, list[str]]) -> str:
    """The display state in a few lines a voice agent can take in."""
    conn = state.get("connection", {})
    lines: list[str] = []
    game, brief = state.get("game"), state.get("brief")
    if conn.get("state") != "connected":
        lines.append(f"Page is up, game not connected: {conn.get('detail', '')}")
    elif game and brief:
        era = f", {brief['era']}" if brief.get("era") else ""
        lines.append(f"{game['civ']}, turn {brief['turn']}{era}.")
    else:
        lines.append("Connected; the first brief is still being gathered.")
    if brief:
        for card in brief.get("cards", []):
            if card["status"] == "attention":
                items = "; ".join(i["text"] for i in card["items"][:4])
                more = len(card["items"]) - 4
                if more > 0:
                    items += f"; and {more} more"
                lines.append(f"{card['title']}: {items}")
            elif card["status"] == "unavailable":
                lines.append(f"{card['title']}: could not be read.")
    panels = state.get("panels", [])
    recs = state.get("recommendations", [])
    tiles = state.get("highlights", [])
    if panels:
        lines.append(
            "Panels: " + ", ".join(f"{p['name']} ({p['title']})" for p in panels)
        )
    for r in recs:
        lines.append(
            f"Pinned {r['id']}: {r['title']} ({_plural(r['turns_left'], 'turn')} left)"
        )
    if tiles:
        lines.append(
            "Highlighted: "
            + ", ".join(
                f"({t['x']},{t['y']})" + (f" {t['label']}" if t["label"] else "")
                for t in tiles[:8]
            )
            + (f" and {len(tiles) - 8} more" if len(tiles) > 8 else "")
        )
    if not (panels or recs or tiles):
        lines.append("Nothing of yours is on screen.")
    orders = state.get("orders")
    if orders:
        levels = ", ".join(f"{k} {v}" for k, v in orders["autonomy"].items())
        lines.append(f"Standing orders (not acted on yet): {levels}.")
    if withheld:
        names = ", ".join(t for tools in withheld.values() for t in tools)
        lines.append(f"Off while a person plays: {names}.")
    return "\n".join(lines)


async def copilot_status() -> str:
    """What the co-pilot page is showing right now.

    Call this first in a new session: the turn brief (what blocks the turn,
    idle cities, threats), plus any panels, highlighted tiles and pinned
    recommendations left on screen by an earlier session.
    """
    try:
        state = await client.call("GET", "/api/state")
    except client.DaemonUnavailable:
        return client.not_running_message()
    return narrate_status(state, withheld_tools())


async def copilot_show_panel(
    name: str, title: str, body: str = "", items: list[str] | None = None
) -> str:
    """Show a panel on the co-pilot page, or replace the one with this name.

    Use it for the thing you are talking about right now: a comparison, a
    short plan, the answer to a question.

    Args:
        name: Short handle, e.g. "advice" or "war-plan". Reuse it to update.
        title: Heading the player reads at a glance.
        body: A few sentences. Supports **bold**, `code` and "- " bullets.
        items: Optional short lines shown as a list (at most 12).
    """
    return await _send(
        "/api/panel",
        {"name": name, "title": title, "body": body, "items": items or []},
        lambda r: f"Showing panel '{r['panel']['name']}'.",
    )


async def copilot_highlight_tiles(
    tiles: list[dict[str, Any]], replace: bool = False
) -> str:
    """Mark tiles on the co-pilot page's mini-map.

    Args:
        tiles: [{"x": 61, "y": 34, "label": "Settle", "kind": "suggest"}].
            kind is "suggest", "warn", "danger" or "info"; label is optional
            and short.
        replace: True to drop every earlier highlight first.
    """
    return await _send(
        "/api/highlights",
        {"tiles": tiles, "replace": replace},
        lambda r: f"{_plural(len(r['highlights']), 'tile')} highlighted.",
    )


async def copilot_pin_recommendation(
    title: str,
    body: str = "",
    tiles: list[dict[str, Any]] | None = None,
    ttl_turns: int = 3,
) -> str:
    """Pin a recommendation that stays on the page for a few turns.

    Args:
        title: The advice in one line.
        body: Why, in a sentence or two.
        tiles: Optional tiles to mark with it, same shape as
            copilot_highlight_tiles.
        ttl_turns: Turns it stays up, counting this one (default 3).
    """
    return await _send(
        "/api/recommendations",
        {"title": title, "body": body, "tiles": tiles or [], "ttl_turns": ttl_turns},
        lambda r: (
            f"Pinned as {r['recommendation']['id']} for "
            f"{_plural(r['recommendation']['turns_left'], 'turn')}."
        ),
    )


async def copilot_clear(scope: str = "all") -> str:
    """Take your content off the co-pilot page.

    Args:
        scope: "all", "panels", "highlights", "recommendations",
            "panel:<name>" or "recommendation:<id>". The turn brief and the
            map are not yours to clear and stay.
    """

    def done(r: dict[str, Any]) -> str:
        gone = [_plural(n, kind.rstrip("s")) for kind, n in r["removed"].items() if n]
        return "Cleared " + ", ".join(gone) + "." if gone else "Nothing to clear."

    return await _send("/api/clear", {"scope": scope}, done)


async def copilot_set_autonomy(task: str, level: str) -> str:
    """Change one standing order for this game, when the player asks.

    Recorded and shown on the page. Nothing acts on it yet: there is no
    automation in this version, so do not tell the player it is running.

    Args:
        task: scouts, builders, trade_routes, production_queues, popups or
            end_turn.
        level: "off", "ask" (propose and wait) or "do_and_report".
    """
    return await _send(
        "/api/orders/autonomy",
        {"task": task, "level": level},
        lambda r: (
            f"Saved: {task} is now {r['orders']['autonomy'][task]}. "
            "Not acted on yet; automation is not built."
        ),
    )


READ_ONLY = ToolAnnotations(read_only_hint=True)
# These change a page beside the game, never the game.
DISPLAY_ONLY = ToolAnnotations(destructive_hint=False, idempotent_hint=True)

COPILOT_TOOLS: tuple[tuple[Callable[..., Awaitable[str]], ToolAnnotations], ...] = (
    (copilot_status, READ_ONLY),
    (copilot_show_panel, DISPLAY_ONLY),
    (copilot_highlight_tiles, DISPLAY_ONLY),
    (copilot_pin_recommendation, ToolAnnotations(destructive_hint=False)),
    (copilot_clear, DISPLAY_ONLY),
    (copilot_set_autonomy, DISPLAY_ONLY),
)


def _refuse(tool: Any, group: str) -> None:
    """Make a registered tool refuse, keeping its name and arguments.

    The tool's function is swapped for one that returns the refusal, so
    nothing the real tool does is reached: no game call, no logging, no
    diary entry, no telemetry.
    """
    message = refusal_message(tool.name, group)

    @functools.wraps(tool.fn)
    async def refused(*args: Any, **kwargs: Any) -> str:
        return message

    tool.fn = refused
    tool.is_async = True
    tool.description = (
        f"OFF while a person is playing "
        f"({settings.COPILOT_ALLOW_ENV}={group} allows it). "
        f"{tool.description or ''}"
    )


def configure(
    mcp: MCPServer, environ: Mapping[str, str] | None = None
) -> dict[str, list[str]]:
    """Apply co-pilot mode to ``mcp``. Returns the tools turned off, by group.

    Does nothing, and returns {}, unless CIV_MCP_COPILOT is set. A tool that
    is turned off stays listed and refuses when called; with its group in
    CIV_MCP_COPILOT_ALLOW it is left exactly as it was.
    """
    if not settings.copilot_enabled(environ):
        return {}
    withheld = withheld_tools(environ)
    for group, tools in withheld.items():
        for name in tools:
            tool = mcp._tool_manager.get_tool(name)
            if tool is not None:  # e.g. removed by another switch
                _refuse(tool, group)
    for fn, hints in COPILOT_TOOLS:
        mcp.add_tool(fn, annotations=hints)
    return withheld
