"use client";

// The live map replay for the home page hero. Loaded lazily (it pulls in
// pixi.js) and mounted on top of a static poster of the same frame.
//
// A lean cousin of the map tab's renderer (strategic-map.tsx): one copy of the
// world, no pan/zoom/hover/export, and nothing is drawn unless the turn
// changes. The canvas is sized to the whole world and cropped with CSS
// object-fit, exactly like the poster underneath it.

import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "convex/react";
import { Application, Container, Graphics } from "pixi.js";
import { api } from "../../convex/_generated/api";
import { cleanCivName, type MapDataDoc } from "@/lib/diary-types";
import {
  assembleMapData,
  buildAttentionTiles,
  buildReplayTimeline,
  keyframeIndexAt,
  type AttentionTile,
  type ReplayTimeline,
} from "@/lib/map-replay-data";
import {
  getTerrainColor,
  getFeatureOverlay,
  FEATURE_OVERLAY_ALPHA,
  CITY_MARKER,
} from "@/lib/terrain-colors";
import { getCivColors } from "@/lib/civ-registry";
import { SQRT3, CS_TYPE_COLORS, hexCenter, hexVerts } from "@/lib/hex-geometry";
import { computeBorderLoops } from "@/lib/map-borders";

const HEX = 10; // world units per hex; the canvas resolution does the scaling
const BACKGROUND = 0x1a1a2e;
const MAX_DARK = 0.9; // darkness over tiles the agent has not looked at
const MAX_PIXEL_WIDTH = 2400;
const TURN_MS = 90; // one game turn per tick while playing
const FINAL_HOLD_MS = 3200; // rest on the last turn before looping

export interface HeroReplayProps {
  gameId: string;
  playing: boolean;
  /** CSS object-position, shared with the poster. */
  focus: string;
  /**
   * "end": take over from the poster on the same final frame, hold it, then
   * rewind (the default, so the page never cuts to a near-black turn 1).
   * "start": begin at turn 1 at once, for a visitor who pressed Play.
   */
  startAt?: "start" | "end";
  onReady: (range: { initialTurn: number; maxTurn: number }) => void;
  onTurn: (turn: number) => void;
  /** The game has no replay data, or the renderer could not start. */
  onFail: () => void;
}

interface Scene {
  canvas: HTMLCanvasElement;
  renderTurn: (turn: number) => void;
  /** Match the backing store to the size the canvas is displayed at. */
  fit: (host: HTMLElement) => void;
  destroy: () => void;
}

function pixelWidthFor(host: HTMLElement, worldAspect: number): number {
  const { width, height } = host.getBoundingClientRect();
  const coverWidth = Math.max(width, height * worldAspect);
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  return Math.min(Math.max(coverWidth * dpr, 320), MAX_PIXEL_WIDTH);
}

