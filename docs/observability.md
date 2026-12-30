# Observability: Diary, Logging, and Spatial Tracking

The MCP server records three parallel data streams during gameplay, all written to `~/.civ6-mcp/` as JSONL (one JSON object per line). Together they capture *what the game looked like*, *what the agent did*, and *where the agent looked*.

```
~/.civ6-mcp/
  diary_korea_-879712000.jsonl           # per-turn game state + agent reflections
  diary_korea_-879712000_cities.jsonl    # per-turn per-city detail
  log_korea_-879712000.jsonl             # every tool call with timing and results
  spatial_korea_-879712000.jsonl         # tile-level attention tracking
  replay_korea_-879712000.jsonl          # whole-map entity change log (opt-in)
```

All files are keyed by `{civ}_{seed}` (e.g. `korea_-879712000`), derived from the civilization type and the game's random seed. Multiple concurrent games produce independent file sets.

---

## Diary

**Files:** `diary_{civ}_{seed}.jsonl` + `diary_{civ}_{seed}_cities.jsonl`

The diary is the agent's persistent memory. It captures a full game-state snapshot plus the agent's own reflections once per turn, written just before the turn advances. When context compacts or the agent resumes a game in a new session, `get_diary` reconstructs strategic context from these entries.

### What's recorded

**Per-player row** (one per alive civilization per turn):
- Score, population, city count
- Yields: science, culture, gold, faith, favor (with per-turn rates)
- Military strength and unit composition
- Tech/civic completion lists and current research
- District, wonder, and great work counts
- Territory size, improvement count, exploration percentage
- Government, policies, era, era score, age
- Pantheon, religion, and religion beliefs
- Victory progress (science VP, diplomatic VP, tourism, domestic tourists)
- Resource stockpiles and luxury counts

**Agent row** (additional fields for the local player):
- Diplomatic states with all known civs (state index, alliance type/level, grievances)
- City-state envoys and suzerainties
- Governor assignments and promotions
- Trade route utilization
- Great Person point accumulation
- Five reflection fields (see below)
- MCP client identity and model ID

**City rows** (separate file, one per city per turn):
- Population, all six yields, housing, amenities
- District list, current production
- Loyalty and loyalty per-turn

### Reflections

The agent writes five required fields on every `end_turn` call:

| Field | Purpose |
|-------|---------|
| `tactical` | What happened this turn: specific units, tiles, combat outcomes |
| `strategic` | Standing vs rivals: yields, city count, victory path viability |
| `tooling` | Tool issues observed, or "No issues" |
| `planning` | Concrete actions for the next 5-10 turns |
| `hypothesis` | Predictions: attack timing, milestones, risks |

Reflections are recorded *before* AI processing begins. Events that surface after `end_turn` (diplomacy proposals, AI movements) belong in the next turn's diary.

If `end_turn` is blocked (diplomacy, World Congress) and retried, the new reflections are merged into the existing turn's entry with `" | "` separators rather than creating a duplicate.

### Retrieval

The `get_diary` tool reads back diary entries filtered to agent rows:

```
get_diary(last_n=5)           # most recent 5 entries
get_diary(turn=100)           # single turn
get_diary(from_turn=80, to_turn=120)  # range
```

Output is formatted as readable markdown with yields, resources, and all five reflection fields.

### Format

```json
{
  "v": 1,
  "turn": 145,
  "game": "korea_-879712000",
  "timestamp": "2026-02-26T18:30:45.123456+00:00",
  "is_agent": true,
  "pid": 0,
  "civ": "CIVILIZATION_KOREA",
  "leader": "Seondeok",
  "score": 742,
  "cities": 5,
  "science": 89.5,
  "gold_per_turn": 18.5,
  "reflections": {
    "tactical": "Established Campus in Seoul...",
    "strategic": "Currently 2nd in science...",
    "tooling": "No issues.",
    "planning": "Build Library in Busan...",
    "hypothesis": "Poland likely to declare friendship..."
  },
  "agent_model": "claude-opus-4-6"
}
```

(Many fields omitted for brevity — full schema has 95+ fields per player row.)

---

## Tool Log

**File:** `log_{civ}_{seed}.jsonl`

Every MCP tool call is logged with full timing, parameters, and results. This is the authoritative record of what the agent did and how long it took.

### What's recorded

