import {
  unpackTerrain,
  unpackOwnerFrames,
  unpackCityFrames,
  unpackSpatialTiles,
  type MapDataDoc,
  type MapCitySnapshot,
  type MapTile,
} from "./diary-types";

/** A chunk of replay frames from the mapFrames table (large games). */
export interface MapFrameChunk {
  chunk: number;
  ownerFrames: string;
  cityFrames: string;
  roadFrames: string;
}

/** Join chunked replay frames back onto the map document. Inline frames win. */
export function assembleMapData(
  mapData: MapDataDoc,
  chunks: MapFrameChunk[],
): MapDataDoc {
  if (mapData.ownerFrames || chunks.length === 0) return mapData;
  const sorted = [...chunks].sort((a, b) => a.chunk - b.chunk);
  const owner: number[] = [];
  const city: number[] = [];
  for (const c of sorted) {
    for (const n of JSON.parse(c.ownerFrames) as number[]) owner.push(n);
    for (const n of JSON.parse(c.cityFrames) as number[]) city.push(n);
  }
  return {
    ...mapData,
    ownerFrames: JSON.stringify(owner),
    cityFrames: JSON.stringify(city),
  };
}

export interface ReplayTimeline {
  gridW: number;
  gridH: number;
  initialTurn: number;
  maxTurn: number;
  terrain: MapTile[];
  players: MapDataDoc["players"];
  /** Full ownership snapshots at each turn where territory changed, ascending. */
  ownerKeyframes: { turn: number; owners: Int8Array }[];
  /** City snapshots, ascending by turn. */
  cityKeyframes: { turn: number; cities: MapCitySnapshot[] }[];
}

/** Unpack a map document into per-turn keyframes for replay. */
export function buildReplayTimeline(mapData: MapDataDoc): ReplayTimeline {
  const tileCount = mapData.gridW * mapData.gridH;
  const initialOwners: number[] = JSON.parse(mapData.initialOwners);
  const owners = new Int8Array(tileCount);
  for (let i = 0; i < tileCount; i++) owners[i] = initialOwners[i] ?? -1;

  const ownerKeyframes = [
    { turn: mapData.initialTurn, owners: Int8Array.from(owners) },
  ];
  for (const frame of unpackOwnerFrames(JSON.parse(mapData.ownerFrames ?? "[]"))) {
    for (const ch of frame.changes) owners[ch.tileIdx] = ch.owner;
    ownerKeyframes.push({ turn: frame.turn, owners: Int8Array.from(owners) });
  }

  return {
    gridW: mapData.gridW,
    gridH: mapData.gridH,
    initialTurn: mapData.initialTurn,
    maxTurn: mapData.maxTurn,
    terrain: unpackTerrain(JSON.parse(mapData.terrain)),
    players: mapData.players,
    ownerKeyframes,
    cityKeyframes: unpackCityFrames(JSON.parse(mapData.cityFrames ?? "[]")),
  };
}

/** Index of the last keyframe at or before `turn`, or -1 if there is none. */
export function keyframeIndexAt(
  keyframes: { turn: number }[],
  turn: number,
): number {
  let lo = 0;
  let hi = keyframes.length - 1;
  if (hi < 0 || keyframes[0].turn > turn) return -1;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (keyframes[mid].turn <= turn) lo = mid;
    else hi = mid - 1;
  }
  return lo;
}

// Attention type weights: higher = more intentional observation.
// Same weighting as the map tab on the game page.
const ATTENTION_WEIGHTS = { ds: 5, da: 4, sv: 3, pe: 2, re: 1 };

export interface AttentionTile {
  x: number;
  y: number;
  /** 0..1, log-scaled share of the most-observed tile's weight. */
  intensity: number;
  firstTurn: number;
}

/** Tiles the agent observed, ascending by the turn it first saw them. */
export function buildAttentionTiles(flatTiles: number[]): AttentionTile[] {
  const W = ATTENTION_WEIGHTS;
  const weighted = unpackSpatialTiles(flatTiles).map((t) => ({
    x: t.x,
    y: t.y,
    firstTurn: t.firstTurn,
    weight: W.ds * t.ds + W.da * t.da + W.sv * t.sv + W.pe * t.pe + W.re * t.re,
  }));
  const logMax = Math.log(Math.max(0, ...weighted.map((t) => t.weight)) + 1);
  return weighted
    .map((t) => ({
      x: t.x,
      y: t.y,
      firstTurn: t.firstTurn,
      intensity: logMax > 0 ? Math.log(t.weight + 1) / logMax : 0,
    }))
    .sort((a, b) => a.firstTurn - b.firstTurn);
}
