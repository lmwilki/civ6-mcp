# civ6-mcp

An MCP server that lets LLM agents play full games of Civilization VI.

Connect any MCP-compatible client — Claude Code, Codex, Gemini CLI, or your own — to a running Civ 6 game. The agent reads game state, moves units, manages cities, conducts diplomacy, and ends turns, all through the game's own rule-enforcing APIs. No cheats, no vision model required.

<!-- TODO: Add screenshot or GIF of agent playing -->

## Capabilities

76 tools covering the full gameplay loop:

- **Units** — list, move, attack, fortify, found cities, build improvements, promote, upgrade
- **Cities** — inspect, set production, purchase units/buildings with gold, manage focus
- **Map** — explore terrain, resources, fog of war; get settle and district placement advice
- **Research** — browse tech and civic trees, set research targets
- **Diplomacy** — relationships, modifiers, delegations, embassies, alliances, peace deals
- **Trade** — propose and respond to deals, manage trade routes and destinations
- **Government** — swap policy cards, change governments, choose era dedications
- **Governors** — appoint, assign to cities, promote
- **Religion** — found pantheons and religions, select beliefs, track spread
- **Great People** — recruit, patronize, reject
- **World Congress** — vote on resolutions, manage diplomatic favor
- **Victory** — track progress across all victory conditions
- **Game lifecycle** — save, load, launch, restart, kill

Every turn, `end_turn` takes before/after snapshots and reports what happened: units damaged, cities grew, production completed, threats spotted near your cities.

## Quick start

### 1. Configure Civ 6

Enable the FireTuner debug interface and configure recommended settings:

| Setting | Value | Why |
|---------|-------|-----|
| **Tuner** | Enabled | Required — opens the TCP debug port the MCP server connects to. Disables achievements. |
| **Auto End Turn** | Disabled | The agent controls when turns end. Auto-end interferes with the blocker resolution flow. |
| **Windowed mode** | Recommended | Lets you watch the game while the agent plays. Required for OCR-based save loading. |

**Windows:** All three settings are available in the in-game Options menu. The Tuner setting appears as "Tuner (disables achievements)" under gameplay options.

**macOS:** The Tuner setting is not exposed in the menu. Edit `AppOptions.txt` directly and set `EnableTuner 1`:

```
~/Library/Application Support/Sid Meier's Civilization VI/Firaxis Games/Sid Meier's Civilization VI/AppOptions.txt
```

**Linux:** Same as macOS — edit `AppOptions.txt` directly and set `EnableTuner 1`:

```
~/.local/share/aspyr-media/Sid Meier's Civilization VI/AppOptions.txt
```

<details>
<summary><strong>Windows: additional setup</strong></summary>