Each entry:
- Tool name and category (`query` / `action` / `turn`)
- Input parameters
- Full narrated result text
- Result summary (first 200 chars, for quick analysis)
- Success/failure flag
- Wall-clock duration in milliseconds
- Turn number, timestamp, per-game sequence number
- Session ID (unique per MCP server process)
- Agent model ID

Game-over entries include an `outcome` object with winner, victory type, and whether the agent survived.

### Format

```json
{
  "game": "korea_-879712000",
  "session": "a1b2c3d4",
  "ts": 1708981845.123,
  "turn": 145,
  "seq": 2847,
  "type": "tool_call",
  "tool": "get_units",
  "category": "query",
  "params": {},
  "result_summary": "4 units:\n  Crossbowman (UNIT_CROSSBOW...",
  "result": "4 units:\n  Crossbowman (UNIT_CROSSBOWMAN) at (43,6)...",
  "duration_ms": 342,
  "success": true,
  "agent_model": "claude-opus-4-6"
}
```

### Typical size

10-50 MB per full game (400 turns). The `result` field stores complete narrated text, which dominates file size.

---

## Spatial Attention Tracker

**File:** `spatial_{civ}_{seed}.jsonl`

Research instrumentation that records which map tiles the agent observes through each tool call. This does not feed back to the agent — it exists to measure the "Sensorium Effect" (the gap between what a human player passively sees and what the agent explicitly queries).

### Motivation

A human player glances at the minimap and notices territory changing color. They see the score ribbon tick up. They spot a unit health bar drop. The agent gets none of this passively — every piece of spatial information must be explicitly queried. The spatial tracker measures *where* and *when* the agent's attention falls, enabling analysis of blind spots and attention decay.

### How tiles are extracted

Two sources per tool call:

1. **Result text** — A regex `\((\d+),(\d+)\)` extracts all coordinate pairs from the narrated output. This format is used consistently by every narration function.
2. **Input parameters** — `target_x`/`target_y`, `x`/`y`, or computed from `center_x`/`center_y`/`radius` for `get_map_area`.

### Attention types

Each observation is classified by how the agent came to see those tiles:

| Type | Tools | What it means |
|------|-------|---------------|
| `deliberate_scan` | `get_map_area`, `get_settle_advisor`, `get_district_advisor`, `get_wonder_advisor`, `get_purchasable_tiles`, `get_pathing_estimate` | Agent chose to look at a specific area |
| `deliberate_action` | `unit_action`, `city_action`, `spy_action`, `set_city_production`, `purchase_tile` | Agent acted on a specific tile |
| `survey` | `get_strategic_map`, `get_global_settle_advisor`, `get_empire_resources` | Broad scan across the map or empire |
| `peripheral` | `get_units`, `get_cities`, `get_spies`, `get_diplomacy`, `get_trade_routes`, `get_trade_destinations` | Coordinates seen as a side effect of status queries |
| `reactive` | `get_notifications` | Coordinates from game-pushed alerts |

Tools with no spatial data (research, policies, governors, etc.) are silently skipped.

### Format

```json
{
  "game": "korea_-879712000",
  "turn": 208,
  "tool": "get_map_area",
  "type": "deliberate_scan",
  "tiles": [[42,5],[42,6],[42,7],[43,5],[43,6],[43,7],[44,5],[44,6],[44,7]],
  "n_tiles": 9,
  "ts": 1772134312.095,
  "ms": 364
}
```

### Typical size

~1 MB per full game (400 turns on a standard map). Roughly 2-5% of the tool log size.

### Analysis ideas

The data supports several kinds of post-hoc analysis:

- **Attention heatmap**: For each tile, when was it last observed? Which tiles are never observed?
- **Attention decay**: How quickly does observation frequency drop for a region after the agent moves on?
- **Reactive vs proactive**: Does the agent survey systematically, or only look where threats already appeared?
- **Blind spot correlation**: When the agent loses a unit or misses a rival's victory, was the relevant region unobserved?
- **Tool utility**: Which tools expand spatial coverage vs redundantly re-observe known tiles?
- **Coverage rate**: What fraction of revealed map tiles does the agent observe per turn? Per 10 turns?

---

## Replay Log

**File:** `replay_{civ}_{seed}_{run_id}.jsonl` — opt-in, set `CIV_MCP_REPLAY=1`

