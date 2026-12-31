# Co-pilot mode

Co-pilot mode is for a person playing Civilization VI themselves, with an agent advising. This page describes the first slice: what runs, who talks to whom, what the display holds, and what is not built yet. How to start it is in the [README](../README.md#co-pilot-mode-you-play-the-agent-advises).

## Processes

```
Civ VI :4318  <-- one connection -->  civ-mcp-broker :43180
                                          ^        ^
                                          |        |
              civ-mcp-copilot :43181 -----+        +----- MCP server (one per agent session)
                 ^            ^                              |
                 |            +---- copilot_* tools POST ----+
          the page (browser on the side monitor)
```

- **The game** accepts one tuner connection. **The broker** (`civ-mcp-broker`) holds it and shares it.
- **The daemon** (`civ-mcp-copilot`, `src/civ_mcp/copilot/daemon.py`) is one long-lived process. It reads the game through the broker, owns the display state, and serves the page and a small HTTP API on loopback.
- **Each agent session** starts its own MCP server process. With `CIV_MCP_COPILOT=1` that server has `copilot_*` tools, which are thin HTTP calls to the daemon. Because sessions come and go, nothing about the display lives in an MCP server; a new session calls `copilot_status` to see what is already on screen.
- **The page** is plain HTML, CSS and JavaScript shipped in the package (`src/civ_mcp/copilot/static/`). No build step and no requests to anywhere but the daemon: the package includes typefaces and icons. Portraits and symbols are optional local files (see "The page's design" below).

The daemon connects to the broker's port only. Without `--direct` it never opens the game's own port, so it cannot take the single connection away from everything else.

## Starting up, and a game that is starting

The broker, the daemon and the game can be started in any order.

Civ VI can crash if the tuner is spoken to while the game is still initialising. An earlier version of the daemon did exactly that: from the moment the tuner port opened it handshook with the game every five seconds (two requests, `APP:` and `LSQ:`, each time, and twice per attempt while no game was loaded), and the game died during "Setting up modding". It never sent a command before a game was loaded, and the hook install could not fire at the menu; the handshakes alone were enough.

Now nothing reaches a starting game:

1. **The daemon asks the broker, not the game.** While it has no game to read it sends the broker a status request every 3 seconds. The broker answers that itself. The status says whether the game is connected and for how long.
2. **A settle period.** Until the broker has held the game's connection for 30 seconds (`--settle`, `CIV_MCP_COPILOT_SETTLE`; the broker's own `--settle` applies too, and the longer wins) the daemon sends the game nothing. The page says "Civilization VI is starting".
3. **One handshake, then patience.** After that the daemon does one handshake to learn which Lua states exist. With no game loaded (the main menu, a loading screen) it repeats that at most every 15 seconds, on the same connection, and sends no commands.
4. **Commands only in a game.** When `GameCore_Tuner` and `InGame` appear it waits 5 more seconds, then starts reading. Hooks are installed only at this point.
5. **Backoff.** A failed attempt doubles the wait before the next: 5, 10, 20, 40, then 60 seconds.

The broker enforces the same thing for every client, so an MCP server or a script cannot do it either: for its settle period after taking the game's connection it hangs up on any request without passing it on, and while the game has no game loaded it passes a handshake on at most once every 15 seconds and answers the others from memory. Taking the connection itself, with nothing sent, is harmless and happens as soon as the port opens.

With `--direct` there is no broker to ask, so the daemon cannot tell a starting game from a running one. It still handshakes at most every 15 seconds and backs off, but start it only once the game is at the menu or in a game.

Automatic recovery also requires the lifecycle permission in co-pilot mode, even with `CIV_MCP_AUTO_RECOVER=1`.

## What happens each turn

1. **Tick**, every 2 seconds: one tiny GameCore read returning the turn number, the game's seed, whether it is the player's turn, and an event counter.
2. **New turn** (or a different game, or `POST /api/refresh`): a full gather, five short reads, then the map.
3. **Something changed during the turn** (the event counter moved): a light re-read of the two things a player changes while playing, the empire query and the blockers. At most once every 1.5 seconds. The other cards and the map are per turn.
4. **Other players moving**: nothing is gathered. Notifications pour in during the AI turns and none of them is the player's to act on.

