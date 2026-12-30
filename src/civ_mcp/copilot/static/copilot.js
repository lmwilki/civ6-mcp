// Co-pilot page. Subscribes to the daemon's event stream and redraws.
// Everything is built with DOM nodes and textContent: agent-written text is
// never parsed as HTML. ICONS comes from icons.js.
"use strict";

const $ = (id) => document.getElementById(id);
const SVG_NS = "http://www.w3.org/2000/svg";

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

const meta = (...kids) => h("span", { class: "meta" }, ...kids);
const plural = (n, one, many) => `${n} ${n === 1 ? one : many || one + "s"}`;

// Redraw a section only when its data changed.
const drawn = {};
function once(key, data, draw) {
  const sig = JSON.stringify(data);
  if (drawn[key] === sig) return;
  drawn[key] = sig;
  draw();
}

// ── Glyphs ──
// Lucide line icons in Civ VI yield hues, as the site's CivIcon draws them:
// the hue is pulled a third of the way toward the text colour so it stays
// legible on the dark surface. Decorative; the label beside one carries the
// meaning. Hues are CIV6_COLORS from web/src/lib/civ-colors.ts.

const HUE = {
  science: "#44B3EA",
  culture: "#AF59F5",
  gold: "#CEC255",
  production: "#D38F3D",
  military: "#BC1616",
  growth: "#788C46",
  favor: "#1C9FDC",
  goldMetal: "#CBB173",
  marine: "#4D9B93",
  tourism: "#B57466",
};

// What a card is about: [icon, hue]. The site's own choice where it has one.
const CARD_GLYPH = {
  blockers: ["hourglass", "goldMetal"],
  threats: ["swords", "military"],
  cities: ["building-2", "growth"],
  research: ["flask-conical", "science"],
  trade: ["coins", "gold"],
  empire: ["landmark", "favor"],
  victory: ["trophy", "goldMetal"],
};

// What a row is about (brief item.icon).
const ROW_GLYPH = {
  production: ["hammer", "production"],
  science: ["flask-conical", "science"],
  culture: ["palette", "culture"],
  military: ["swords", "military"],
  trade: ["coins", "gold"],
  loyalty: ["heart-crack", "tourism"],
  diplomacy: ["handshake", "favor"],
  victory: ["trophy", "goldMetal"],
};

const TASK_GLYPH = {
  scouts: ["compass", "marine"],
  builders: ["pickaxe", "production"],
  trade_routes: ["coins", "gold"],
  production_queues: ["hammer", "production"],
  popups: ["square-x", "favor"],
  end_turn: ["skip-forward", "goldMetal"],
};

function icon(name, hue, small) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("class", small ? "icon sm" : "icon");
  if (hue) svg.style.color = `color-mix(in oklab, ${HUE[hue] || hue} 68%, var(--foreground))`;
  for (const [tag, attrs] of ICONS[name] || []) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
    svg.append(node);
  }
  return svg;
}

// ── Civ symbols, leader portraits, civ colours ──
// The lookup is the site's (civ-registry.ts normalize): diacritics and a
// persona in brackets are ignored.

let registry = { civs: {}, leaders: {} };

function norm(name) {
  return String(name || "")
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .replace(/^(LEADER_|CIVILIZATION_)/i, "")
    .replace(/\s*\(.*?\)\s*$/, "")
    .replace(/_/g, " ")
    .toLowerCase()
    .trim();
}

const findCiv = (name) => registry.civs[norm(name)] || null;
const findLeader = (leader, civ) =>
  registry.leaders[`${norm(leader)}|${norm(civ)}`] || registry.leaders[norm(leader)] || null;

function civSymbol(name, colors) {
  const civ = findCiv(name);
  if (civ && civ.symbol) {
    return h("img", { class: "symbol", src: `/static/images/civs/${civ.symbol}`, alt: "" });
  }
  const c = colors || (civ && civ.colors) || UNKNOWN_COLORS;
  return h("span", { class: "symbol swatch", style: `background:${c[0]};border-color:${c[1]}` });
}

function leaderPortrait(leader, civ) {
  const found = findLeader(leader, civ);
  if (found && found.portrait) {
    return h("img", { class: "portrait", src: `/static/images/leaders/${found.portrait}`, alt: "" });
  }
  const c = findCiv(civ);
  return h("span", { class: "portrait", style: `background:${c ? c.colors[0] : "#7A7269"}` });
}

// ── A small, safe subset of Markdown: paragraphs, "- " lists, **bold**, and
// `terms`. A backticked word from the agent is a game term, not code, so it
// is set as emphasis in the text face. ──

