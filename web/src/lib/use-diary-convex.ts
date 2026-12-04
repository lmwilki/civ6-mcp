"use client";

import { useMemo, useState } from "react";
import { useQuery } from "convex/react";
import { api } from "../../convex/_generated/api";
import type { Doc } from "../../convex/_generated/dataModel";
import type {
  PlayerRow,
  CityRow,
  TurnData,
  DiaryFile,
  GameOutcome,
  TurnSeries,
} from "./diary-types";
import { slugFromFilename, groupTurnData } from "./diary-types";

/** Convex-backed diary list — real-time, no polling.
 *
 *  Uses a structural fingerprint (game count + total turns + outcome count)
 *  to avoid re-rendering downstream components when only ephemeral fields
 *  like `lastUpdated` change from live game heartbeats. */
export function useDiaryListConvex(): DiaryFile[] {
  const games = useQuery(api.diary.listGames, {});
  const [stable, setStable] = useState<{
    fingerprint: string;
    list: DiaryFile[];
  }>({ fingerprint: "", list: [] });

  const mapped = useMemo(
    () =>
      (games ?? []).map((g) => ({
        filename: g.filename,
        label: g.label,
        count: g.count,
        hasCities: g.hasCities,
        leader: g.leader,
        status: g.status as "live" | "completed",
        outcome: g.outcome ?? null,
        agentModel: g.agentModel ?? undefined,
        lastUpdated: g.lastUpdated,
        score: g.score ?? undefined,
        scenarioId: g.scenarioId ?? undefined,
        difficulty: g.difficulty ?? undefined,
        mapType: g.mapType ?? undefined,
        mapSize: g.mapSize ?? undefined,
        evalTrack: g.evalTrack ?? undefined,
        runId: g.runId ?? undefined,
        excludeReason: g.excludeReason ?? undefined,
        gitDescribe: g.gitDescribe ?? undefined,
        admissible: g.admissible ?? undefined,
      })),
    [games],
  );

  // Structural fingerprint: only re-render when games are added/removed,
  // outcomes change, or turn counts change meaningfully (not every heartbeat).
  const fingerprint = useMemo(() => {
    return mapped
      .map((g) => `${g.filename}:${g.count}:${g.status}:${g.outcome?.result ?? ""}`)
      .join("|");
  }, [mapped]);

  // Hold the last list in state and swap it only when the fingerprint moves.
  // Updating state during render makes React re-render straight away with the
  // new list, so callers never see a list that is out of step with it.
  if (fingerprint !== stable.fingerprint) {
    setStable({ fingerprint, list: mapped });
    return mapped;
  }

  return stable.list;
}

/** Strip Convex system fields from a document */
function stripConvexFields<
  T extends { _id: unknown; _creationTime: unknown; gameId: unknown },
>(row: T): Omit<T, "_id" | "_creationTime" | "gameId"> {
  // eslint-disable-next-line @typescript-eslint/no-unused-vars
  const { _id, _creationTime, gameId: _gameId, ...rest } = row;
  return rest;
}

export interface DiarySummary {
  turnSeries: TurnSeries | null;
  turnNumbers: number[];
  turnCount: number;
  loading: boolean;
  error: string | null;
  outcome: GameOutcome | null;
  status: "live" | "completed" | undefined;
  agentModelOverride: string | null;
  // Eval metadata
  scenarioId: string | null;
  difficulty: string | null;
  mapType: string | null;
  mapSize: string | null;
  gameSpeed: string | null;
  evalTrack: string | null;
  runId: string | null;
  gitDescribe: string | null;
  evalFiles: string[] | null;
  admissible: boolean | null;
  excludeReason: string | null;
}

/** Game summary subscription — 1 doc read. Returns sparkline series + metadata. */
export function useDiarySummaryConvex(filename: string | null): DiarySummary {
  const gameId = filename ? slugFromFilename(filename) : null;
  const summary = useQuery(
    api.diary.getGameSummary,
    gameId ? { gameId } : "skip",
  );

  const turnSeries = useMemo<TurnSeries | null>(() => {
    if (!summary?.turnSeries) return null;
    return summary.turnSeries as TurnSeries;
  }, [summary]);

  const outcome = useMemo<GameOutcome | null>(() => {
    if (!summary?.outcome) return null;
    return summary.outcome as GameOutcome;
  }, [summary]);

  return {
    turnSeries,
    turnNumbers: turnSeries?.turns ?? [],
    turnCount: summary?.turnCount ?? 0,
    loading: summary === undefined,
    error: null,
    outcome,
    status: (summary?.status as "live" | "completed") ?? undefined,
    agentModelOverride: summary?.agentModelOverride ?? null,
    scenarioId: summary?.scenarioId ?? null,
    difficulty: summary?.difficulty ?? null,
    mapType: summary?.mapType ?? null,
    mapSize: summary?.mapSize ?? null,
    gameSpeed: summary?.gameSpeed ?? null,
    evalTrack: summary?.evalTrack ?? null,
    runId: summary?.runId ?? null,
    gitDescribe: summary?.gitDescribe ?? null,
    evalFiles: summary?.evalFiles ?? null,
    admissible: summary?.admissible ?? null,
    excludeReason: summary?.excludeReason ?? null,
  };
}

/** Single turn detail subscription — ~12 doc reads. */
export function useDiaryTurnConvex(
  filename: string | null,
  turn: number | undefined,
  agentModelOverride: string | null,
): TurnData | null {
  const gameId = filename ? slugFromFilename(filename) : null;
  const detail = useQuery(
    api.diary.getGameTurnDetail,
    gameId && turn !== undefined ? { gameId, turn } : "skip",
  );

  return useMemo(() => {
    if (!detail) return null;
    const players = detail.playerRows.map((row: Doc<"playerRows">) => {
      const p = stripConvexFields(row) as PlayerRow;
      if (p.is_agent && agentModelOverride) p.agent_model = agentModelOverride;
      return p;
    });
    const cities = detail.cityRows.map(
      (row: Doc<"cityRows">) => stripConvexFields(row) as CityRow,
    );
    const grouped = groupTurnData(players, cities);
    return grouped[0] ?? null;
  }, [detail, agentModelOverride]);
}