async function createScene(
  host: HTMLElement,
  timeline: ReplayTimeline,
  attention: AttentionTile[] | null,
): Promise<Scene> {
  const { gridW, gridH, terrain, players, ownerKeyframes, cityKeyframes } =
    timeline;
  // The view is exactly one wrap of the (cylindrical) world, trimmed by half
  // a hex on every side so no edge shows the zigzag of the hex grid.
  const worldW = SQRT3 * HEX * gridW;
  const worldH = HEX * (1.5 * gridH - 0.5);
  const worldAspect = worldW / worldH;
  // Columns -1 and gridW repeat the far edge, to fill the half-hex stagger.
  const forEachTile = (draw: (x: number, y: number, idx: number) => void) => {
    for (let y = 0; y < gridH; y++) {
      for (let x = -1; x <= gridW; x++) {
        draw(x, y, y * gridW + ((x + gridW) % gridW));
      }
    }
  };

  const app = new Application();
  await app.init({
    width: worldW,
    height: worldH,
    resolution: pixelWidthFor(host, worldAspect) / worldW,
    autoDensity: false,
    antialias: true,
    background: BACKGROUND,
    autoStart: false, // no ticker: we render only when the turn changes
    sharedTicker: false,
    eventFeatures: { move: false, globalMove: false, click: false, wheel: false },
  });

  const playerColors = new Map<number, { primary: string; secondary: string }>();
  for (const p of players) {
    playerColors.set(
      p.pid,
      p.csType
        ? { primary: "#1a1a2e", secondary: CS_TYPE_COLORS[p.csType] ?? "#888888" }
        : getCivColors(cleanCivName(p.civ)),
    );
  }

  // Layers, bottom to top. Same order as the map tab.
  const terrainGfx = new Graphics();
  const territoryGfx = new Graphics();
  const borderGfx = new Graphics();
  const unseenGfx = new Graphics(); // tiles never observed: drawn once
  const seenGfx = new Graphics(); // tiles observed at some point: redrawn as they are revealed
  const cityGfx = new Graphics();
  const world = new Container();
  world.position.set((-SQRT3 * HEX) / 2, -HEX / 2);
  world.addChild(
    terrainGfx, territoryGfx, borderGfx, unseenGfx, seenGfx, cityGfx,
  );
  app.stage.addChild(world);

  forEachTile((x, y, idx) => {
    const tile = terrain[idx];
    if (!tile) return;
    const [cx, cy] = hexCenter(x, y, HEX, gridH);
    const verts = hexVerts(cx, cy, HEX);
    terrainGfx.poly(verts).fill(getTerrainColor(tile.terrain));
    const feature = getFeatureOverlay(tile.feature);
    if (feature) {
      terrainGfx.poly(verts).fill({ color: feature, alpha: FEATURE_OVERLAY_ALPHA });
    }
  });

  // Attention tiles by tile index, so the wrap columns can look them up too.
  const attentionAt = new Map<number, number>();
  attention?.forEach((t, i) => attentionAt.set(t.y * gridW + t.x, i));

  if (attention) {
    forEachTile((x, y, idx) => {
      if (attentionAt.has(idx)) return;
      const [cx, cy] = hexCenter(x, y, HEX, gridH);
      unseenGfx
        .poly(hexVerts(cx, cy, HEX * 0.98))
        .fill({ color: 0x000000, alpha: MAX_DARK });
    });
  }

  let ownerIdx = -2;
  let cityIdx = -2;
  let revealed = -1;

  const drawTerritory = (owners: Int8Array) => {
    territoryGfx.clear();
    borderGfx.clear();
    forEachTile((x, y, idx) => {
      const owner = owners[idx];
      if (owner < 0) return;
      const colors = playerColors.get(owner);
      if (!colors) return;
      const [cx, cy] = hexCenter(x, y, HEX, gridH);
      territoryGfx.poly(hexVerts(cx, cy, HEX)).fill(colors.primary);
    });
    const width = Math.max(1, HEX * 0.22);
    for (const { owner, points } of computeBorderLoops(gridW, gridH, HEX, 0, owners)) {
      const colors = playerColors.get(owner);
      if (!colors) continue;
      borderGfx.moveTo(points[0], points[1]);
      for (let i = 2; i < points.length; i += 2) {
        borderGfx.lineTo(points[i], points[i + 1]);
      }
      borderGfx.closePath();
      borderGfx.stroke({ width, color: colors.secondary, join: "miter", alignment: 1 });
    }
  };

  const drawCities = (idx: number) => {
    cityGfx.clear();
    if (idx < 0) return;
    const minR = HEX * 0.35;
    const maxR = HEX * 0.8;
    const popNorm = 1 / Math.sqrt(30);
    for (const city of cityKeyframes[idx].cities) {
      const [cx, cy] = hexCenter(city.x, city.y, HEX, gridH);
      const t = Math.min(1, Math.sqrt(city.pop) * popNorm);
      cityGfx
        .circle(cx, cy, minR + t * (maxR - minR))
        .fill(playerColors.get(city.pid)?.secondary ?? "#ffffff")
        .stroke({
          width: CITY_MARKER.strokeWidth * (HEX / 6),
          color: CITY_MARKER.strokeColor,
        });
    }
  };

  // Darkness lifts where the agent has looked, in proportion to how much.
  const drawAttention = (tiles: AttentionTile[], count: number) => {
    seenGfx.clear();
    forEachTile((x, y, idx) => {
      const i = attentionAt.get(idx);
      if (i === undefined) return;
      const alpha = i < count ? MAX_DARK * (1 - tiles[i].intensity) : MAX_DARK;
      if (alpha < 0.01) return;
      const [cx, cy] = hexCenter(x, y, HEX, gridH);
      seenGfx.poly(hexVerts(cx, cy, HEX * 0.98)).fill({ color: 0x000000, alpha });
    });
  };

  const renderTurn = (turn: number) => {
    const oi = keyframeIndexAt(ownerKeyframes, turn);
    if (oi !== ownerIdx) {
      ownerIdx = oi;
      drawTerritory(ownerKeyframes[Math.max(oi, 0)].owners);
    }
    const ci = keyframeIndexAt(cityKeyframes, turn);
    if (ci !== cityIdx) {
      cityIdx = ci;
      drawCities(ci);
    }
    if (attention) {
      let count = 0;
      while (count < attention.length && attention[count].firstTurn <= turn) count++;
      if (count !== revealed) {
        revealed = count;
        drawAttention(attention, count);
      }
    }
    app.render();
  };

  const canvas = app.canvas;
  let lastTurn = timeline.initialTurn;

  return {
    canvas,
    renderTurn: (turn) => {
      lastTurn = turn;
      renderTurn(turn);
    },
    fit: (el) => {
      const resolution = pixelWidthFor(el, worldAspect) / worldW;
      const current = app.renderer.resolution;
      if (Math.abs(resolution - current) / current < 0.2) return;
      app.renderer.resize(worldW, worldH, resolution);
      renderTurn(lastTurn);
    },
    destroy: () => {
      canvas.remove();
      app.destroy(true, { children: true });
    },
  };
}

