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
