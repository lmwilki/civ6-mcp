# civ6-mcp Hotseat Bridge

A small UI mod that lets the civ6-mcp server talk to a **local hotseat**
game of Civilization VI.

The server normally reaches the game through the FireTuner debug port. The
game closes that port when a hotseat or multiplayer game loads, and there is
no setting that keeps it open. This mod is the other way in: the server
writes a command into a file in the mod's folder, the mod picks it up, runs
it in the game's UI Lua state, and prints the reply to `Lua.log`, which the
server reads.

**Status: prototype.** The transport, the tools and a full hotseat turn loop
(start turn, play, end turn, hand-off, for both human seats) were run in a
real hotseat game on 30 and 31 December 2026. See "Verified in a live game". What
has not been exercised is listed after it.

## Hotseat only

The bridge does nothing unless the session is a local hotseat game. When the
InGame UI loads, the mod asks the game:

- `GameConfiguration.IsHotseat()` must return `true`;
- `GameConfiguration.IsNetworkMultiplayer()` must return `false`;
- `IsInternetMultiplayer()`, `IsLanMultiplayer()` and `IsPlayByCloud()` must
  not return `true` (a build that lacks one of these three is fine).

`IsAnyMultiplayer()` is not used: it is `true` in hotseat too.

If a required check is missing, raises, or returns anything unexpected, that
counts as "not hotseat". When the bridge is off it registers no update
handler and never reads the command file. The check runs again before every
command. Either way the mod prints one line to `Lua.log`:

```
C6HotseatBridge: C6HB|0|S|on|1|raw-lua|0|local hotseat session
C6HotseatBridge: C6HB|0|S|off|1|raw-lua|0|not a hotseat session
```

The `.modinfo` cannot express this rule. Its only multiplayer flag,
`SupportsMultiplayer`, covers hotseat as well as network play, so it is 1
for the mod to load in hotseat at all. The run-time check is what keeps the
bridge out of network games.

The mod is UI only: no gameplay scripts, no database changes,
`AffectsSavedGames` is 0.

## Always pin the server to its seat

Hotseat has one "local player", and it changes at every hand-off. On a
seat's Start Turn screen, before anyone has clicked anything,
`Game.GetLocalPlayer()` is **already that seat**, and every query answers
with that seat's cities, units and map. An unpinned server therefore shows
an agent the human's position the moment the human's hand-off screen comes
up.

Set `CIV_MCP_BRIDGE_SEAT` to the agent's player id. The server then sends
that id with every command and the mod refuses to run one while any other
player is local. The tools answer `Waiting: it is seat N's turn at the
keyboard...` instead of data. Only two commands are ever sent unpinned, and
neither returns game state: the connection handshake and the `status`
command (who is local, the turn number, whether a hand-off screen is up).

The pin is read by `create_connection()` and by `ModBridgeConnection()`
constructed without a `seat` argument. `ModBridgeConnection(seat=None)` is
explicitly unpinned.

Hotseat passwords: the bridge reports whether the local seat has one
(yes/no, never the password) and will not press Start Turn for a seat that
does. It does not read, enter or bypass passwords.

## A hotseat turn, from the agent's side

The server registers two extra tools when `CIV_MCP_TRANSPORT=modbridge`:

- `hotseat_status`: who is at the keyboard, the game turn, whether a Start
  Turn screen is showing, whether that seat has a password. Works whoever's
  turn it is.