**The Civ 6 SDK is optional.** Earlier versions of this guide said the tuner server ships with the SDK rather than the base game. A user has since reported a working connection on Windows/Steam build 1.0.12.68 with only the Tuner setting enabled and no SDK installed ([#20](https://github.com/lmwilki/civ6-mcp/issues/20)), so enabling the setting and restarting the game should be enough. This has not been checked on older builds — if the connection is refused with the setting enabled, installing the SDK is worth trying.

The SDK is only needed if you want Firaxis's own `FireTuner.exe` GUI. To install it:
1. In Steam, go to Library → filter by Tools
2. Find and install "Sid Meier's Civilization VI SDK"

**Important notes:**
- If you do install the SDK, keep `FireTuner.exe` (its GUI tool) closed while running civ6-mcp — the game only allows **one** tuner connection at a time
- Do **not** run from WSL — the network bridging between WSL2 and Windows is unreliable and the tuner server locks up after failed connections
- If the connection fails, **restart the game** — the tuner often hangs after a bad handshake and won't recover until the process is recycled
</details>

<details>
<summary><strong>Linux: additional notes</strong></summary>

- The **native Linux port** is required — the FireTuner debug interface is built into the native binary. Proton/Wine builds do not expose it.
- The game runs as a single `Civ6` process launched via Steam Linux Runtime (scout-on-soldier).
- GUI automation (OCR-based menu navigation) requires **X11**. On Wayland, the game typically runs under XWayland which should work, but a native X11 session is most reliable.
</details>

Restart Civ 6. The game will listen on TCP port 4318 for connections.

### 2. Install

```bash
git clone https://github.com/lmwilki/civ6-mcp.git
cd civ6-mcp
uv sync
```

For GUI automation features (screenshot, OCR-based menu navigation):

```bash
# macOS
uv pip install 'civ6-mcp[launcher-macos]'

# Windows (uses built-in Windows OCR — no external binaries needed)
uv pip install 'civ6-mcp[launcher-windows]'

# Linux (Ubuntu/Debian)
sudo apt install xdotool tesseract-ocr
uv pip install 'civ6-mcp[launcher-linux]'
```

### 3. Test the connection

With Civ 6 running and a game loaded:

```bash
uv run python scripts/test_connection.py
```

You should see a successful handshake, a list of Lua states (GameCore_Tuner, InGame, etc.), and the current turn number. If the script says no game is loaded, the connection works but the game is at the main menu — load a game and run it again.

### 4. Configure your MCP client

The server runs over stdio. Point your client at it:

<details>
<summary><strong>Claude Code</strong></summary>

The repo includes `.mcp.json` — detected automatically:

```bash
cd civ6-mcp
claude
```
</details>

<details>
<summary><strong>Claude Desktop</strong></summary>

Add to your config file:
- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "civ6": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/civ6-mcp", "civ-mcp"]
    }
  }
}
```
</details>

<details>
<summary><strong>Codex</strong></summary>

Add to `.codex/config.toml` in the project root:

```toml
[mcp_servers.civ6]
command = "uv"
args = ["run", "--directory", "/path/to/civ6-mcp", "civ-mcp"]
```
</details>

<details>
<summary><strong>Gemini CLI</strong></summary>

Add to `.gemini/settings.json` in the project root:

```json
{
  "mcpServers": {
    "civ6": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/civ6-mcp", "civ-mcp"]
    }
  }
}
```
</details>

<details>
<summary><strong>Other MCP clients</strong></summary>

The server speaks stdio JSON-RPC by default:

```bash
uv run civ-mcp
```

or streamable HTTP when `CIV_MCP_TRANSPORT=http` is set (see the next section).
</details>

<details>
<summary><strong>Several clients sharing one server (HTTP)</strong></summary>

Over stdio every client starts its own server process, and each one opens its own connection to the game's tuner port, which accepts only one. To share one server and one game connection between several clients (two Claude Code sessions, a script and an agent, ...), start the server yourself with the HTTP transport:

```bash
CIV_MCP_TRANSPORT=http uv run civ-mcp              # macOS / Linux
```

```powershell
$env:CIV_MCP_TRANSPORT = "http"; uv run civ-mcp     # Windows PowerShell
```

It logs the address it listens on, by default `http://127.0.0.1:8001/mcp`. Point each client at that URL instead of a command, for example in Claude Code:

```bash
claude mcp add --transport http civ6 http://127.0.0.1:8001/mcp
```

The clients share the game and act for the same player. The one connection sends their Lua commands one at a time, but tool calls from different clients can interleave, so let one client act at a time (for example, one plays while the others only read). Set the other variables from the table below in the environment of the `civ-mcp` process, since there is no client server entry to put them in.
</details>

### 5. Play

Load a game in Civ 6, connect your client, and try:

```
Play my Civ 6 game. Start by getting an overview, then check units and
cities, and play through the turn.
```

The agent will orient with `get_game_overview`, scan the map for threats, move units, set production and research, handle diplomacy, and end the turn.

### 6. Configuration

The server is configured through environment variables set in your MCP client's server entry. Anything that opens a network listener, kills the game process, or deletes files is off unless you ask for it.