The event counter comes from handlers the daemon registers in the game's UI Lua state for `LocalPlayerTurnBegin`, `LocalPlayerTurnEnd`, `EndTurnBlockingChanged`, `NotificationAdded`, `NotificationDismissed`, `CityProductionChanged`, `ResearchChanged` and `CivicChanged`. Each handler adds one to a number in `ExposedMembers.CivMcpCopilot`, which the GameCore tick can read. Installing is idempotent, and the tick notices when a restarted game has dropped the table and the daemon installs again. As a backstop the light re-read also runs every 30 seconds, or every 10 with `--no-hooks`, which registers nothing.

| Read | Lua state | Source | Feeds |
|------|-----------|--------|-------|
| tick | GameCore | `copilot/queries.py` | when to gather |
| empire | InGame | `copilot/queries.py` | header, city production, research |
| blockers | InGame | `turn_checks.read_end_turn_blockers` | "Before you can end the turn" |
| threats | GameCore | `lua/units.py` `build_threat_scan_query` | hostile units near your cities |
| empire warnings | InGame | `turn_checks.empire_warning_findings` | trade routes, empire warnings, empire at a glance |
| victory proximity | InGame | `turn_checks.victory_proximity_findings` | victory watch |
| map | GameCore | `copilot/queries.py` | the mini-map |

Each read is timed and the timings are in the brief (`brief.timings`) and the daemon's log. Against a late-game standard-size map each took about a third of a second, most of which is the round trip.

`turn_checks.py` holds the three checks that used to be reachable only by calling `end_turn`. Each returns structured findings (`Finding`: a kind, a priority and the facts). `agent_message` words a finding the way `end_turn` has always reported it to agents, unchanged; the co-pilot words the same facts for a player in `brief.player_message`: sentence case, no capitals for emphasis, no exclamation marks, and the obvious next step where there is one.

## The display state

One object in the daemon (`copilot/state.py`). `GET /api/state` and every `state` event on `GET /api/events` carry all of it except the map, which is fetched from `GET /api/map` when `map_rev` changes.

```
seq               bumps on every change
connection        {state: connected | waiting | no_game, detail, via_broker}
game              {civ, leader, civ_type, seed, game_id}
turn
brief             {turn, era, civ, leader, turn_active, cards[], threats[], cities[],
                   glance, timings[], gathered_at}
  cities[]        {name, x, y, population, capital, producing, turns_left},
                  capital first, then largest first
  glance          {science, culture, gold, gold_per_turn, faith, favor,
                   favor_per_turn, cities, population, score} | null
                  read from the same overview call as the empire warnings
  cards[]         {id, title, status, summary, items[{text, detail, tone, icon, x, y}], note}
                  icon names what a row is about (production, science, culture,
                  military, trade, loyalty, diplomacy, victory) so the page can
                  draw the matching glyph
                  ids, in display order: blockers, threats, cities, research,
                  trade, empire, victory
                  status: attention | quiet | unavailable | stub
map_rev
panels[]          {name, title, body, items[], turn}                 written by the agent
highlights[]      {x, y, label, kind}                                written by the agent
recommendations[] {id, title, body, tiles[], created_turn, ttl_turns, turns_left}
orders            the standing orders, plus automation_active: false
fog               "player_view"
```

Written by the daemon: connection, game, turn, brief, map, orders. Written by the agent through the API: panels, highlights, recommendations. `copilot_clear` only removes the agent's content. A recommendation is dropped when its turns run out. Loading a different game clears the agent's content; the same game restarted keeps it. Agent content is in memory only and is lost when the daemon restarts.

Map coordinates increase east and south, with row zero at the top. The military comparison runs every five turns.

The page shows cards that need attention in rank order, blockers first, and folds the quiet ones into one table. The agent's panel body is a small subset of Markdown (paragraphs, `- ` lists, `**bold**`, `` `code` ``) built as DOM nodes, never as HTML.

## The page's design

The page uses the website's design system (`web/src/app/globals.css`, dark theme) and is denser because it is read at a glance from about a metre.