- `begin_hotseat_turn`: does what the Start Turn button does (the steps of
  `OnOk` in the game's `PlayerChange.lua`: resume effects, take back the
  seat's pause, `LuaEvents.PlayerChange_Close`, dequeue the popup), for the
  pinned seat only.

`end_turn` behaves differently on the bridge, because in hotseat the game
turn number only goes up after every human seat has played:

| Situation | What `end_turn` returns |
| --- | --- |
| Turn ended, next human seat is up | `HOTSEAT: turn N ended for seat S. Seat T (LEADER) is now at the keyboard; the game turn is still N until every human seat has played. Your tools are locked until your seat comes round: check with hotseat_status, then call begin_hotseat_turn.` |
| Turn ended, this was the last human seat, the AI players have moved | `HOTSEAT: turn N ended for seat S. The other players have moved and game turn N+1 has begun with seat T at the keyboard. ...` |
| Turn ended and the same seat is up again (no other living human) | `HOTSEAT: turn N ended for seat S. Turn N+1 has begun and it is your seat again: the Start Turn screen is up. Call begin_hotseat_turn.` |
| Another seat is at the keyboard | `Waiting: it is seat T's turn at the keyboard, not seat S's. Nothing was sent to the game. ...` |
| Own Start Turn screen still up | `Cannot end turn: seat S's Start Turn screen is still up ... Call begin_hotseat_turn first.` (or, with a password, that a person must type it) |
| The request did not take (turn still active after 8 s) | The usual blocker report, or `End turn requested (turn is still N) but seat S's turn is still active and no blocker was found...`. Never the single-player `HANG:` result, which would trigger kill-and-reload recovery. |
| AI proposal during the wait | The server reports the pending offer. Answer it and call `end_turn` again. The original request stays in flight. |
| Turn ended but no hand-off within 10 minutes | `End turn was accepted for seat S (turn N), but the game has not handed off to another seat after 600s...` |
| The game ended while the AI players moved | The usual `GAME OVER` text |

While it waits, the server reads `Lua.log` for the mod's turn-began line and
sends only an occasional `status` command; it does not poll the game in a
tight loop while AI players are moving.

After a hand-off the server does not read anything more from the game: the
diary row for the turn was written before the request, and the logger turn,
map capture and replay capture are left for the seat's next turn
(`begin_hotseat_turn` records the new turn and takes the replay capture).
The "what happened since your last turn" event list that single-player
`end_turn` returns is not produced in hotseat yet; use `get_notifications`
after `begin_hotseat_turn`.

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
- **`ALLOW_RAW_LUA = false` (experimental)** reads only data from
  `UI/c6hb_command.txt`. Set `DATA_PATH` in the core to that file's absolute
  path. This requires a host with `io.open`. The bridge stays off if the
  reader is unavailable. Only the Lua test host has been verified to
  provide it. The mod never includes the writable request file in this mode.
  Each record is `C6HB|id|seat|name|payload`. Seat is a number or `-`.
  Commands are `ping`, `status`, `begin_turn` and `echo`. Only echo accepts
  a payload (up to 200 bytes, hex encoded). Both modes use a named ping
  handshake. Raw mode requires a trusted local folder, since include runs
  before seat validation. Neither configuration is ready for publication.

Named commands work in both modes. The start line in `Lua.log` says which
mode the running mod is in (`raw-lua` or `allow-list`).

## Protocol

Raw mode uses `UI/c6hb_command.lua`, replaced in one step by the server (write a
temporary file, then rename over), so the mod never reads half a file.

```lua
C6HB_COMMAND = { id = "1a2b-18f3c0a1b2c-7", seat = 0, kind = "lua", code = "print(1)" }
C6HB_COMMAND = { id = "1a2b-18f3c0a1b2c-8", kind = "call", name = "status", args = { } }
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
a hotseat turn begins for a seat.

## Install by hand

1. Copy the whole `civ6-mcp-hotseat-bridge` folder into the game's user Mods
   folder. On Windows that is
   `Documents\My Games\Sid Meier's Civilization VI\Mods\`, giving
   `...\Mods\civ6-mcp-hotseat-bridge\Civ6McpHotseatBridge.modinfo`.
2. Start the game (it finds new mods only at launch). A newly installed mod
   is disabled: enable **civ6-mcp Hotseat Bridge** under Additional Content.
3. Start or load a hotseat game (Multiplayer > Hotseat).
4. Look in `Lua.log` (Windows:
   `%LOCALAPPDATA%\Firaxis Games\Sid Meier's Civilization VI\Logs\Lua.log`)
   for the `C6HB|0|S|on|...` line.

After changing the mod's files, copy them again and reload the game.
To remove it, disable the mod and delete the folder. It leaves nothing in
saved games.

## Point the server at it

| Variable | Meaning | Default |
| --- | --- | --- |
| `CIV_MCP_TRANSPORT` | `tuner` or `modbridge` | `tuner` (FireTuner, as before) |
| `CIV_MCP_BRIDGE_SEAT` | The player id this server plays. **Set it for any agent.** | not set (acts for whoever is local) |
| `CIV_MCP_MODS_DIR` | The game's user Mods folder (the one that contains `civ6-mcp-hotseat-bridge`) | Windows: `Documents\My Games\Sid Meier's Civilization VI\Mods` |
| `CIV_MCP_LUA_LOG` | Full path of `Lua.log` | Windows: `%LOCALAPPDATA%\Firaxis Games\Sid Meier's Civilization VI\Logs\Lua.log` |

The macOS and Linux defaults in `src/civ_mcp/mod_bridge.py` are best guesses
that nobody has checked; set both paths explicitly there.

## One Lua state: what that changes

Over FireTuner the server uses two Lua states: GameCore for most reads (and
a few writes that only work there) and InGame for commands. Through the
bridge there is only the mod's own UI context.

Queries that depended on GameCore-only functions, found by comparing every
Lua builder against the functions the game's own UI Lua calls, and what was
done about each. The fixes are feature tests inside the Lua, so the
FireTuner path runs exactly what it ran before.

| Query | GameCore-only function | In a UI context |
| --- | --- | --- |
| `get_tech_civics` | `Culture:GetTurnsLeftOnCurrentCivic()` (failed live) | Uses `GetTurnsToProgressCivic(civic)` when the first is missing |
| `skip_unit`, `skip_remaining_units`, and `end_turn`'s auto-skip of units with no moves | `UnitManager.FinishMoves(unit)` | Requests `UNITOPERATION_SKIP_TURN`; `ERR:CANNOT_SKIP` if the game refuses |
| `promote_unit` | `Experience:SetPromotion`, `ChangeStoredPromotions`, `Unit:SetDamage` | Requests `UnitCommandTypes.PROMOTE` as the promotion popup does and answers `PROMOTE_REQUESTED`; confirm with `get_unit_promotions`. The project's notes say this request can silently fail in InGame, which is why GameCore was used |
| `set_research` / `set_civic` fallback (`build_set_*_gamecore`), used only when the game ignored the normal request | `Techs:SetResearchingTech`, `Culture:SetProgressingCivic` | No equivalent: `ERR:UNSUPPORTED|The game did not accept ...` |
| `end_turn`'s clearing of stale promotion blockers | `Experience:GetStoredPromotions`, `ChangeStoredPromotions` | Already inside `pcall`; in a UI context nothing is cleared and the blocker is reported |
| `get_map_area`, `get_settle_advisor`, `get_global_settle_advisor` | `Plot:IsFreshWater`, `Plot:IsCoastalLand` appear only in gameplay scripts | `get_map_area` worked live, so they exist in UI contexts too; the global scan ran on turn 2. The local advisor still needs a settler test |
| `set_city_production` readback (`build_verify_production`) | `BuildQueue:CurrentlyBuilding()` (failed live; the result was still right) | Compares `GetCurrentProductionTypeHash()` with the expected item's hash |
| `check_game_over`, and so `end_turn` | none missing, but `Game.GetWinningTeam()` is `nil`, not -1, in a UI context while nobody has won, and the Lua compared it with 0 (failed live) | `nil` is treated as -1. This also applies to the InGame check over FireTuner, which hit the same error and fell through to "not over" |
| `check_game_over` GameCore fallback | none | The fallback builder is exported. On the bridge both attempts run in the same UI context. |
| Position, visibility and "did it take" re-reads after `move_unit`, `found_city`, `set_research`, `set_civic`, `set_city_production` | none | Same Lua, now run in the UI context one command (about 0.2 s) later; `move_unit`, `found_city`, `set_research` and `set_city_production` worked live |

Other consequences:

- **Code for another Lua state is refused.** `execute_in_state` raises
  instead of running in the bridge's context, where a popup's
  `ContextPtr:SetHide(true)` would hide the bridge itself and stop it. So
  `dismiss_popup` cannot close the popups that must be closed from their own
  state (tech or civic completed, natural wonder, wonder built, era
  screens, historic moments), nor the tutorial advisor. A person presses ESC.
  Popups it closes by name from InGame are unaffected.
- **Paths, not `Controls`.** Every `ContextPtr:LookUpControl` in the
  builders uses an absolute `/InGame/...` path and none uses `Controls.*`,
  so they do not depend on running inside InGame itself. `LuaEvents` are
  shared between UI contexts.
- **Game lifecycle tools** (launch, kill, load a save from the main menu,
  hang recovery) use the tuner port and process control. They do not work
  through the bridge; the mod only exists inside a loaded game.
- **One server at a time.** A second process writing the command file
  would overwrite the first one's command.
- **Speed.** About 0.2 s per command.

## Tests and the live audit

```
uv run --frozen pytest tests/test_mod_bridge.py tests/test_hotseat_bridge_lua.py tests/test_hotseat.py tests/test_ui_context_lua.py
```

- `test_hotseat_bridge_lua.py` runs the mod's real Lua under lupa (Lua 5.1)
  with the game stubbed.
- `test_mod_bridge.py` drives the Python transport against that same Lua in
  a thread, and against scripted replies for the cases the mod never
  produces (lost chunks, other ids, no end marker, a log that starts over).
- `test_hotseat.py` runs the real `end_turn` and the hotseat tools against
  the stub, whose model of hotseat is a seat order, a hand-off screen flag
  and a turn counter.
- `test_ui_context_lua.py` runs the GameCore-or-UI builders in a stub with
  and without the GameCore-only functions.

The stubs answer the way the game is believed to. For what the game really
does there is a script to run against a live hotseat game:

```
uv run python scripts/hotseat_bridge_audit.py --seat 0
```

It calls every read-only query the server has and prints one line each: OK
with timing, PART if a Lua error was swallowed on the way, FAIL with the Lua
error and the line of generated Lua it points at, SKIP if the game has
nothing to ask about. It changes nothing in the game. With `--actions`, on a
throwaway game only, it also starts the turn, founds a city, sets research
and production, moves, fortifies and skips units, ends the turn and presses
Start Turn for the next seat. Stop the MCP server before running it.

## Verified in a live game

30 December 2026, game build 1.0.12.74, Gathering Storm rules, two human
seats and AI players, over three sessions.

Transport and session check:

- The mod loads with `SupportsMultiplayer` 1 once enabled, and the context
  runs: `Lua.log` shows `InGame: Loading InGame UI - .../UI/C6HotseatBridge`
  and the `C6HotseatBridge: C6HB|0|S|on|1|raw-lua|0|local hotseat session`
  line, then `C6HB|0|T|0|1`.
- In a single-player save the line is `...|S|off|1|raw-lua|0|not a hotseat
  session` and the server's `connect()` fails with the "switched itself off"
  error. The tuner port is closed in hotseat, as expected.
- `include` re-reads the changed command file every time: many consecutive
  ids ran with no restart. A round trip takes about 170 to 250 ms.
- `loadstring` and the replaced `print` work. One printed line of 8,947
  characters came back intact. `error("boom")` came back as a `LuaError`.
- `GameConfiguration.IsHotseat()` is true; `IsAnyMultiplayer()` is also true.

Queries and actions:

- The read-only audit on seat 0's Start Turn screen: 34 queries ok, 1
  partial (`check_game_over`, fixed since), none failed, 8 skipped for lack
  of anything to ask about (no trader, no met civilization and so on).
  `get_tech_civics` answers.
- `found_city`, `set_research`, `list_city_production`,
  `set_city_production`, `move_unit`, `fortify_unit` and
  `skip_remaining_units` worked for both seats.

The turn loop:

- `status` on a Start Turn screen reads `screen: handoff, password: no,
  paused: yes, humans: 0,1`: the hand-off screen's controls resolve from the
  mod's context.
- `begin_turn` for seat 0 took about 0.4 s. For seat 1 the game was then
  seen live and unpaused on that player's turn, with the normal UI (Choose
  Research, Unit Needs Orders) taking input.