An append-only change log of everything on the map, for every player: units, cities, per-tile state, trade routes, wars. It is the source for map visuals and animation, and for analysis that needs to follow one thing through a game. Like the diary it is omniscient; the per-tile `visibility` field records what the agent itself could see.

One record is written per captured turn — when a session first calls `get_game_overview`, then after each `end_turn` advances. After a save is loaded or the game restarted (`load_save`, `load_game_save`, `load_save_from_menu`, `restart_and_load`, or automatic recovery) the next `get_game_overview` captures the loaded turn again; hang recovery captures it before retrying the turn. A snapshot is taken at the start of the agent's turn, after the AI players have moved, so turn N's record holds everything that changed since the start of turn N-1.

### Record

```json
{"v": 1, "turn": 42, "key": false, "me": 0, "ts": 1776451898.3,
 "units":  {"set": {"0:65536": [14, 43, 16, 85, 100, 0, 2, -1, -1]}, "del": ["3:131073"]},
 "tiles":  {"set": {"1387": [-1, -1, 3, 0, -1, 0, -1, 0, -1, 2]}},
 "cities": {"set": {"0:131072": [46, 16, 6, "LOC_CITY_NAME_MALGIUM", 0, 0, -1, 100, 200, 200, 0, 0, 0]}},
 "wars":   {"set": {"0:5": [1]}}}
```

A record is a **keyframe** (`"key": true`, complete state) or a **delta** against the record before it. Each entity kind has a `set` map of added or changed entities and a `del` list of removed ones; kinds with no change are omitted. Values are positional arrays whose field names are in `civ_mcp.replay.FIELDS` and repeated in every keyframe under `fields`.

| Kind | Key | Fields |
|------|-----|--------|
| `units` | `pid:unitId` | type, x, y, hp, max_hp, formation, level, religion, great_person |
| `cities` | `pid:cityId` | x, y, pop, name, capital, original_owner, religion, loyalty, garrison_hp, garrison_max, wall_hp, wall_max, occupied |
| `tiles` | tile index (`y * gridW + x`) | feature, resource, improvement, improvement_pillaged, district, district_flags, wonder, owner, route, visibility |
| `players` | `pid` | civ, leader, major, barbarian, alive, cs_type, color_primary, color_secondary |
| `routes` | `originPid:traderUnitId` | origin_city, dest_player, dest_city |
| `wars` | `pidA:pidB` | at_war |

Keys are stable for the life of the entity, and the tile index is the same one `mapstatic`/`mapturns` use. A captured city becomes a new entity under its new owner — join on x,y. A tile absent from `tiles` is empty, unowned and unseen. Type fields are game-table indexes; keyframes carry the index → name tables under `defs`, so a file does not depend on which DLC or mods were loaded.

Keyframes also carry `grid` and `static`: per-tile terrain, a flags bitfield (hills, mountain, water, lake, coastal), river edges and continent.

A keyframe is written at server start, after any game load, and after any capture that did not arrive exactly as sent or did not reach the local file — a lost record costs one turn of detail and cannot corrupt what follows. The game's output ends with the number of entries it sent, and every entity must have the right number of fields with intact numbers; anything else is discarded, not written. A snapshot command the connection had to send twice is answered with a keyframe, since the first run may already have moved the game-side baseline.

### Events

With `CIV_MCP_REPLAY_EVENTS=1` as well, handlers on the game's `Events` table buffer what happens *between* snapshots — unit moves, combat, cities founded and captured, districts and wonders completed, wars declared — and each record carries them as `events`: `[seq, turn, name, ...raw handler args]`. Arguments are recorded as the game passes them, not interpreted.

The game keeps buffered events until a later drain acknowledges them, and the capture acknowledges only after the record carrying them is in the local file. A lost response, a drain whose event count does not match what the game announced (`"events_truncated": true` on that record) or a failed write therefore delays events to a later record instead of losing them. The one loss that remains is the buffer cap of 10,000 events, reported as `events_dropped`. A record written right after the handlers were installed lists them under `events_hooked`. Because a new server process has nothing to acknowledge, its first record can repeat the events of the previous process's last record; `seq` is the same in both.