- **Type.** The site's four faces, self-hosted as WOFF2 with metric-matched system fallbacks: Lora for headings, Albert Sans for text, Geist Mono for aligned numbers only, Cinzel for the wordmark. Five size roles a step of about 1.2 apart (`--t-meta`, `--t-body`, `--t-title`, `--t-section`, `--t-display`) and nothing outside them. The root size is fixed per screen class (16px, 21px from 2200px wide, 15px below 1500px), not fluid.
- **Imagery.** The player's leader portrait and civ symbol in the header, civ symbols in the map legend, and lucide line icons in Civ VI yield hues on every card, row and standing order, drawn as the site's `CivIcon` draws them. The portraits and symbols are the game's artwork and are not in the package: the daemon serves them at `/static/images/{leaders,civs}/<name>` from `web/public/images` of the checkout it runs from, or from `CIV_MCP_COPILOT_IMAGES`, and only for file names listed in `civs.json`. Without them the page draws the site's coloured discs.
- **Layout.** At 1920×1080 a brief with all seven cards needing attention fits without scrolling. Under the brief, "Empire at a glance" shows the turn's totals and your cities in whatever room is left: it drops city rows, then the table, then itself before the brief is squeezed. The map takes whatever height the agent's advice leaves; advice stays under the map because its marked tiles are on it.
- **Map.** Your own cities are named, capital first and then by size, skipping a name that would overlap one already placed; the co-pilot's marks always keep their labels. Hover or tap any city for its name, owner and size.
- **Motion.** The live dot pulses and a card whose content changed is tinted briefly. Both stop under `prefers-reduced-motion`.

`scripts/build_copilot_assets.py` regenerates `civs.json` and `icons.js` from the website's registry and its installed `lucide-react`. Licences are listed in `src/civ_mcp/copilot/static/NOTICE.md`. The fonts and icons add about 0.2 MB to the wheel.

## HTTP API

| | |
|---|---|
| `GET /` | the page (`/?once` draws the current state once and holds no stream open) |
| `GET /api/health` | `{ok, service, version, artwork}` |
| `GET /static/images/{kind}/{name}` | a leader portrait or civ symbol, if the artwork is available |
| `GET /api/state` | the display state |
| `GET /api/map` | `{map_rev, map}` |
| `GET /api/events` | Server-Sent Events: a `state` event now and after every change |
| `POST /api/panel` | `{name, title, body, items}` |
| `POST /api/highlights` | `{tiles: [{x, y, label, kind}], replace}` |
| `POST /api/recommendations` | `{title, body, tiles, ttl_turns}` |
| `POST /api/clear` | `{scope}`: `all`, `panels`, `highlights`, `recommendations`, `panel:<name>`, `recommendation:<id>` |
| `POST /api/orders/autonomy` | `{task, level}` |
| `POST /api/refresh` | gather a full brief now |

No authentication. The listener is loopback unless `CIV_MCP_COPILOT_ALLOW_REMOTE=1`. Requests whose `Host` is not a loopback name are refused, and so are POSTs that are not `application/json` or that carry another site's `Origin`, so a web page open in the same browser cannot post to it.

## Read-only

In this slice the daemon does not act on the game. It sends no unit or city command, dismisses nothing, does not end the turn, and makes no `UI.*` call. It does not start `PopupWatcher` or `CameraController`. Two tests hold it to that: one over the Lua it builds itself, one over every string it sends in a simulated session.

One thing it does is not a pure read: registering the event counters described above. They change nothing the player can see. `--no-hooks` turns them off.

The existing `build_cities_query` is not used, because it removes a ghost entry from a build queue as it reads.

## Fog of war

The rule: the co-pilot shows what the local player has revealed or can currently see, and nothing else.

- **Map**: an unrevealed tile is blank and has no owner. A revealed tile shows terrain and current owner, as the in-game mini-map does, dimmed when out of sight. Land owned by a player who has not been met is drawn as "someone's". Foreign cities are listed only on revealed tiles and only for met players. This is what the game itself shows, checked against its UI code and a live game; see "What the game shows in fog" below.
- **Threats**: units on tiles in view right now, belonging to barbarians or a player you are at war with, within 5 tiles of one of your cities.
- **Victory watch and empire warnings**: met players only.

The switch for a later full-knowledge mode is `civ_mcp/copilot/fog.py`: `FULL_KNOWLEDGE = False`. Nothing sets it and there is no environment variable for it. Today only the map query honours it.

### What the game shows in fog

The map follows the game's own UI rather than a guess at it.

