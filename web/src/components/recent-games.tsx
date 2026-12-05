"use client";

import { useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { useDiaryList } from "@/lib/use-diary";
import { slugFromFilename, sortGamesLiveFirst, isWorthShowing } from "@/lib/diary-types";
import { getCivColors } from "@/lib/civ-colors";
import { CivSymbol } from "./civ-icon";
import { LeaderPortrait } from "@/components/leader-portrait";
import { GameStatusBadge } from "@/components/game-status-badge";
import { formatModelName } from "@/lib/model-registry";
import { cleanEnumName } from "@/lib/game-utils";
import { SkeletonBlock, SkeletonLine } from "./skeleton";

const ROWS = 5;

export function RecentGames() {
  const games = useDiaryList();
  const [ready, setReady] = useState(false);

  // Filter to worth-showing games (admissible completed OR mature live)
  // so the 6-slot sidebar doesn't display boot-failure noise or scumming.
  const sorted = useMemo(
    () => sortGamesLiveFirst(games.filter(isWorthShowing)),
    [games],
  );

  // Ready as soon as any game has arrived (and it stays ready afterwards)...
  if (games.length > 0 && !ready) setReady(true);

  // ...or after a short grace period with no games, so the skeleton gives way
  // to the empty state.
  useEffect(() => {
    if (games.length > 0) return;
    const t = setTimeout(() => setReady(true), 500);
    return () => clearTimeout(t);
  }, [games.length]);

  if (games.length === 0 && !ready) {
    return (
      <ul aria-hidden="true" className="divide-y divide-marble-300/60 border-y border-marble-300/60">
        {Array.from({ length: ROWS }, (_, i) => (
          <li key={i} className="flex items-center gap-2.5 py-2.5">
            <SkeletonBlock className="h-8 w-8 shrink-0 rounded-full" />
            <div className="flex-1 space-y-1.5">
              <SkeletonLine className="w-28" />
              <SkeletonLine className="w-20" />
            </div>
            <SkeletonLine className="w-14" />
          </li>
        ))}
      </ul>
    );
  }

  if (games.length === 0) {
    return (
      <p className="border-y border-marble-300/60 py-6 text-center text-sm text-marble-700">
        No games yet.
      </p>
    );
  }

  // Rows lead with the model: on a benchmark it is the fact that varies most.
  return (
    <ul className="divide-y divide-marble-300/60 border-y border-marble-300/60">
      {sorted.slice(0, ROWS).map((game) => {
        const colors = getCivColors(game.label, game.leader);
        const civ = cleanEnumName(game.label);

        return (
          <li key={game.filename}>
            <Link
              href={`/games/${slugFromFilename(game.filename)}`}
              className="group flex items-center justify-between gap-3 py-2.5 transition-colors hover:bg-marble-100"
            >
              <span className="flex min-w-0 items-center gap-2.5">
                <LeaderPortrait
                  leader={game.leader}
                  agentModel={game.agentModel}
                  fallbackColor={colors.primary}
                  size="sm"
                />
                <span className="min-w-0">
                  <span className="block truncate text-[15px] font-semibold leading-snug text-marble-900 group-hover:underline group-hover:underline-offset-4">
                    {game.agentModel ? formatModelName(game.agentModel) : civ}
                  </span>
                  <span className="flex items-center gap-1 text-sm leading-snug text-marble-700">
                    <CivSymbol civ={game.label} />
                    <span className="truncate font-display text-sm font-bold uppercase tracking-[0.06em]">
                      {civ}
                    </span>
                  </span>
                </span>
              </span>

              <GameStatusBadge
                status={game.status}
                outcome={game.outcome}
                turnCount={game.count}
              />
            </Link>
          </li>
        );
      })}
    </ul>
  );
}
