// Regenerates the still images tied to FEATURED_GAME (src/lib/featured-game.ts):
//
//   public/images/hero/featured-game.webp      hero poster (final turn, whole world)
//   public/images/hero/featured-game-800.webp  the same, for phones
//   public/og-image.png                        1200x630 social card
//
// They are captured from the running site, so they always match what the hero
// draws. Run it whenever the featured game (or the hero's look) changes:
//
//   1. Start the site with Convex configured:   bun run dev
//   2. Get a browser driver (not a dependency):  npm i --no-save playwright-core
//   3. node scripts/capture-hero-images.mjs [http://localhost:3000]
//
// Uses installed Chrome by default; set CHROME_PATH to use another Chromium.
// If the poster size it prints differs from FEATURED_GAME.poster, update that.

import { writeFile, mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const base = (process.argv[2] ?? "http://localhost:3000").replace(/\/$/, "");
const publicDir = fileURLToPath(new URL("../public/", import.meta.url));
const POSTER_WIDTHS = [1600, 800];
const WEBP_QUALITY = 0.8;

const browser = await chromium.launch({
  ...(process.env.CHROME_PATH
    ? { executablePath: process.env.CHROME_PATH }
    : { channel: "chrome" }),
  // Lets WebGL run without a GPU (CI, remote shells).
  args: ["--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"],
});

try {
  // ── 1. The poster: the live canvas on its last turn, uncropped ───────────
  const page = await browser.newPage({
    viewport: { width: 1280, height: 1000 },
    deviceScaleFactor: 2,
  });
  await page.goto(`${base}/`, { waitUntil: "domcontentloaded" });
  await page.waitForSelector('[data-hero-frame][data-live="true"]', {
    timeout: 60_000,
  });

  const frame = page.locator("[data-hero-frame]");
  await page.addStyleTag({
    content: "[data-hero-overlay]{visibility:hidden!important}",
  });
  await frame.evaluate((el) => {
    const canvas = el.querySelector("canvas");
    el.style.aspectRatio = `${canvas.width} / ${canvas.height}`;
    el.style.maxHeight = "none";
    el.style.border = "0";
    el.style.borderRadius = "0";
  });
  await page.waitForFunction(
    () => {
      const el = document.querySelector("[data-hero-frame]");
      return el.dataset.turn === el.dataset.maxTurn;
    },
    null,
    { timeout: 180_000, polling: 50 },
  );
  // Pause on the last turn so the loop cannot restart under the screenshot.
  await frame.evaluate((el) => el.querySelector("button")?.click());
  await page.waitForTimeout(200);
  const framePng = (await frame.screenshot({ type: "png" })).toString("base64");

  const caption = await page.evaluate(() => ({
    heading: [...document.querySelector("#home-hero-heading").childNodes]
      .map((n) => n.textContent.trim())
      .filter(Boolean),
    // A line laid out as flex items (model, "playing", civ) is spaced by CSS gap,
    // so its words are joined with spaces; other lines are read as written.
    lines: [...document.querySelectorAll("[data-hero-caption] p")].map((p) => {
      const parts = [...p.childNodes].filter((n) => n.textContent.trim());
      const text = parts.every((n) => n.nodeType === Node.ELEMENT_NODE)
        ? parts.map((n) => n.textContent.trim()).join(" ")
        : p.textContent;
      return text.replace(/\s+/g, " ").trim();
    }),
    chips: [...document.querySelectorAll("[data-hero-chip]")].map((c) =>
      c.textContent.replace(/\s+/g, " ").trim(),
    ),
    focus: document.querySelector("[data-hero-frame] img").style.objectPosition,
  }));

  await mkdir(`${publicDir}images/hero`, { recursive: true });
  for (const width of POSTER_WIDTHS) {
    const webp = await page.evaluate(
      async ({ png, width, quality }) => {
        const blob = await (await fetch(`data:image/png;base64,${png}`)).blob();
        const bitmap = await createImageBitmap(blob);
        const height = Math.round((bitmap.height * width) / bitmap.width);
        const canvas = new OffscreenCanvas(width, height);
        const ctx = canvas.getContext("2d");
        ctx.imageSmoothingQuality = "high";
        ctx.drawImage(bitmap, 0, 0, width, height);
        const out = await canvas.convertToBlob({ type: "image/webp", quality });
        const bytes = new Uint8Array(await out.arrayBuffer());
        let binary = "";
        for (let i = 0; i < bytes.length; i += 0x8000) {
          binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
        }
        return { data: btoa(binary), height };
      },
      { png: framePng, width, quality: WEBP_QUALITY },
    );
    const name =
      width === POSTER_WIDTHS[0]
        ? "featured-game.webp"
        : `featured-game-${width}.webp`;
    const bytes = Buffer.from(webp.data, "base64");
    await writeFile(`${publicDir}images/hero/${name}`, bytes);
    console.log(
      `images/hero/${name}  ${width}x${webp.height}  ${Math.round(bytes.length / 1024)} KB`,
    );
  }
  await page.close();

  // ── 2. The social card: composed on the site itself, so it uses the
  //       site's own fonts and colour tokens ────────────────────────────────
  const card = await browser.newPage({
    viewport: { width: 1200, height: 630 },
    deviceScaleFactor: 1,
  });
  await card.addInitScript(() => {
    try {
      localStorage.setItem("theme", "light");
    } catch {}
  });
  await card.goto(`${base}/`, { waitUntil: "domcontentloaded" });
  await card.evaluate(
    async ({ png, caption }) => {
      const esc = (s) =>
        s.replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);
      const wordmark =
        "font-family:var(--font-cinzel);font-weight:700;text-transform:uppercase;letter-spacing:0.08em";
      const label = "font-family:var(--font-albert);font-weight:600";
      const chip =
        "border:1px solid rgba(255,255,255,0.15);background:rgba(0,0,0,0.6);border-radius:2px;padding:7px 10px;font-family:var(--font-albert);font-size:15px;line-height:1;color:rgba(255,255,255,0.9)";
      const [turnChip = "", attentionChip = ""] = caption.chips;
      const [turnText, victoryText] = turnChip.split(" · ");
      const el = document.createElement("div");
      el.style.cssText =
        "position:fixed;inset:0;z-index:2147483647;display:flex;gap:44px;padding:48px 48px 48px 56px;background:var(--marble-50);color:var(--marble-800);font-family:var(--font-lora)";
      el.innerHTML = `
        <div style="flex:1;min-width:0;display:flex;flex-direction:column;justify-content:space-between">
          <div style="display:flex;align-items:center;gap:18px;font-size:21px">
            <span style="color:var(--gold-dark);${wordmark}">civ6-mcp</span>
            <span style="width:1px;height:22px;background:var(--marble-400)"></span>
            <span style="${label}">CivBench</span>
          </div>
          <div style="font-size:50px;line-height:1.12;font-weight:500;letter-spacing:-0.02em">
            ${esc(caption.heading[0] ?? "")}
            <em style="font-style:italic;color:var(--marble-500)">${esc(caption.heading[1] ?? "")}</em>
          </div>
          <div>
            <div style="font-size:19px;${label}">${esc(caption.lines[0] ?? "")}</div>
            <div style="margin-top:6px;font-size:21px;line-height:1.3;color:var(--marble-600);font-family:var(--font-albert)">${esc(caption.lines[1] ?? "")}</div>
          </div>
        </div>
        <div style="position:relative;width:640px;flex:none;overflow:hidden;border:1px solid var(--marble-300);border-radius:2px;background:#1a1a2e">
          <img src="data:image/png;base64,${png}" style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;object-position:${caption.focus}">
          <div style="position:absolute;left:14px;right:14px;top:14px;display:flex;justify-content:space-between">
            <span style="${chip}">${esc(turnText ?? "")}${victoryText ? ` <span style="color:var(--gold-light)">· ${esc(victoryText)}</span>` : ""}</span>
            <span style="${chip}">${esc(attentionChip)}</span>
          </div>
          <div style="position:absolute;left:0;right:0;bottom:0;height:3px;background:var(--gold)"></div>
        </div>`;
      document.body.appendChild(el);
      await el.querySelector("img").decode();
      await document.fonts.ready;
    },
    { png: framePng, caption },
  );
  await card.waitForTimeout(300);
  const ogPng = await card.screenshot({ type: "png" });
  await writeFile(`${publicDir}og-image.png`, ogPng);
  console.log(`og-image.png  1200x630  ${Math.round(ogPng.length / 1024)} KB`);
} finally {
  await browser.close();
}
