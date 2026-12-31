# civ6-mcp

An MCP server that lets LLM agents play full games of Civilization VI.

Connect any MCP-compatible client — Claude Code, Codex, Gemini CLI, or your own — to a running Civ 6 game. The agent reads game state, moves units, manages cities, conducts diplomacy, and ends turns, all through the game's own rule-enforcing APIs. No cheats, no vision model required.

<!-- TODO: Add screenshot or GIF of agent playing -->

## Capabilities

79 tools covering the full gameplay loop:

- **Units** — list, move, attack, fortify, found cities, build improvements, promote, upgrade
- **Cities** — inspect, set production, purchase units/buildings with gold, manage focus
- **Map** — explore terrain, resources, fog of war; get settle and district placement advice
- **Map pins** — place, list and remove the game's own map pins to mark plans on the player's map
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

That is the native Linux port. If you run the Windows build under Proton, the file is inside the Proton prefix instead; see the Linux notes below.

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

- The tuner works with the **native Linux port**. The Windows build under Proton has also been reported to work (GE-Proton; stock Proton is untested, see [#50](https://github.com/lmwilki/civ6-mcp/issues/50)). Under Proton, `AppOptions.txt` is inside the Proton prefix, not the `aspyr-media` path above:
  ```
  ~/.local/share/Steam/steamapps/compatdata/289070/pfx/drive_c/users/steamuser/AppData/Local/Firaxis Games/Sid Meier's Civilization VI/AppOptions.txt
  ```
  Save loading and launch automation have only been tested with the native port.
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

The server speaks stdio JSON-RPC:

```bash
uv run civ-mcp
```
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
| `CIV_MCP_DISABLE_LUA` | unset | Set to remove the `run_lua` tool. |
| `CIV_MCP_REPLAY` | unset | Set to `1` to record a replay log (`replay_*.jsonl`): the whole map, every unit and every city each turn, as keyframes and deltas. See [docs/observability.md](docs/observability.md#replay-log). |
| `CIV_MCP_REPLAY_EVENTS` | unset | With `CIV_MCP_REPLAY`, set to `1` to also record what happened between turns (unit moves, combat, cities founded or captured) from in-game event hooks. |
| `CIV_MCP_BROKER` | on | Before connecting to the game, the server checks for a tuner broker (below) and uses it if one answers. Set to `0` to always connect to the game directly. |
| `CIV_MCP_BROKER_PORT` | `43180` | Port to look for the broker on. |
| `CIV_MCP_BROKER_SETTLE` | `30` | Seconds the broker leaves the game alone after taking its tuner connection. |
| `CIV_MCP_TUNER_HOST` / `CIV_MCP_TUNER_PORT` | `127.0.0.1` / unset | Pin the host and port to connect to, instead of "broker if running, else the game on 4318". |
| `CIV_MCP_COPILOT` | unset | Set to `1` when a person is playing and the agent advises (see [Co-pilot mode](#co-pilot-mode-you-play-the-agent-advises)). Adds the `copilot_*` tools, stops the server closing popups and moving the camera, and turns off the tools that would play for you. |
| `CIV_MCP_COPILOT_ALLOW` | unset | In co-pilot mode, a comma-separated list of turned-off tool groups to allow: `end_turn`, `popups`, `lifecycle`, `diplomacy`. |
| `CIV_MCP_COPILOT_HOST` / `CIV_MCP_COPILOT_PORT` | `127.0.0.1` / `43181` | Where the co-pilot daemon listens, and where the `copilot_*` tools look for it. |
| `CIV_MCP_COPILOT_SETTLE` | `30` | Seconds the game's tuner connection must have been up before the co-pilot daemon sends the game anything. The longer of this and the broker's applies. |
| `CIV_MCP_COPILOT_IMAGES` | unset | A folder with `leaders/` and `civs/` artwork for the co-pilot page. Unset, the daemon uses `web/public/images` of the checkout it runs from, and draws coloured discs when there is none. |
| `CIV_MCP_COPILOT_ALLOW_REMOTE` | unset | The co-pilot daemon refuses to listen on anything but loopback unless this is `1`. Its API has no authentication. |
| `CIV_MCP_AUTO_RECOVER` | unset | Set to `1` to let the server force-kill, relaunch and reload the game by itself: after 5 consecutive tool calls that cannot reach the game, and when `end_turn` detects a stuck AI turn. Unset, those cases return an explanation and leave the game alone; `restart_and_load` remains available as an explicit tool. The benchmark harness sets it. |
| `CIV_MCP_PRUNE_OLD_SAVES` | unset | `end_turn` writes a `0_MCP_NNNN` save each turn and keeps the newest eight. Unset, only saves written by the running server process are rotated; `0_MCP_*` saves from earlier sessions are left alone (delete them yourself when you no longer want them). Set to `1` to rotate across every `0_MCP_*` save in the save folder, and to delete them all when the server auto-boots a scenario (`CIV_MCP_SAVE_FILE`). The benchmark harness sets it. |
| `CIV_MCP_LINUX_SKIP_LUA_LOAD` | unset | Linux only. Set to `1` to make `load_game_save` skip the in-game Lua load and always use OCR menu navigation, as it did before. The benchmark harness sets it. |

Boolean switches treat `0`, `false`, `no`, `off` and empty as unset (except `CIV_MCP_DISABLE_LUA`, where any non-empty value counts).

The benchmark harness (`evals/civbench.py`) sets the opt-ins that unattended runs rely on. If you run unattended games through your own MCP client config instead, set `CIV_MCP_AUTO_RECOVER=1` and `CIV_MCP_PRUNE_OLD_SAVES=1` there.

### Sharing the tuner connection

The game accepts one tuner connection and stops listening while it is held, so normally only the MCP server can talk to it, and restarting the server drops the link. To share it, run the broker in a terminal and leave it running:

```
uv run civ-mcp-broker
```

It holds the game's connection (retaking it whenever the game restarts) and serves clients on `127.0.0.1:43180`. The MCP server and the scripts in `scripts/` find it on their own, so several of them can run at once and any of them can be restarted without touching the game. `uv run civ-mcp-broker --status` reports whether a broker is running, whether it has the game and for how long.

The broker can be started before or after the game. It takes the game's connection as soon as the port opens, and then sends the game nothing for 30 seconds (`--settle`, `CIV_MCP_BROKER_SETTLE`) to give the Lua contexts time to initialize. A client that asks during that time is told to try again shortly. While the game sits at the main menu the broker passes a handshake on at most once every 15 seconds and answers the rest from memory, however many clients ask. The broker listens on loopback only and has no authentication: anything that can reach the port can run Lua in the game, the same as the tuner port itself.

### Co-pilot mode: you play, the agent advises

An optional mode for playing Civ VI yourself with an agent beside you. A page on a second monitor shows a brief of each turn (what blocks ending it, idle cities, research about to finish, hostile units near your cities, unused trade routes, rivals close to winning) and a map of what you have explored. The agent, for example Claude Code with voice, puts its advice on that page as you talk: panels, marked tiles, and recommendations that stay pinned for a few turns.

Three things run, each in its own terminal, and stay running:

```
uv run civ-mcp-broker      # shares the game's one tuner connection
uv run civ-mcp-copilot     # the daemon; open http://127.0.0.1:43181/ on the side monitor
```

and your MCP client, with `CIV_MCP_COPILOT=1` in the server's `env`. Start the game whenever you like, before or after the other two: the page waits for it and picks up again after a restart. The daemon does not speak to a game that is still starting (it waits 30 seconds after the tuner port opens), so expect the page to say "Civilization VI is starting" for half a minute after launch.

The daemon only reads the game. It never commands a unit or city, dismisses a popup, ends a turn or moves the camera. It shows only what you have revealed or can see: the map leaves unexplored tiles blank, and threats are units in view.

With `CIV_MCP_COPILOT=1` the MCP server:

- adds `copilot_status`, `copilot_show_panel`, `copilot_highlight_tiles`, `copilot_pin_recommendation`, `copilot_clear` and `copilot_set_autonomy`;
- does not start the popup watcher (which closes popups after a second) or the camera controller;
- tells the agent, in the server's instructions, that a person is playing and it is there to advise;
- turns off these tools unless `CIV_MCP_COPILOT_ALLOW` names their group. They stay in the tool list; calling one does nothing to the game and returns a message saying why it is off and which setting allows it:

| Group | Tools |
|-------|-------|
| `end_turn` | `end_turn`, `skip_remaining_units` |
| `popups` | `dismiss_popup` |
| `lifecycle` | `load_save`, `load_game_save`, `load_save_from_menu`, `kill_game`, `launch_game`, `restart_and_load` |
| `diplomacy` | `respond_to_diplomacy`, `respond_to_trade` |

The other action tools (`unit_action`, `set_city_production` and so on) are still there, so the agent can do something when you ask it to. A few of them close a popup as a side effect; see [docs/copilot.md](docs/copilot.md).

The page shows leader portraits and civ symbols when the daemon runs from a checkout of this repository (it reads them from `web/public/images`) or when `CIV_MCP_COPILOT_IMAGES` points at a folder with `leaders/` and `civs/`. The artwork is not part of the Python package; without it the page draws coloured discs.

The strip at the foot of the page lists what the co-pilot may do on its own, per task. Those settings are saved per game in `~/.civ6-mcp/copilot_{civ}_{seed}.json` and nothing acts on them yet: automation is not built.

The daemon listens on `127.0.0.1:43181` and has no authentication, like the dashboard API and the broker: anything on your machine that can reach the port can change what the page shows. It cannot reach the game through it. The daemon will not listen on another address unless `CIV_MCP_COPILOT_ALLOW_REMOTE=1` is set. `uv run civ-mcp-copilot --help` lists its options; [docs/copilot.md](docs/copilot.md) describes how it works.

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

## Citation

If you use CivBench in your research, please cite our [paper](https://arxiv.org/abs/2609.02459).

```bibtex
@misc{andrews2026civbenchlonghorizonbenchmarktoolmediated,
      title={CivBench: A Long-Horizon Benchmark for Tool-Mediated Agents in Civilization VI}, 
      author={Austin Tudor David Andrews and Liam Wilkinson and Jamie Heagerty and Harry Coppock and Jakob Nicolaus Foerster and Rui Ponte Costa},
      year={2026},
      eprint={2609.02459},
      archivePrefix={arXiv},
      primaryClass={cs.AI},
      url={https://arxiv.org/abs/2609.02459}, 
}
```
## License

MIT
