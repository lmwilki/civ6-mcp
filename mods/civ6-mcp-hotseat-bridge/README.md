# civ6-mcp Hotseat Bridge

A small UI mod that lets the civ6-mcp server talk to a **local hotseat**
game of Civilization VI.

The server normally reaches the game through the FireTuner debug port. The
game closes that port when a hotseat or multiplayer game loads, and there is
no setting that keeps it open. This mod is the other way in: the server
writes a command into a file in the mod's folder, the mod picks it up, runs
it in the game's UI Lua state, and prints the reply to `Lua.log`, which the
server reads.

**Status: prototype. It has not been run in the game yet.** The Python side
and the mod's own logic are tested offline (see "What is tested"); everything
that depends on how the game behaves is on the checklist at the end.

## Hotseat only

The bridge does nothing unless the session is a local hotseat game. When the
InGame UI loads, the mod asks the game:

- `GameConfiguration.IsHotseat()` must return `true`;
- `GameConfiguration.IsNetworkMultiplayer()` must return `false`;
- `IsInternetMultiplayer()`, `IsLanMultiplayer()` and `IsPlayByCloud()` must
  not return `true` (a build that lacks one of these three is fine).

If a required check is missing, raises, or returns anything unexpected, that
counts as "not hotseat". When the bridge is off it registers no update
handler and never reads the command file. The check runs again before every
command. Either way the mod prints one line to `Lua.log`:

```
C6HotseatBridge: C6HB|0|S|on|1|raw-lua|0|local hotseat session
C6HotseatBridge: C6HB|0|S|off|1|raw-lua|0|not a hotseat session
```

The `.modinfo` cannot express this rule. Its only multiplayer flag,
`SupportsMultiplayer`, is believed to cover hotseat as well as network play,
so it is left at 1 for the mod to load in hotseat at all. The run-time check
is what keeps the bridge out of network games.

The mod is UI only: no gameplay scripts, no database changes,
`AffectsSavedGames` is 0. It does not read or bypass hotseat passwords.

## Command surface: which mode this prototype uses

There is one executor function in `UI/C6HotseatBridgeCore.lua` (`execute`),
and a switch at the top of the file, `ALLOW_RAW_LUA`.

- **`ALLOW_RAW_LUA = true`: what this prototype ships.** A command of kind
  `lua` is compiled with `loadstring` and run. The existing server works by
  sending Lua source for every tool, so this is what makes the existing
  tools work without rewriting them. It also means the mod will run any Lua
  that any program on the PC writes into the mod's folder. That is
  acceptable for a mod installed by hand by the person running the server;
  it is **not** something to publish on the Steam Workshop.
- **`ALLOW_RAW_LUA = false`: allow-list mode.** Kind `lua` is refused with an
  error reply. Only kind `call` works: a name looked up in the `COMMANDS`
  table plus a list of plain arguments (strings, numbers, booleans). Nothing
  from the command file is compiled. Each command checks its own arguments.
  Three commands exist today as a sketch: `ping`, `seat` and `echo`. A
  publishable mod needs one entry per thing the server may do (read units,
  move a unit, set production, end turn and so on), and the server's Lua
  builders moved into the mod to match. `ModBridgeConnection.call(name,
  *args)` is the Python side of it.

Named commands work in both modes. The start line in `Lua.log` says which
mode the running mod is in (`raw-lua` or `allow-list`).

## Protocol

Request: `UI/c6hb_command.lua`, replaced in one step by the server (write a
temporary file, then rename over), so the mod never reads half a file.

```lua
C6HB_COMMAND = { id = "1a2b-18f3c0a1b2c-7", kind = "lua", code = "print(1)" }
C6HB_COMMAND = { id = "1a2b-18f3c0a1b2c-8", seat = 2, kind = "call", name = "echo", args = { "hi" } }
```

`id` is letters, digits, `_` and `-`, at most 64 characters. The mod re-reads
the file every 0.2 s and runs a command only if it has not seen its id (it
remembers the last 256, and counts the one already in the file when a game
loads as seen). `seat`, when given, makes the mod refuse the command unless
that player is the local player.

Reply, in `Lua.log`:

```
C6HB|<id>|B|<protocol>                          picked up
C6HB|<id>|P|<n>|<text>                          chunk n: part of a line, more follows
C6HB|<id>|O|<n>|<text>                          chunk n: a line of output, or its end
C6HB|<id>|E|<n>|<text>                          chunk n: the command failed, and why
C6HB|<id>|X|<chunks>|<ok|error>|<seat>|<turn>   end
```

Chunks are numbered from 1 and hold at most 1200 bytes of text (the game
cuts printed lines near 2000). The end line says how many chunks there were;
the server raises an error if any is missing instead of returning a short
answer. Compile and run-time errors come back as an `E` chunk and status
`error`. `<seat>` is `Game.GetLocalPlayer()` and `<turn>` the game turn when
the command finished. The mod also prints `C6HB|0|T|<seat>|<turn>` each time
a hotseat turn begins.

## Install by hand

1. Copy the whole `civ6-mcp-hotseat-bridge` folder into the game's user Mods
   folder. On Windows that is
   `Documents\My Games\Sid Meier's Civilization VI\Mods\`, giving
   `...\Mods\civ6-mcp-hotseat-bridge\Civ6McpHotseatBridge.modinfo`.
2. Start the game (it finds new mods only at launch). Under Additional
   Content, enable **civ6-mcp Hotseat Bridge**.
3. Start or load a hotseat game (Multiplayer > Hotseat).
4. Look in `Lua.log` (Windows:
   `%LOCALAPPDATA%\Firaxis Games\Sid Meier's Civilization VI\Logs\Lua.log`)
   for the `C6HB|0|S|on|...` line.

To remove it, disable the mod and delete the folder. It leaves nothing in
saved games.

## Point the server at it

Environment variables for the civ6-mcp server:

| Variable | Meaning | Default |
| --- | --- | --- |
| `CIV_MCP_TRANSPORT` | `tuner` or `modbridge` | `tuner` (FireTuner, as before) |
| `CIV_MCP_MODS_DIR` | The game's user Mods folder (the one that contains `civ6-mcp-hotseat-bridge`) | Windows: `Documents\My Games\Sid Meier's Civilization VI\Mods` |
| `CIV_MCP_LUA_LOG` | Full path of `Lua.log` | Windows: `%LOCALAPPDATA%\Firaxis Games\Sid Meier's Civilization VI\Logs\Lua.log` |
| `CIV_MCP_BRIDGE_SEAT` | Optional player id. Every command is sent with it and the mod refuses to run one while another player is at the keyboard | not set |

The macOS and Linux defaults in `src/civ_mcp/mod_bridge.py` are best guesses
that nobody has checked; set both paths explicitly there.

## Known limits

- **UI context only.** There is no GameCore Lua state to send to. The
  server's `execute_read` calls (which use GameCore over FireTuner) run in
  the mod's UI context instead. Queries that depend on GameCore behaviour are
  expected to fail or to answer differently. Ones noticed while reading the
  code, none rewritten: `build_skip_unit` and `build_skip_remaining_units`
  (`UnitManager.FinishMoves`), `build_set_research_gamecore` and
  `build_set_civic_gamecore` (the GameCore fallback setters),
  `build_gameover_check_gamecore`, and the turn-advance, threat-scan and fog
  polls in `end_turn.py`. The other `execute_read` users in `game_state.py`
  (tech/civics, strategic map, settle advisor, promotions, units) may work
  but have not been tried.
- **A mod context is not InGame.** Over FireTuner, write commands run in the
  game's own `InGame` state. Here they run in this mod's context, a child of
  InGame. Game APIs (`UnitManager`, `CityManager`, `UI`, `Players`) should
  be the same; control lookups and anything that relies on InGame's own
  Lua globals may not be.
- **Popups.** The fork that pioneered this approach reports that some popups
  (tech or civic completed, wonders, era screens) cannot be closed from a
  mod context and need an ESC key press sent to the game window. Nothing
  here sends keys.
- **Hand-off.** After End Turn the game shows the next player's
  "Start Turn" screen and the local player is already that next player. The
  bridge reports the seat with every reply and can be pinned to one seat
  (`CIV_MCP_BRIDGE_SEAT`), but the server's `end_turn` tool knows nothing
  about the hand-off screen yet.
- **World Congress**, and a turn where the AI players move before the next
  human, are untested.