| Variable | Default | Effect |
|----------|---------|--------|
| `CIV_MCP_ENABLE_WEB` | unset | Set to `1` to start the embedded read-only dashboard API (HTTP, `127.0.0.1:8000`). Unset, the server opens no listener. Nothing in this repository needs it. |
| `CIV_MCP_WEB_HOST` | `127.0.0.1` | Bind address for the dashboard API when it is enabled. The routes are unauthenticated — only set `0.0.0.0` on a network you trust. |
| `CIV_MCP_WEB_PORT` | `8000` | Port for the dashboard API when it is enabled. |
| `CIV_MCP_DISABLE_WEB` | unset | Set to `1` to keep the dashboard API off even when `CIV_MCP_ENABLE_WEB` is set. |
| `CIV_MCP_TRANSPORT` | `stdio` | Set to `http` to serve MCP over streamable HTTP instead of stdio, so several clients can share one server and one game connection (see *Several clients sharing one server* above). Any other value stops the server with an error. |
| `CIV_MCP_HTTP_HOST` | `127.0.0.1` | Bind address for the HTTP transport. The tools are unauthenticated and include `run_lua` and `kill_game`: anything other than loopback lets every machine that can reach the port drive the game, and the server logs a warning. On `127.0.0.1`, `localhost` or `::1` the SDK also rejects requests whose `Host` or `Origin` header is not local, so web pages cannot reach it. |
| `CIV_MCP_HTTP_PORT` | `8001` | Port for the HTTP transport (the dashboard API defaults to 8000). The server stops with an error if it is not a number from 1 to 65535. |
| `CIV_MCP_DISABLE_LUA` | unset | Set to remove the `run_lua` tool. |
| `CIV_MCP_AUTO_RECOVER` | unset | Set to `1` to let the server force-kill, relaunch and reload the game by itself: after 5 consecutive tool calls that cannot reach the game, and when `end_turn` detects a stuck AI turn. Unset, those cases return an explanation and leave the game alone; `restart_and_load` remains available as an explicit tool. The benchmark harness sets it. |
| `CIV_MCP_PRUNE_OLD_SAVES` | unset | `end_turn` writes a `0_MCP_NNNN` save each turn and keeps the newest eight. Unset, only saves written by the running server process are rotated; `0_MCP_*` saves from earlier sessions are left alone (delete them yourself when you no longer want them). Set to `1` to rotate across every `0_MCP_*` save in the save folder, and to delete them all when the server auto-boots a scenario (`CIV_MCP_SAVE_FILE`). The benchmark harness sets it. |
| `CIV_MCP_LINUX_SKIP_LUA_LOAD` | unset | Linux only. Set to `1` to make `load_game_save` skip the in-game Lua load and always use OCR menu navigation, as it did before. The benchmark harness sets it. |

Boolean switches treat `0`, `false`, `no`, `off` and empty as unset (except `CIV_MCP_DISABLE_LUA`, where any non-empty value counts).

The benchmark harness (`evals/civbench.py`) sets the opt-ins that unattended runs rely on. If you run unattended games through your own MCP client config instead, set `CIV_MCP_AUTO_RECOVER=1` and `CIV_MCP_PRUNE_OLD_SAVES=1` there.

## As a benchmark

Civilization VI is a compelling environment for evaluating LLM strategic reasoning. Games run 300+ turns with compounding decisions, incomplete information, and multiple competing objectives — a significant step up from single-turn or short-horizon tasks.

- **Multi-turn planning** — decisions compound over hundreds of turns with delayed payoffs
- **Incomplete information** — fog of war, hidden AI intentions, unexplored map
- **Resource management** — balancing gold, production, science, culture, faith, and military
- **Opponent modeling** — reading diplomatic signals, anticipating AI behavior
- **Strategic adaptation** — responding to threats, shifting priorities mid-game

The MCP interface provides a clean abstraction: the model receives narrated game state as text and responds with tool calls. All game rules are enforced by the engine. A companion web app lets you replay sessions turn by turn.

## How it works

```
Claude / Any MCP Client
    |  stdio (JSON-RPC)
    v
MCP Server (Python)    <- 70+ tools
    |
    |  Generates Lua code at runtime
    |  TCP :4318
    v
Civilization VI        <- Game is the TCP server
```

The server maintains a persistent TCP connection to Civ 6 via the FireTuner debug protocol. It generates Lua code, executes it inside the game's two Lua VMs (GameCore for reading state, InGame for issuing commands), parses the output, and returns narrated text to the LLM.

The repo includes an [AGENTS.md](AGENTS.md) playbook (symlinked as `CLAUDE.md` for Claude Code) with detailed instructions for agents: turn loop, combat, diplomacy, common pitfalls. See the [devlog](docs/devlog/) for the full development story, including reverse-engineering the FireTuner protocol and the many API quirks discovered along the way.

## Development

`uv sync` installs the dependency versions pinned in `uv.lock`, including the test tools. The unit tests do not need a running game:

```bash
uv run pytest
```

The scripts under `scripts/` named `test_*.py` are manual smoke tests that talk to a live game; pytest does not collect them.

## Requirements

- **macOS, Windows, or Linux** with Civilization VI (Steam version, Gathering Storm DLC)
- **Python 3.12+** with [uv](https://docs.astral.sh/uv/)
- An **MCP client** (Claude Code, Codex, Gemini CLI, or any MCP-compatible client)

## License

MIT
