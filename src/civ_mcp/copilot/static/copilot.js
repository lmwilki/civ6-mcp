// Co-pilot page. Subscribes to the daemon's event stream and redraws.
// Everything is built with DOM nodes and textContent: agent-written text is
// never parsed as HTML.
"use strict";

const $ = (id) => document.getElementById(id);

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "style") el.style.cssText = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) {
    if (kid == null || kid === false) continue;
    el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

// Redraw a section only when its data changed.
const drawn = {};
function once(key, data, draw) {
  const sig = JSON.stringify(data);
  if (drawn[key] === sig) return;
  drawn[key] = sig;
  draw();
}

const plural = (n, one, many) => `${n} ${n === 1 ? one : many || one + "s"}`;

// ── A small, safe subset of Markdown: paragraphs, "- " lists, **bold**, `code` ──

function inline(text) {
  const out = [];
  const re = /\*\*([^*]+)\*\*|`([^`]+)`/g;
  let last = 0;
  let m;
  while ((m = re.exec(text))) {
    if (m.index > last) out.push(text.slice(last, m.index));
    out.push(m[1] != null ? h("strong", null, m[1]) : h("code", null, m[2]));
    last = re.lastIndex;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

function prose(text) {
  const box = h("div", { class: "prose" });
  let list = null;
  let para = [];
  const flush = () => {
    if (para.length) box.append(h("p", null, inline(para.join(" "))));
    para = [];
  };
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    const bullet = /^[-*]\s+(.*)$/.exec(line);
    if (bullet) {
      flush();
      if (!list) box.append((list = h("ul")));
      list.append(h("li", null, inline(bullet[1])));
      continue;
    }
    list = null;
    if (line) para.push(line);
    else flush();
  }
  flush();
  return box;
}

// ── Header ──

function drawHeader(s) {
  const c = s.connection;
  const live = c.state === "connected";
  const brief = s.brief;
  const game = s.game;

  const turn = $("turn");
  turn.hidden = !(game && brief);
  turn.replaceChildren("Turn ", h("span", { class: "num" }, brief ? brief.turn : ""));

  const who = $("who");
  who.replaceChildren();
  if (game) {
    who.append(h("span", null, game.civ));
    if (game.leader) who.append(h("span", { class: "sep", "aria-hidden": "true" }, "·"), h("span", null, game.leader));
    if (brief && brief.era) who.append(h("span", { class: "sep", "aria-hidden": "true" }, "·"), h("span", { class: "era" }, brief.era));
  }

  let label = "Waiting for the game";
  let cls = "dot bad";
  if (live && brief && !brief.turn_active) {
    label = "Other players are moving";
    cls = "dot warn";
  } else if (live) {
    label = "Live";
    cls = "dot live pulse";
  } else if (c.state === "no_game") {
    label = "No game loaded";
    cls = "dot warn";
  }
  const conn = [h("span", { class: cls }), label];
  if (live) conn.push(h("small", null, c.via_broker ? "through the broker" : "direct to the game"));
  $("conn").replaceChildren(...conn);
  document.title = game && brief ? `Turn ${brief.turn} · ${game.civ} · Co-pilot` : "Co-pilot · civ6-mcp";
}

// ── Turn brief ──

const MAX_ROWS = 6;

function rows(items) {
  const list = h("ul", { class: "rows" });
  for (const item of items.slice(0, MAX_ROWS)) {
    list.append(
      h("li", null,
        h("span", { class: `dot ${item.tone || "info"}` }),
        h("span", null, item.text, item.detail ? h("small", null, item.detail) : null)),
    );
  }
  if (items.length > MAX_ROWS) {
    list.append(h("li", { class: "more" }, `and ${items.length - MAX_ROWS} more`));
  }
  return list;
}

function drawBrief(s) {
  const box = $("brief");
  const c = s.connection;
  const brief = s.brief;
  box.replaceChildren();

  if (!brief) {
    const title =
      c.state === "connected" ? "Reading your turn" :
      c.state === "no_game" ? "No game loaded yet" :
      "Waiting for Civilization VI";
    box.append(
      h("div", { class: "waiting" },
        h("h2", null, title),
        h("p", null, c.state === "connected" ? "The first brief takes a few seconds." : c.detail),
        h("p", { class: "hint" }, "This page fills in by itself. Nothing here needs clicking.")),
    );
    $("brief-meta").textContent = "";
    return;
  }

  if (c.state !== "connected") {
    box.append(h("p", { class: "empty" }, `${c.detail} Showing the last turn that was read.`));
  }

  const loud = brief.cards.filter((card) => card.status === "attention");
  const rest = brief.cards.filter((card) => card.status !== "attention");

  for (const card of loud) {
    box.append(
      h("article", { class: card.id === "blockers" ? "card lead" : "card" },
        h("header", null, h("h3", null, card.title), h("small", null, card.summary)),
        h("div", { class: "body" }, rows(card.items))),
    );
  }

  if (rest.length) {
    const table = h("table", { class: "quiet" });
    for (const card of rest) {
      const text = card.summary || (card.status === "stub" ? card.note : "");
      table.append(
        h("tr", null,
          h("th", { scope: "row" }, card.title),
          h("td", { class: card.status === "unavailable" ? "unavailable" : null }, text)),
      );
    }
    box.append(
      h("article", { class: "card" },
        h("header", null,
          h("h3", null, loud.length ? "Nothing needed" : "Nothing needs you right now"),
          h("small", null, plural(rest.length, "check"))),
        h("div", { class: "body" }, table)),
    );
  }

  const at = new Date(brief.gathered_at * 1000);
  $("brief-meta").textContent =
    `read at ${at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })}`;
}

// ── Agent content ──

function drawRecs(s) {
  const box = $("recs");
  box.replaceChildren();
  const recs = s.recommendations;
  $("recs-meta").textContent = recs.length ? plural(recs.length, "pin") : "";
  if (!recs.length) {
    box.append(h("p", { class: "empty" }, "Nothing pinned. Ask your co-pilot what to do next and its advice stays here for a few turns."));
    return;
  }
  for (const r of recs) {
    const left = r.turns_left <= 1
      ? "last turn"
      : [h("span", { class: "num" }, r.turns_left), " turns left"];
    box.append(
      h("article", { class: "card" },
        h("header", null, h("h3", null, r.title), h("span", { class: "tag" }, left)),
        r.body ? h("div", { class: "body" }, prose(r.body)) : null),
    );
  }
}

function drawPanels(s) {
  const box = $("panels");
  box.replaceChildren();
  if (!s.panels.length) {
    box.append(h("p", { class: "empty" }, "Your co-pilot hasn't put anything up. When you talk through a decision, the summary lands here."));
    return;
  }
  for (const p of s.panels) {
    const body = h("div", { class: "body" });
    if (p.body) body.append(prose(p.body));
    if (p.items.length) body.append(h("ul", { class: "items" }, p.items.map((i) => h("li", null, inline(i)))));
    box.append(
      h("article", { class: "card" },
        h("header", null,
          h("h3", null, p.title),
          p.turn != null ? h("span", { class: "tag" }, "turn ", h("span", { class: "num" }, p.turn)) : null),
        body),
    );
  }
}

// ── Standing orders ──

const TASK_LABELS = {
  scouts: "Scouts",
  builders: "Builders",
  trade_routes: "Trade routes",
  production_queues: "City production",
  popups: "Closing popups",
  end_turn: "Ending the turn",
};
const LEVEL_LABELS = { off: "never", ask: "asks first", do_and_report: "does it, then tells you" };

function drawOrders(s) {
  const box = $("orders");
  box.replaceChildren(h("h2", null, "What the co-pilot may do on its own"));
  const o = s.orders;
  if (!o) {
    box.append(h("span", null, "Shown once a game is loaded."));
    return;
  }
  const list = h("dl");
  for (const [task, level] of Object.entries(o.autonomy)) {
    list.append(
      h("div", null,
        h("dt", null, TASK_LABELS[task] || task),
        h("dd", { class: level === "off" ? null : "on" }, LEVEL_LABELS[level] || level)),
    );
  }
  box.append(list);
  if (o.problem) box.append(h("span", null, o.problem));
  if (!o.automation_active) {
    box.append(h("span", { class: "inactive" }, "Automation isn't built yet: these are saved, and nothing acts on them."));
  }
}

// ── Map ──
// Conventions from the site's strategic map (web/src/lib/hex-geometry.ts,
// terrain-colors.ts, strategic-map.tsx): pointy-top hexes on an odd-row
// offset grid with y = 0 at the bottom, terrain fill, territory tinted with
// the civ's primary colour at 30%, borders in its secondary colour, cities
// as a secondary-colour disc ringed in the primary.

const SQRT3 = Math.sqrt(3);
const TERRAIN = [
  "#5a8a4a", "#4a7a3a", "#6e6e6e", // grass: flat, hills, mountain
  "#9a8a5a", "#8a7a4a", "#6e6e6e", // plains
  "#c4a94a", "#b49a3a", "#6e6e6e", // desert
  "#7a8a7a", "#6a7a6a", "#6e6e6e", // tundra
  "#d0d0d0", "#b8b8b8", "#6e6e6e", // snow
  "#2a6a9c", "#1a3a5c",            // coast, ocean
];
const TERRITORY_ALPHA = 0.3;
const FOG_ALPHA = 0.5;
const NEIGHBORS_EVEN = [[1, 0], [0, 1], [-1, 1], [-1, 0], [-1, -1], [0, -1]];
const NEIGHBORS_ODD = [[1, 0], [1, 1], [0, 1], [-1, 0], [0, -1], [1, -1]];
const EDGE_VERTICES = [[1, 2], [0, 1], [5, 0], [4, 5], [3, 4], [2, 3]];
const FALLBACK_COLORS = [
  ["#4A90A4", "#F9F9F9"], ["#9B59B6", "#F9F9F9"], ["#C4785C", "#181818"],
  ["#7A9B8A", "#181818"], ["#CEC255", "#181818"], ["#B57466", "#F9F9F9"],
];
const MINOR_COLORS = ["#AEAEAE", "#181818"];
const UNKNOWN_COLORS = ["#7A7269", "#E0DBD3"];
const MARK_COLORS = { suggest: "#E8C97A", warn: "#D4A853", danger: "#E0957A", info: "#F5F3EF" };
const THREAT_COLOR = "#E0957A";

let civColors = {};
let mapData = null;
let mapRev = -1;
let lastState = null;

function playerColors(map) {
  const out = { "*": UNKNOWN_COLORS };
  let n = 0;
  for (const p of map.players) {
    out[p.slot] = p.kind === "minor"
      ? MINOR_COLORS
      : civColors[p.name] || FALLBACK_COLORS[n++ % FALLBACK_COLORS.length];
  }
  return out;
}

function drawMap() {
  const s = lastState;
  const canvas = $("map");
  const frame = $("map-frame");
  const map = mapData;
  $("map-empty").hidden = !!map;
  const dpr = window.devicePixelRatio || 1;
  const W = frame.clientWidth;
  const H = frame.clientHeight;
  canvas.width = Math.round(W * dpr);
  canvas.height = Math.round(H * dpr);
  const g = canvas.getContext("2d");
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, W, H);
  if (!map || !W || !H) {
    $("legend").replaceChildren();
    $("map-meta").textContent = "";
    return;
  }

  // Crop to what has been revealed, with a tile of margin.
  let x0 = map.width, x1 = -1, y0 = map.height, y1 = -1;
  for (let y = 0; y < map.height; y++) {
    const row = map.terrain[y];
    for (let x = 0; x < map.width; x++) {
      if (row[x] === "?") continue;
      if (x < x0) x0 = x;
      if (x > x1) x1 = x;
      if (y < y0) y0 = y;
      if (y > y1) y1 = y;
    }
  }
  if (x1 < 0) return;
  x0 = Math.max(0, x0 - 1); y0 = Math.max(0, y0 - 1);
  x1 = Math.min(map.width - 1, x1 + 1); y1 = Math.min(map.height - 1, y1 + 1);
  const cols = x1 - x0 + 1;
  const rowsN = y1 - y0 + 1;
  const pad = 6;
  const size = Math.min(26, (W - 2 * pad) / (SQRT3 * (cols + 0.5)), (H - 2 * pad) / (1.5 * rowsN + 0.5));
  const offX = (W - SQRT3 * size * (cols + 0.5)) / 2;
  const offY = (H - size * (1.5 * rowsN + 0.5)) / 2;
  const center = (x, y) => [
    offX + SQRT3 * size * (x - x0 + 0.5 * (y & 1)) + (SQRT3 * size) / 2,
    offY + 1.5 * size * (y1 - y) + size,
  ];
  const verts = (cx, cy, r) => {
    const hw = (SQRT3 / 2) * r;
    return [[cx, cy - r], [cx + hw, cy - r / 2], [cx + hw, cy + r / 2], [cx, cy + r], [cx - hw, cy + r / 2], [cx - hw, cy - r / 2]];
  };
  const hex = (cx, cy, r) => {
    const v = verts(cx, cy, r);
    g.beginPath();
    g.moveTo(v[0][0], v[0][1]);
    for (let i = 1; i < 6; i++) g.lineTo(v[i][0], v[i][1]);
    g.closePath();
  };
  const colors = playerColors(map);
  const ownerAt = (x, y) => (x < 0 || y < 0 || x >= map.width || y >= map.height ? "." : map.owners[y][x]);

  for (let y = y0; y <= y1; y++) {
    for (let x = x0; x <= x1; x++) {
      const t = map.terrain[y][x];
      if (t === "?") continue;
      const [cx, cy] = center(x, y);
      const idx = t.toLowerCase().charCodeAt(0) - 97;
      hex(cx, cy, size * 1.02);
      g.fillStyle = TERRAIN[idx] || "#555555";
      g.fill();
      const owner = map.owners[y][x];
      if (owner !== ".") {
        g.globalAlpha = TERRITORY_ALPHA;
        g.fillStyle = (colors[owner] || UNKNOWN_COLORS)[0];
        g.fill();
        g.globalAlpha = 1;
      }
      if (t === t.toLowerCase()) {
        g.fillStyle = `rgba(0,0,0,${FOG_ALPHA})`;
        g.fill();
      }
    }
  }

  // Borders: an edge is drawn where the neighbour belongs to someone else.
  g.lineWidth = Math.max(1, size * 0.22);
  g.lineCap = "round";
  for (let y = y0; y <= y1; y++) {
    for (let x = x0; x <= x1; x++) {
      const owner = map.owners[y][x];
      if (owner === ".") continue;
      const [cx, cy] = center(x, y);
      const v = verts(cx, cy, size * 0.9);
      const deltas = y & 1 ? NEIGHBORS_ODD : NEIGHBORS_EVEN;
      g.strokeStyle = (colors[owner] || UNKNOWN_COLORS)[1];
      for (let d = 0; d < 6; d++) {
        if (ownerAt(x + deltas[d][0], y + deltas[d][1]) === owner) continue;
        const [a, b] = EDGE_VERTICES[d];
        g.beginPath();
        g.moveTo(v[a][0], v[a][1]);
        g.lineTo(v[b][0], v[b][1]);
        g.stroke();
      }
    }
  }

  const inView = (x, y) => x >= x0 && x <= x1 && y >= y0 && y <= y1;
  const me = map.players.find((p) => p.kind === "me");
  g.textAlign = "center";
  g.textBaseline = "top";
  for (const c of map.cities) {
    if (!inView(c.x, c.y)) continue;
    const [cx, cy] = center(c.x, c.y);
    const col = colors[c.slot] || UNKNOWN_COLORS;
    const r = Math.min(size * 0.8, size * 0.35 + Math.sqrt(c.population) * size * 0.08);
    g.beginPath();
    g.arc(cx, cy, r, 0, Math.PI * 2);
    g.fillStyle = col[1];
    g.fill();
    g.lineWidth = Math.max(1, size * 0.18);
    g.strokeStyle = col[0];
    g.stroke();
    if (me && c.slot === me.slot && size >= 7) {
      g.font = `500 ${Math.max(10, size * 0.95)}px "Albert Sans", system-ui, sans-serif`;
      g.lineWidth = 3;
      g.strokeStyle = "rgba(0,0,0,0.75)";
      g.strokeText(c.name, cx, cy + size * 0.95);
      g.fillStyle = "#F5F3EF";
      g.fillText(c.name, cx, cy + size * 0.95);
    }
  }

  // Hostile units in sight (from the brief).
  const threats = (s && s.brief && s.brief.threats) || [];
  for (const t of threats) {
    if (!inView(t.x, t.y)) continue;
    const [cx, cy] = center(t.x, t.y);
    const r = size * 0.55;
    g.beginPath();
    g.moveTo(cx, cy - r); g.lineTo(cx + r, cy); g.lineTo(cx, cy + r); g.lineTo(cx - r, cy);
    g.closePath();
    g.fillStyle = THREAT_COLOR;
    g.fill();
    g.lineWidth = 1.5;
    g.strokeStyle = "#1C1916";
    g.stroke();
  }

  // Tiles the co-pilot marked: its highlights, then tiles of pinned advice.
  const marks = [];
  if (s) {
    for (const r of s.recommendations) for (const t of r.tiles) marks.push({ ...t, label: t.label || r.title });
    for (const t of s.highlights) marks.push(t);
  }
  const labelPx = Math.max(12, Math.min(17, size * 1.25));
  g.font = `600 ${labelPx}px "Albert Sans", system-ui, sans-serif`;
  g.textBaseline = "bottom";
  for (const m of marks) {
    if (m.x >= map.width || m.y >= map.height || !inView(m.x, m.y)) continue;
    const [cx, cy] = center(m.x, m.y);
    const col = MARK_COLORS[m.kind] || MARK_COLORS.info;
    hex(cx, cy, size * 1.5);
    g.lineWidth = Math.max(2, size * 0.3);
    g.strokeStyle = "rgba(0,0,0,0.8)";
    g.stroke();
    g.lineWidth = Math.max(1.5, size * 0.18);
    g.strokeStyle = col;
    g.stroke();
    if (m.label) {
      const ty = cy - size * 1.7;
      g.lineWidth = 3.5;
      g.strokeStyle = "rgba(0,0,0,0.85)";
      g.strokeText(m.label, cx, ty);
      g.fillStyle = col;
      g.fillText(m.label, cx, ty);
    }
  }

  // Legend: you and the civilizations whose land is on the map.
  const legend = $("legend");
  legend.replaceChildren();
  const seen = new Set(map.owners.join(""));
  for (const p of map.players) {
    if (p.kind === "minor" || !seen.has(p.slot)) continue;
    const col = colors[p.slot];
    legend.append(h("span", null, h("i", { style: `background:${col[0]};border-color:${col[1]}` }), p.kind === "me" ? `${p.name} (you)` : p.name));
  }
  if ([...seen].some((ch) => map.players.some((p) => p.slot === ch && p.kind === "minor"))) {
    legend.append(h("span", null, h("i", { style: `background:${MINOR_COLORS[0]};border-color:${MINOR_COLORS[1]}` }), "City-states"));
  }
  if (threats.length) legend.append(h("span", null, h("i", { style: `background:${THREAT_COLOR};border-color:${THREAT_COLOR};transform:rotate(45deg) scale(0.8)` }), "Hostile unit in sight"));
  if (marks.length) legend.append(h("span", null, h("i", { class: "ring", style: `border-color:${MARK_COLORS.suggest}` }), "Marked by your co-pilot"));
  legend.append(h("span", { class: "fog-note" }, "Only what you have explored. Dimmed land is out of sight."));
  $("map-meta").textContent = map.turn != null ? `as of turn ${map.turn}` : "";
}

async function loadMap(rev) {
  try {
    const res = await fetch("/api/map");
    const data = await res.json();
    mapData = data.map;
    mapRev = data.map_rev;
  } catch {
    mapRev = -1; // try again on the next state event
    return;
  }
  drawMap();
}

// ── Wiring ──

function render(s) {
  lastState = s;
  once("header", [s.connection, s.game, s.brief && [s.brief.turn, s.brief.era, s.brief.turn_active]], () => drawHeader(s));
  once("brief", [s.connection, s.brief], () => drawBrief(s));
  once("recs", s.recommendations, () => drawRecs(s));
  once("panels", s.panels, () => drawPanels(s));
  once("orders", s.orders, () => drawOrders(s));
  if (s.map_rev !== mapRev) loadMap(s.map_rev);
  else once("marks", [s.highlights, s.recommendations, s.brief && s.brief.threats], drawMap);
}

function daemonLost() {
  $("conn").replaceChildren(h("span", { class: "dot bad" }), "Lost the co-pilot daemon", h("small", null, "retrying; restart civ-mcp-copilot if this stays"));
  drawn.header = null;
}

function start() {
  new ResizeObserver(() => drawMap()).observe($("map-frame"));
  // "/?once" draws the current state and stops: for screenshots and for
  // checking the page without holding a stream open.
  if (new URLSearchParams(location.search).has("once")) {
    fetch("/api/state").then((r) => r.json()).then(render).catch(daemonLost);
    return;
  }
  const es = new EventSource("/api/events");
  es.addEventListener("state", (e) => render(JSON.parse(e.data)));
  es.onerror = daemonLost; // EventSource reconnects by itself
}

fetch("/static/civ-colors.json")
  .then((r) => r.json())
  .then((c) => { civColors = c; })
  .catch(() => {})
  .finally(start);