- `end_turn` for seat 0 returned in 3.4 s with `HOTSEAT: turn 1 ended for
  seat 0. Seat 1 (LEADER_JADWIGA) is now at the keyboard; the game turn is
  still 1...`, and the game was on seat 1's Start Turn screen, paused.
- `end_turn` for seat 1, the last human seat, returned in 4.8 s with
  `HOTSEAT: turn 1 ended for seat 1. The other players have moved and game
  turn 2 has begun with seat 0 (LEADER_SIMON_BOLIVAR) at the keyboard.`
- `begin_turn` on a turn already begun answers "Nothing to start".
- On a seat's hand-off screen `Game.GetLocalPlayer()` is already that seat
  and unpinned tools return its data. With the pin set to the other seat the
  mod refuses the command.

### Follow-up on 31 December 2026

Loaded the turn 2 hotseat autosave with Simón Bolívar and Jadwiga as human
players. The read audit on the first handoff screen passed 38 checks and
skipped five. Each seat's action audit passed 53 checks and skipped seven,
with no partial results or failures. The first move was blocked by water,
and the second player's warrior moved one tile.

- Both seats reported no winner without a Lua error and queued a Builder.
  On turn 3, production readback confirmed the Builder with five turns left
  and rejected a Scout as a mismatch.
- Seat 0 handed off to seat 1 in 3.4 seconds. A new seat 0 connection was
  refused an overview on seat 1's turn. Seat 1 handed back to seat 0 on
  turn 3 in 4.6 seconds, including the AI turns.