- **Cities.** `CityBannerManager.lua` (`DLC/Expansion2/UI/CityBanners/`, and the base game's copy) has `OnRefreshBannerPositions`, which walks every city of every player and shows its banner when the plot is visible or merely revealed. `OnPlayerTurnActivated` calls it at the start of each of the local player's turns. So a city founded in the fog on land you explored earlier has its banner by your next turn, and the map, which is read at the start of your turn, lists the same cities. On the live game (turn 203) the game's banner manager was showing 33 foreign banners, 5 on plots in view and 28 on revealed plots out of sight, none hidden on a revealed plot; the map query listed the same 33. Showing only cities in view would have drawn 5.
- **Borders.** The game's mini-map tooltip (`MinimapPanel.lua`, `ShowMinimapTooltips`) and plot tooltip (`PlotToolTip.lua`) read `plot:GetOwner()`, the current owner, for any revealed plot, and the tooltip names the owning city. The map does the same.
- **No "last seen" state.** The visibility object offers `IsVisible`, `IsRevealed` and `GetState` per plot. Nothing in the game's Lua reads a remembered owner or a "city was seen" flag, so there is nothing stricter to query.

The map is stricter than the game in one way: it names a foreign city or owner only for players you have met.

Not checked on a live game: a city actually being founded in the fog and its banner appearing next turn. That part rests on the UI code above.

The existing advisors are not shown on the page, because some of them read past the fog:

- Settle scoring (`lua/map.py`, `_SETTLE_PREAMBLE` and the loyalty block of `_SETTLE_SCORE_BODY`) uses every player's cities, met or not, for the distance rule and loyalty pressure.
- `build_district_advisor_query`, `build_wonder_advisor_query` (`lua/map.py`) and `build_builder_tasks_query` (`lua/units.py`) read plots without checking they are revealed.
- `build_victory_proximity_query` (`lua/victory.py`) counts unmet players in the religious-majority total. The page does show this one; what leaks is how many civilizations follow a religion, not who they are.

## Tools that act for the player

With `CIV_MCP_COPILOT=1` the tools in `copilot/tools.py` `HUMAN_PLAY_GATES` stay listed but are turned off unless `CIV_MCP_COPILOT_ALLOW` lists their group. A call to one returns a short message, for example:

> end_turn is off: a person is playing this game and it would end the turn or use up units' moves for them. Nothing was done. To allow it, set CIV_MCP_COPILOT_ALLOW=end_turn in the MCP server's environment and restart the server.

The gate swaps the tool's function for the refusal, from the one table, so none of the real tool runs: no game call, no tool log, no diary entry, no telemetry. The tool keeps its name and arguments, and its description starts with "OFF while a person is playing". With the group allowed the tool is left exactly as it is in normal mode.

The server's instructions change too: they tell the agent that a person is playing, that it advises and drives the side display, which tools are off and how each group is allowed, and not to use `run_lua` to do what a tool that is off would have done. `run_lua` itself is unchanged and keeps its own switch, so that last part is an instruction, not an enforcement.

The server also does not start the popup watcher or camera controller.

Left as they are, and worth knowing about:

- `move`, `attack` and `found_city` through `unit_action` close a popup as a side effect (`game_state.py`).
- `get_map_area`, `unit_action`, city attacks, spy actions and `purchase_tile` queue a camera move. With the camera controller not started the queue is never played, so the camera stays put.
- `queue_wc_votes` registers a handler that votes when the World Congress opens.

## Standing orders

`~/.civ6-mcp/copilot_{civ}_{seed}.json`, named like the telemetry files for the same game (`copilot/orders.py`):

```json
{
  "version": 1,
  "game": {"civ": "netherlands", "seed": 1793322117},
  "autonomy": {
    "scouts": "do_and_report",
    "builders": "do_and_report",
    "trade_routes": "do_and_report",
    "production_queues": "ask",
    "popups": "off",
    "end_turn": "off"
  },
  "never_touch": {"units": [], "cities": []},
  "plans": []
}
```

Levels are `off`, `ask` (propose and wait for a yes) and `do_and_report`. The file is written the first time a level is changed; until then the defaults above apply. Unknown tasks and levels in a hand-edited file are ignored.

Nothing reads these to act. The page says so.

## Not built yet

- **Automation**: no executor for scouts, builders, trade routes or production. The standing orders are stored and shown only.
- **Trade routes about to finish**: the card reports unused capacity only.
- **Strategic resources at their cap**: that warning needs stockpiles, which the brief does not read.
- **World Congress**: a pending vote appears only if the game raises it as an end-turn blocker.
- **`never_touch` and `plans`**: in the file schema, with no tool or page for editing them.
- **Persistence**: panels, highlights and pins do not survive a daemon restart.
- **Map detail**: terrain, borders and cities. No features, resources, districts or own units.
- **Strategic stockpiles** in the glance block: the overview read does not include them.
- **Hotkeys, an in-game mod, multiplayer**: out of scope for this slice.