function inline(text) {
  const out = [];
  const re = /\*\*([^*]+)\*\*|`([^`]+)`/g;
  let last = 0;
  let m;
  while ((m = re.exec(text))) {
    if (m.index > last) out.push(text.slice(last, m.index));
    out.push(m[1] != null ? h("strong", null, m[1]) : h("em", null, m[2]));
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

// ── Nav: connection state ──

function drawConn(s) {
  const c = s.connection;
  const live = c.state === "connected";
  let label = "Waiting for the game";
  let cls = "dot bad";
  if (live) {
    label = "Live";
    cls = "dot live pulse";
  } else if (c.state === "no_game") {
    label = "No game loaded";
    cls = "dot warn";
  }
  const kids = [h("span", { class: cls }), label];
  if (live) kids.push(meta(c.via_broker ? "through the broker" : "direct to the game"));
  $("conn").replaceChildren(...kids);
}

// ── Game header ──

function drawGameHead(s) {
  const box = $("game-head");
  const game = s.game;
  const brief = s.brief;
  box.hidden = !(game && brief);
  document.title = game && brief ? `Turn ${brief.turn} · ${game.civ} · Co-pilot` : "Co-pilot · civ6-mcp";
  if (box.hidden) return;

  const side = h("div", { class: "side" });
  if (s.connection.state === "connected" && !brief.turn_active) {
    side.append(h("span", { class: "chip" }, icon("users", null, true), "Other players are moving"));
  }
  const at = new Date(brief.gathered_at * 1000);
  side.append(meta(`read at ${at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })}`));

  const who = [game.civ, game.leader ? ` (${game.leader})` : "", brief.era ? ` · ${brief.era}` : ""].join("");
  box.replaceChildren(
    leaderPortrait(game.leader, game.civ),
    h("div", { class: "names" },
      h("h1", null, `Turn ${brief.turn}`),
      h("p", { class: "civ meta" }, civSymbol(game.civ), who)),
    side,
  );
}

// ── Turn brief ──

const MAX_ROWS = 5;
const ASIDE_MAX = 26; // a detail this short sits in the right-hand column

function row(item) {
  const glyph = ROW_GLYPH[item.icon];
  const lead = glyph
    ? icon(glyph[0], glyph[1])
    : h("span", { class: `dot ${item.tone === "info" ? "" : item.tone}` });
  const li = h("li", { class: item.tone === "bad" ? "bad" : null }, lead, h("span", { class: "text" }, item.text));
  if (item.detail && item.detail.length <= ASIDE_MAX) {
    const numeric = /^[\d\s/.,:%+-]+(HP)?$/.test(item.detail);
    li.append(h("span", { class: numeric ? "aside meta num" : "aside meta" }, item.detail));
  } else if (item.detail) {
    li.append(h("span", { class: "below meta", title: item.detail }, item.detail));
  }
  return li;
}

function rows(items) {
  const list = h("ul", { class: "rows" }, items.slice(0, MAX_ROWS).map(row));
  if (items.length > MAX_ROWS) {
    list.append(h("li", { class: "more meta" }, `and ${items.length - MAX_ROWS} more`));
  }
  return list;
}

const WAIT_STEPS = [
  ["Start the tuner broker", "civ-mcp-broker"],
  ["Start Civilization VI with the tuner on", "EnableTuner=1"],
  ["Load or start a game", null],
];

function drawWaiting(box, c) {
  // How far along we are: nothing answering, broker up, game up, game loaded.
  const reached = c.state === "connected" ? 3 : c.state === "no_game" ? 2 : c.via_broker ? 1 : 0;
  const title =
    c.state === "connected" ? "Reading your turn" :
    c.state === "no_game" ? "No game loaded yet" :
    "Waiting for Civilization VI";
  const steps = h("ol");
  WAIT_STEPS.forEach(([text, code], i) => {
    const state = i < reached ? "done" : i === reached ? "next" : "";
    steps.append(
      h("li", { class: state },
        icon(i < reached ? "check" : i === reached ? "hourglass" : "circle-dashed"),
        h("span", null, text, code ? [" (", h("code", null, code), ")"] : null)),
    );
  });
  box.append(
    h("div", { class: "waiting" },
      h("h1", null, title),
      h("p", null, c.state === "connected" ? "The first brief takes a few seconds." : c.detail),
      c.state === "connected" ? null : steps,
      h("p", { class: "meta" }, "This page fills in by itself as each step happens. Nothing here needs clicking.")),
  );
}

const cardSigs = {};

function drawBrief(s) {
  const box = $("brief");
  const c = s.connection;
  const brief = s.brief;
  box.replaceChildren();

  if (!brief) {
    drawWaiting(box, c);
    return;
  }
  if (c.state !== "connected") {
    box.append(h("p", { class: "notice meta" }, icon("triangle-alert", "gold"), `${c.detail} Showing the last turn that was read.`));
  }

  const loud = brief.cards.filter((card) => card.status === "attention");
  const rest = brief.cards.filter((card) => card.status !== "attention");

  for (const card of loud) {
    const glyph = CARD_GLYPH[card.id] || ["circle-dashed", null];
    const el = h("article", { class: "card" },
      h("header", null,
        icon(glyph[0], glyph[1]),
        h("h3", null, card.title),
        h("span", { class: card.id === "blockers" ? "chip active" : "chip" }, card.summary.replace(/\.$/, ""))),
      h("div", { class: "body" }, rows(card.items)));
    // Tint a card whose content changed since the last draw.
    const sig = JSON.stringify(card.items);
    if (cardSigs[card.id] !== undefined && cardSigs[card.id] !== sig) el.classList.add("changed");
    cardSigs[card.id] = sig;
    box.append(el);
  }
  for (const card of rest) cardSigs[card.id] = "quiet";

  if (rest.length) {
    const list = h("ul", { class: "quiet" });
    for (const card of rest) {
      const bad = card.status === "unavailable";
      const stub = card.status === "stub";
      list.append(
        h("li", { class: bad ? "unavailable" : null },
          icon(bad ? "triangle-alert" : stub ? "circle-dashed" : "check"),
          h("span", { class: "name" }, card.title),
          meta(card.summary || card.note)),
      );
    }
    box.append(
      h("article", { class: "card" },
        h("header", null,
          icon("check", "#8FB09E"),
          h("h3", null, loud.length ? "Nothing needed" : "Nothing needs you right now"),
          h("span", { class: "chip" }, plural(rest.length, "check"))),
        h("div", { class: "body" }, list)),
    );
  }
}

// ── Advice from the agent: pinned recommendations, then panels ──

function drawAdvice(s) {
  const box = $("advice");
  box.replaceChildren();
  for (const r of s.recommendations) {
    const left = r.turns_left <= 1 ? "last turn" : `${r.turns_left} turns left`;
    box.append(
      h("article", { class: "card" },
        h("header", null, icon("pin", "goldMetal"), h("h3", null, r.title), h("span", { class: "chip active" }, left)),
        r.body ? h("div", { class: "body" }, prose(r.body)) : null),
    );
  }
  for (const p of s.panels) {
    const body = h("div", { class: "body" });
    if (p.body) body.append(prose(p.body));
    if (p.items.length) body.append(h("ul", { class: "items" }, p.items.map((i) => h("li", null, inline(i)))));
    box.append(
      h("article", { class: "card" },
        h("header", null,
          icon("message-square-text", "marine"),
          h("h3", null, p.title),
          p.turn != null ? h("span", { class: "chip" }, `turn ${p.turn}`) : null),
        body),
    );
  }
  if (!box.children.length) {
    box.append(
      h("p", { class: "notice meta" },
        icon("pin", "goldMetal"),
        "Nothing from your co-pilot yet. Ask it what to do next: advice it pins stays here for a few turns, and tiles it marks show on the map."),
    );
  }
  drawMap(); // the map takes whatever height the advice leaves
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
const LEVEL_LABELS = { off: "Never", ask: "Asks first", do_and_report: "Does it, then tells you" };

function drawOrders(s) {
  const box = $("orders");
  box.replaceChildren(h("h2", null, "What the co-pilot may do on its own"));
  const o = s.orders;
  if (!o) {
    box.append(meta("Shown once a game is loaded."));
    return;
  }
  const list = h("dl");
  for (const [task, level] of Object.entries(o.autonomy)) {
    const glyph = TASK_GLYPH[task] || ["circle-dashed", null];
    list.append(
      h("div", null,
        icon(glyph[0], level === "off" ? null : glyph[1]),
        h("dt", { class: "meta" }, TASK_LABELS[task] || task),
        h("dd", { class: level === "off" ? "off" : null }, LEVEL_LABELS[level] || level)),
    );
  }
  box.append(list);
  const notes = [];
  if (o.problem) notes.push(o.problem);
  if (!o.automation_active) notes.push("Automation isn't built yet. These are saved; nothing acts on them.");
  if (notes.length) box.append(h("p", { class: "notice meta" }, icon("circle-dashed"), notes.join(" ")));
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
const MAP_FONT = '"Albert Sans", "Albert Sans Fallback", system-ui, sans-serif';

let mapData = null;
let mapRev = -1;
let lastState = null;

function playerColors(map) {
  const out = { "*": UNKNOWN_COLORS };
  let n = 0;
  for (const p of map.players) {
    const civ = p.kind === "minor" ? null : findCiv(p.name);
    out[p.slot] = p.kind === "minor"
      ? MINOR_COLORS
      : (civ && civ.colors) || FALLBACK_COLORS[n++ % FALLBACK_COLORS.length];
  }
  return out;
}

function drawLegend(map, colors, threats, marks) {
  const legend = $("legend");
  legend.replaceChildren();
  const seen = new Set(map.owners.join(""));
  const majors = map.players.filter((p) => p.kind !== "minor" && seen.has(p.slot));
  majors.sort((a, b) => (b.kind === "me") - (a.kind === "me"));
  for (const p of majors) {
    legend.append(
      h("span", { class: p.kind === "me" ? "pill me" : "pill" },
        civSymbol(p.name, colors[p.slot]),
        p.kind === "me" ? `${p.name} (you)` : p.name),
    );
  }
  const key = (mark, text) => legend.append(h("span", { class: "key" }, mark, text));
  if (map.players.some((p) => p.kind === "minor" && seen.has(p.slot))) {
    key(h("span", { class: "diamond", style: `background:${MINOR_COLORS[0]};border-color:${MINOR_COLORS[1]}` }), "City-states");
  }
  if (threats.length) key(icon("swords", "military", true), "Hostile unit in sight");
  if (marks.length) key(icon("map-pin", MARK_COLORS.suggest, true), "Marked by your co-pilot");
}

function drawMap() {
  const s = lastState;
  const canvas = $("map");
  const frame = $("map-frame");
  const map = mapData;
  const empty = $("map-empty");
  empty.hidden = !!map;
  if (!map) {
    empty.replaceChildren(icon("eye-off"), "The map of what you have explored appears here once a game is loaded.");
  }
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
    $("map-meta").replaceChildren();
    return;
  }
  const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);

  // Crop to what has been revealed, with a tile of margin.
  let x0 = map.width, x1 = -1, y0 = map.height, y1 = -1;
  for (let y = 0; y < map.height; y++) {
    const line = map.terrain[y];
    for (let x = 0; x < map.width; x++) {
      if (line[x] === "?") continue;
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
  const size = Math.min(1.6 * rem, (W - 2 * pad) / (SQRT3 * (cols + 0.5)), (H - 2 * pad) / (1.5 * rowsN + 0.5));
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
  // Labels are set in the meta role's size so they match the page.
  const marks = [];
  if (s) {
    for (const r of s.recommendations) for (const t of r.tiles) marks.push({ ...t, label: t.label || r.title });
    for (const t of s.highlights) marks.push(t);
  }
  g.font = `600 ${0.8125 * rem}px ${MAP_FONT}`;
  g.textAlign = "center";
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
      g.lineJoin = "round";
      g.strokeStyle = "rgba(0,0,0,0.85)";
      g.strokeText(m.label, cx, ty);
      g.fillStyle = col;
      g.fillText(m.label, cx, ty);
    }
  }

  drawLegend(map, colors, threats, marks);
  $("map-meta").replaceChildren(
    icon("eye-off", null, true),
    `Only what you have explored${map.turn != null ? `, as of turn ${map.turn}` : ""}. Dimmed land is out of sight.`,
  );
}

async function loadMap() {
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
  once("conn", s.connection, () => drawConn(s));
  once("head", [s.connection.state, s.game, s.brief && [s.brief.turn, s.brief.era, s.brief.turn_active, s.brief.gathered_at]], () => drawGameHead(s));
  once("brief", [s.connection, s.brief && s.brief.cards], () => drawBrief(s));
  once("advice", [s.recommendations, s.panels], () => drawAdvice(s));
  once("orders", s.orders, () => drawOrders(s));
  if (s.map_rev !== mapRev) loadMap();
  else once("marks", [s.highlights, s.recommendations, s.brief && s.brief.threats], drawMap);
}

function daemonLost() {
  $("conn").replaceChildren(h("span", { class: "dot bad" }), "Lost the co-pilot daemon", meta("retrying; restart civ-mcp-copilot if this stays"));
  drawn.conn = null;
}

function start() {
  new ResizeObserver(() => drawMap()).observe($("map-frame"));
  document.fonts.ready.then(drawMap); // canvas labels need the real face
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

fetch("/static/civs.json")
  .then((r) => r.json())
  .then((data) => { registry = data; })
  .catch(() => {})
  .finally(start);