- This UI context has no `io` library. The data-only mode cannot run here.
  These results cover only the trusted, local raw Lua prototype.

## Not verified yet

Seen only in the easy case:

1. **A long AI phase.** The last human seat's `end_turn` was only tried on
   turns 1 and 2, where the AI players move in a few seconds. `end_turn` decides
   the request "did not take" if the seat's turn still reads as active 8
   seconds after it. If a late-game AI phase leaves the local seat's turn
   reading active for longer than that, `end_turn` will wrongly report "still
   active and no blocker was found" while the game is in fact moving on;
   `hotseat_status` would then show the truth. Not seen, not ruled out.

Not exercised at all:

2. `skip_unit` (no unit had moves left when it was tried) and so the
   `UNITOPERATION_SKIP_TURN` path for a single unit; `promote_unit` through
   the UI request, which may not apply the promotion.
3. **Hotseat passwords.** With a password on the agent's seat,
   `begin_hotseat_turn` must refuse and nothing the server does may get past
   the password screen. With a password on the human's seat, same.
4. **Popups during the agent's turn** (tech or civic completed, wonders, era
   screens) and whether the turn can go on without a key press.
5. **World Congress** in hotseat.
6. **LAN and internet sessions** report `off`.
7. **Loading a save mid-session:** the new Lua state prints a fresh start
   line, does not re-run the last command, and the server carries on or
   reconnects cleanly.
8. The game-over and "no hand-off in ten minutes" results of `end_turn`, and
   a game with a single living human seat.
9. An agent seat, pinned, cannot learn anything about the human seat from
    any tool while the human's hand-off screen or turn is up (the pin was
    seen refusing; a full pass over the tools has not been done).
10. macOS and Linux paths.