export default function HeroReplay({
  gameId,
  playing,
  focus,
  startAt = "end",
  onReady,
  onTurn,
  onFail,
}: HeroReplayProps) {
  const mapData = useQuery(api.diary.getMapData, { gameId });
  const frameChunks = useQuery(api.diary.getMapFrames, { gameId });
  const spatialMap = useQuery(api.diary.getSpatialMap, { gameId });

  const hostRef = useRef<HTMLDivElement>(null);
  const turnRef = useRef(0);
  const [scene, setScene] = useState<Scene | null>(null);

  // Latest callbacks, so the effects below don't restart when the parent re-renders.
  const callbacks = useRef({ onReady, onTurn, onFail });
  // Read once, when the scene is built; changing it later must not rebuild the scene.
  const startAtRef = useRef(startAt);
  useEffect(() => {
    callbacks.current = { onReady, onTurn, onFail };
  });

  const loaded =
    mapData !== undefined && frameChunks !== undefined && spatialMap !== undefined;

  const timeline = useMemo(() => {
    if (!loaded || !mapData) return null;
    return buildReplayTimeline(
      assembleMapData(mapData as MapDataDoc, frameChunks),
    );
  }, [loaded, mapData, frameChunks]);

  const attention = useMemo(
    () => (spatialMap ? buildAttentionTiles(spatialMap.tiles) : null),
    [spatialMap],
  );

  const missing = loaded && (mapData === null || !timeline || timeline.maxTurn <= timeline.initialTurn);
  useEffect(() => {
    if (missing) callbacks.current.onFail();
  }, [missing]);

  // Build the scene once the data is in.
  useEffect(() => {
    const host = hostRef.current;
    if (!host || !timeline || missing) return;
    let cancelled = false;
    let built: Scene | null = null;

    createScene(host, timeline, attention)
      .then((s) => {
        if (cancelled) {
          s.destroy();
          return;
        }
        built = s;
        // Display-only: the frame's link sits on top, and Pixi's event system
        // must not claim touch gestures (it sets touch-action: none).
        Object.assign(s.canvas.style, {
          display: "block",
          width: "100%",
          height: "100%",
          objectFit: "cover",
          objectPosition: focus,
          pointerEvents: "none",
          touchAction: "auto",
        });
        s.canvas.setAttribute("aria-hidden", "true");
        host.appendChild(s.canvas);
        // Opening on the last turn matches the poster underneath, and the
        // playback loop then holds it for FINAL_HOLD_MS before rewinding.
        const first =
          startAtRef.current === "start" ? timeline.initialTurn : timeline.maxTurn;
        turnRef.current = first;
        s.renderTurn(first);
        setScene(s);
        callbacks.current.onReady({
          initialTurn: timeline.initialTurn,
          maxTurn: timeline.maxTurn,
        });
        callbacks.current.onTurn(first);
      })
      .catch(() => {
        // No WebGL, lost context, etc. The poster stays.
        if (!cancelled) callbacks.current.onFail();
      });

    return () => {
      cancelled = true;
      setScene(null);
      built?.destroy();
    };
  }, [timeline, attention, missing, focus]);

  // Keep the backing store sharp if the frame grows (rotation, window resize).
  useEffect(() => {
    const host = hostRef.current;
    if (!host || !scene) return;
    const observer = new ResizeObserver(() => scene.fit(host));
    observer.observe(host);
    return () => observer.disconnect();
  }, [scene]);

  // Advance one turn per tick while playing; hold on the last turn, then loop.
  useEffect(() => {
    if (!scene || !timeline || !playing) return;
    const { initialTurn, maxTurn } = timeline;
    let raf = 0;
    let last = performance.now();
    let holdUntil = 0;

    const tick = (now: number) => {
      raf = requestAnimationFrame(tick);
      if (now - last < TURN_MS) return;
      last = now;
      let turn = turnRef.current;
      if (turn >= maxTurn) {
        if (!holdUntil) holdUntil = now + FINAL_HOLD_MS;
        if (now < holdUntil) return;
        holdUntil = 0;
        turn = initialTurn;
      } else {
        turn += 1;
      }
      turnRef.current = turn;
      scene.renderTurn(turn);
      callbacks.current.onTurn(turn);
    };

    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [scene, timeline, playing]);

  return (
    <div
      ref={hostRef}
      className={`absolute inset-0 transition-opacity duration-700 motion-reduce:transition-none ${
        scene ? "opacity-100" : "opacity-0"
      }`}
    />
  );
}