**Checked against a live game (Gathering Storm, Windows, 30 Dec 2026).** Events fire for every player's units, including ones on tiles the local player cannot see or has never revealed, and each unit's last move event matched its position in the next snapshot. One late-game turn (8 major civs, 170 units) produced 238 events. 46 of the 47 hooks attach; `NuclearWeaponDetonated` does not exist under that name. A game restart clears the handlers and the capture reinstalls them; an in-session reload has not been tested. `scripts/replay_event_probe.py` repeats these checks. The acknowledged drain, the snapshot request ids and the output checks were added after that session and are tested against the stubbed game only.

### Reading it

`civ_mcp.replay` (standard library only) reads the one capture format several ways:

```python
from civ_mcp import replay

records = replay.load(path)                    # abandoned branches from reloads removed

for state in replay.states(records): ...       # playback: full state turn by turn
state = replay.state_at(records, 120)          # seek
state.get("units", "0:65536")                  # {"type": 14, "x": 43, ...}
state.name("units", "type", 14)                # "UNIT_CROSSBOWMAN"

replay.changes(records, "tiles")               # change log: one row per add/change/remove
replay.timeline(records, "units", "0:65536")   # one entity's history
replay.presence(records, "units")              # one row per entity per turn
replay.presence(records, "tiles", fill_tiles=True)  # every tile on every turn
replay.events(records)                         # in-game events in firing order
```

The last four yield flat dicts, ready for `pandas.DataFrame(...)` or a parquet export. They join to the diary, tool log and spatial tracker on `turn`, and to the spatial tracker on tile coordinates.

`presence` yields what the log stores, and for tiles that is only tiles that differ from the empty default (`replay.EMPTY_TILE`), so an empty, unowned, unseen tile has no row. `fill_tiles=True` gives the full grid — width × height rows per turn, defaults included — for counts over the whole map; it is large, and `changes` is usually the better table for tiles.

When a save is reloaded the file keeps both branches in the order they happened; `replay.load` drops the abandoned one (`raw=True` keeps it, e.g. to study save scumming). A torn line is skipped; if records follow it, the deltas that depended on it are skipped too, up to the next keyframe, so a damaged file reads as a gap, never as a wrong state (`raw=True` returns every readable record).

---

## Shared patterns

All three systems share the same architecture:

**Unbounded buffer pattern.** Each tracker starts unbound (no game identity). Tool calls are buffered in memory. When `get_game_overview` first runs, it calls `get_game_identity()` to determine the civ and seed, then binds all three trackers. Buffered entries are flushed to disk with the now-known identity.

**Game identity.** Determined by a Lua query that reads `PlayerConfigurations[me]:GetCivilizationTypeName()` and `GameConfiguration.GetValue("GAME_SYNC_RANDOM_SEED")`. The civ name is lowercased and stripped of the `CIVILIZATION_` prefix.

**Turn tracking.** All trackers maintain a `_turn` field updated at four points:
1. `get_game_overview` — primary entry point each turn
2. `end_turn` diary capture — keeps turn in sync if overview was skipped
3. `end_turn` result parsing — advances to the new turn number after `"Turn X -> Y"`

**JSONL format.** One JSON object per line, compact separators (`(",":")`), no array wrapper. Files can be tailed, grepped, or streamed without parsing the entire file.

**Hook point.** All tool calls pass through `_logged()` in `server.py`, which:
1. Times the execution
2. Catches errors
3. Calls `logger.log_tool_call()` — writes to tool log
4. Calls `spatial.record()` — writes to spatial log (try/except, never breaks gameplay)
5. Returns the narrated result to the agent

```
Agent ─── MCP Tool Call ──→ _logged() ──→ fn() ──→ narrated result
                               │                        │
                               ├─ logger.log_tool_call() ← result + timing
                               └─ spatial.record()       ← result + params
                                                          ↓
                               Diary written separately by end_turn()
```

---

## File size estimates (400 turns, standard map)

| File | Typical size | Driven by |
|------|-------------|-----------|
| `diary_*.jsonl` | 2-5 MB | Player count, field count |
| `diary_*_cities.jsonl` | 1-3 MB | City count, turns played |
| `log_*.jsonl` | 10-50 MB | Tool calls per turn, result text length |
| `spatial_*.jsonl` | 0.5-1.5 MB | Spatial tool calls per turn, tile counts |
| **Total per game** | **~15-60 MB** | |