- **Game lifecycle tools** (launch, kill, load a save from the main menu)
  use the tuner port and process control. They do not work through the
  bridge; the mod only exists inside a loaded game.
- **One server at a time.** A second process writing the command file
  would overwrite the first one's command.
- **Speed.** One command takes up to 0.2 s to be picked up, plus however
  long the game takes to flush `Lua.log`.

## What is tested, and how

`uv run --frozen pytest tests/test_mod_bridge.py tests/test_hotseat_bridge_lua.py`

- `tests/test_hotseat_bridge_lua.py` runs the mod's real Lua under lupa
  (Lua 5.1) with the game stubbed: `include`, `print`, `GameConfiguration`,
  `Game`, `Players`, `ContextPtr`, `Events`. It covers the hotseat-only rule,
  once-per-id execution, framing, chunking, errors, the seat guard and
  allow-list mode.
- `tests/test_mod_bridge.py` drives the Python transport against that same
  Lua in a thread, and against scripted replies for the cases the mod never
  produces (lost chunks, other ids, no end marker, a log that starts over).

The stubs answer the way the game is believed to. Nothing in these tests
shows that the game does.

## Must verify in a live hotseat game

In this order; each step depends on the ones before it.

1. **The mod loads.** It appears under Additional Content, can be enabled,
   and stays enabled in a hotseat game. (`SupportsMultiplayer` 1 is assumed
   to be what hotseat needs.)
2. **The context runs.** `Lua.log` gets a `C6HotseatBridge: C6HB|0|S|...`
   line when a game loads, with that context name as the prefix.
3. **The hotseat check API.** In a hotseat game the line says `on`. In a
   single-player game, and in a LAN or internet game, it says `off` with a
   sensible reason. This confirms the names `GameConfiguration.IsHotseat`
   and `IsNetworkMultiplayer` and what they return.
4. **Update ticks.** `ContextPtr:SetHide(false)` plus `SetUpdate` gives the
   context ticks, with nothing drawn and no input swallowed. Check the game
   still takes clicks and key presses normally.
5. **`include` re-reads a changed file** in the current build. Edit
   `c6hb_command.lua` in the installed folder by hand to
   `C6HB_COMMAND = { id = "t1", kind = "call", name = "ping" }` and look for
   `C6HB|t1|O|1|pong` in `Lua.log`. Change the id to `t2`: it must answer
   again without restarting the game. Also check the game does not spam the
   log with an include message 5 times a second.
6. **`Lua.log` flushes promptly.** Time from saving the file to the reply
   line being readable. If it is buffered for seconds, the transport needs
   another reply channel.
7. **`loadstring` exists** in the UI state and the replaced `print` is
   picked up by the command's code: send
   `{ id = "t3", kind = "lua", code = "print(Game.GetLocalPlayer())" }`.
8. **The server connects.** With `CIV_MCP_TRANSPORT=modbridge`, a read tool
   such as `get_game_overview` returns. Then go through the read tools and
   note which fail (see "UI context only").
9. **Long replies.** A tool with a large reply (`get_map_area` with a big
   radius) comes back complete, with no truncation error.
10. **Actions from the UI context.** Move a unit, fortify, found a city, set
    city production, set research, send a diplomatic action, each for the
    player at the keyboard. Confirm each takes effect in the game.
11. **End turn and the hand-off.** End the turn through the server. Note what
    the game shows, what `Game.GetLocalPlayer()` reports before and after
    "Start Turn" is pressed, and whether the `C6HB|0|T|...` line appears at
    the right moment.
12. **An agent seat cannot read the human seat's view.** While the *human's*
    hand-off screen or turn is up, call the read tools and check what comes
    back: with `CIV_MCP_BRIDGE_SEAT` set to the agent's player id every
    command must be refused; without it, record exactly what the tools
    reveal (they answer for whoever is the local player). Check the reverse
    too: on the agent's turn, the tools show only what that player can see.
13. **Hotseat passwords.** With a password on the human seat, confirm that
    nothing the server does gets past the password screen.
14. **Popups** that block the agent's turn, and whether they can be closed
    without a key press.
15. **Reload.** Load another save while the server is running: the new Lua
    state must print a fresh start line, must not re-run the last command,
    and the server must carry on (or reconnect cleanly).
