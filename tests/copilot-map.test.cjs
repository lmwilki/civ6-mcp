// Run with node --test tests/copilot-map.test.cjs. Exercise the actual page
// script with controlled HTTP completion order and a stub canvas renderer.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

test("map requests, retries and reconnections follow the newest state", async () => {
  const page = fs.readFileSync(path.join(__dirname, "../src/civ_mcp/copilot/static/copilot.js"), "utf8");
  const pending = [];
  let retry;
  const ctx = vm.createContext({
    document: { getElementById: () => ({}) },
    fetch: url => new Promise(resolve => { if (url === "/api/map") pending.push(resolve); }),
    setTimeout: fn => { retry = fn; },
    clearTimeout: () => { retry = null; },
  });
  vm.runInContext(page, ctx);
  vm.runInContext(`
    drawConn = drawGameHead = drawBrief = drawAdvice = drawOrders = () => {};
    drawMap = () => { globalThis.drawnMap = mapData && [mapData.id, lastState.highlights[0]]; };
    globalThis.show = (map_rev, label) => render({map_rev, connection: {}, highlights: [label]});
  `,ctx);
  async function reply(index, map_rev, id) {
    pending[index]({ok: !!id, json: () => ({map_rev, map: {id}})});
    await new Promise(setImmediate);
  }
  ctx.show(1,"A");
  ctx.show(2,"B");
  ctx.show(2,"C");
  assert.equal(pending.length,2);
  await reply(1,2,"new");
  await reply(0,1,"old");
  assert.deepEqual([...ctx.drawnMap],["new","C"]);
  ctx.show(2,"B");
  assert.deepEqual([...ctx.drawnMap],["new","B"]);
  ctx.invalidateMap();
  ctx.show(2,"B");
  await reply(2,2,null);
  retry();
  await reply(3,1,"wrong");
  assert.equal(ctx.drawnMap,null);
  retry();
  await reply(4,2,"restarted");
  assert.deepEqual([...ctx.drawnMap],["restarted","B"]);
});


test("row orientation keeps territorial borders on the matching edges", () => {
  const ctx = vm.createContext({fetch: () => new Promise(() => {})});
  vm.runInContext(fs.readFileSync(path.join(__dirname, "../src/civ_mcp/copilot/static/copilot.js"), "utf8"), ctx);
  const guide = ctx.mapProjection(3, 7, false);
  const game = ctx.mapProjection(3, 7, true);
  assert.equal(guide.row(3), 0);
  assert.equal(game.row(7), 0);
  for (let i = 0; i < 6; i++) {
    assert.deepEqual([...game.edge(i)], [...guide.edge((6 - i) % 6)]);
  }
});

test("arrow keys expose foreign cities and skip cities outside the map", () => {
  const events = {};
  const tip = { style: {}, replaceChildren: (...items) => { tip.items = items; } };
  const frame = {
    addEventListener: (event, fn) => { events[event] = fn; },
    matches: () => true,
  };
  const ctx = vm.createContext({
    fetch: () => new Promise(() => {}),
    document: { getElementById: id => id === "map-frame" ? frame : tip },
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, "../src/civ_mcp/copilot/static/copilot.js"), "utf8"), ctx);
  vm.runInContext(`
    h = (_, attrs, value) => value;
    mapGeom = {inView: x => x > 0, center: () => [10, 10]};
    mapData = {
      cities: [{name:"Rome", x:1}, {name:"Hidden", x:0}, {name:"Paris", x:2, slot:"F", population:5}],
      players: [{name:"France", slot:"F"}],
    };
    watchMapCities();
  `, ctx);
  events.focus();
  assert.equal(tip.items[0], "Rome");
  events.keydown({key: "ArrowRight", preventDefault() {}});
  assert.deepEqual(tip.items, ["Paris", "France · Pop 5"]);
  events.keydown({key: "Escape"});
  assert.equal(tip.hidden, true);
});
