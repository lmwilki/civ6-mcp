"use client";

import dynamic from "next/dynamic";
import { Suspense } from "react";
import { useParams, useSearchParams, useRouter } from "next/navigation";
import { Download } from "lucide-react";
import { PageShell } from "@/components/page-shell";
import { AdmissibilityBadge } from "@/components/admissibility-badge";
import { TooltipProvider } from "@/components/ui/tooltip";
import { GameDiaryView } from "@/components/game-diary-view";
import { CivSymbol } from "@/components/civ-icon";
import { getVictoryTypeMeta, statusColor } from "@/components/game-status-badge";
import { useDiarySummary } from "@/lib/use-diary";
import type { GameOutcome } from "@/lib/diary-types";
import { SkeletonBlock } from "@/components/skeleton";

const StrategicMap = dynamic(
  () => import("@/components/strategic-map").then((m) => m.StrategicMap),
  { ssr: false, loading: () => <SkeletonBlock className="h-[600px] w-full" /> },
);

type Tab = "diary" | "map";

const BLOB_BASE = process.env.NEXT_PUBLIC_BLOB_BASE_URL;

/** Who played and how it ended, resolved at build time from the game list. */
export interface GameHeading {
  model: string | null;
  civ: string | null;
  leader: string | null;
  outcome: GameOutcome | null;
}

function TabButton({ tab, active, label, setTab }: { tab: Tab; active: Tab; label: string; setTab: (t: Tab) => void }) {
  return (
    <button
      role="tab"
      id={`tab-${tab}`}
      aria-selected={active === tab}
      aria-controls={`tabpanel-${tab}`}
      onClick={() => setTab(tab)}
      className={`min-h-11 border-b-2 px-4 py-2 text-[15px] transition-colors ${
        active === tab
          ? "border-gold-dark font-semibold text-gold-dark"
          : "border-transparent text-marble-700 hover:text-marble-900"
      }`}
    >
      {label}
    </button>
  );
}

function resultText(outcome: GameOutcome | null, status: "live" | "completed" | undefined, lastTurn: number) {
  if (outcome) {
    const victory = `${getVictoryTypeMeta(outcome.victoryType).label} victory`;
    return outcome.result === "victory"
      ? { text: `${victory}, turn ${outcome.turn}`, color: statusColor("victory") }
      : { text: `Defeated on turn ${outcome.turn}`, color: statusColor("defeat") };
  }
  if (status === "live") return { text: `Live, turn ${lastTurn}`, color: statusColor("live") };
  return null;
}

const metaLink =
  "inline-flex min-h-8 items-center gap-1.5 text-marble-700 underline-offset-4 transition-colors hover:text-marble-900 hover:underline";

/** The ?tab= switch. useSearchParams needs a Suspense boundary in a static export,
 *  so it lives here and the heading above it stays in the exported HTML. */
function GameTabs({ slug, filename }: { slug: string; filename: string }) {
  const searchParams = useSearchParams();
  const router = useRouter();
  const rawTab = searchParams.get("tab");
  const tab: Tab = rawTab === "spatial" || rawTab === "map" ? "map" : "diary";

  const setTab = (t: Tab) => {
    const url = t === "diary" ? `/games/${slug}` : `/games/${slug}?tab=${t}`;
    router.replace(url);
  };

  return (
    <>
      <div className="shrink-0 border-b border-marble-300 bg-marble-50">
        <div className="mx-auto flex max-w-5xl px-2 sm:px-4" role="tablist" aria-label="Game views">
          <TabButton tab="diary" active={tab} label="Diary" setTab={setTab} />
          <TabButton tab="map" active={tab} label="Map" setTab={setTab} />
        </div>
      </div>
      {tab === "diary" ? (
        <div role="tabpanel" id="tabpanel-diary" aria-labelledby="tab-diary" className="flex min-h-0 flex-1 flex-col">
          <GameDiaryView filename={filename} />
        </div>
      ) : (
        <div role="tabpanel" id="tabpanel-map" aria-labelledby="tab-map" className="flex min-h-0 flex-1 flex-col">
          <StrategicMap gameId={slug} />
        </div>
      )}
    </>
  );
}

export function GameDetail({ heading }: { heading?: GameHeading }) {
  const params = useParams<{ slug: string }>();
  const slug = params.slug;
  const filename = `diary_${slug}.jsonl`;

  const { runId, evalFiles, evalTrack, gitDescribe, admissible, excludeReason, status, outcome, turnCount } =
    useDiarySummary(filename);
  const logUrl = BLOB_BASE && runId ? `${BLOB_BASE}/runs/${runId}/log.jsonl` : null;
  const evalUrl =
    BLOB_BASE && runId && evalFiles && evalFiles.length > 0
      ? `${BLOB_BASE}/runs/${runId}/${evalFiles[evalFiles.length - 1]}`
      : null;

  // The live summary wins; the build-time heading fills in until it arrives.
  const result = resultText(outcome ?? heading?.outcome ?? null, status, turnCount);

  return (
    <PageShell active="games" footer={false}>
      <main className="flex min-h-0 flex-1 flex-col">
        {/* Who played, how it ended, and the run's records. */}
        <div className="shrink-0 bg-marble-50">
          <div className="mx-auto max-w-5xl px-4 pt-4 pb-2 sm:px-6 sm:pt-5">
            <h1 className="flex flex-wrap items-baseline gap-x-2 text-xl leading-tight text-marble-900 sm:text-2xl">
              {heading?.model ? (
                <>
                  <span className="font-semibold">{heading.model}</span>
                  {heading.civ && (
                    <>
                      <span className="text-marble-600">playing</span>
                      <span className="inline-flex items-center gap-1.5 self-center font-display text-lg font-bold uppercase tracking-[0.06em] sm:text-xl">
                        <CivSymbol civ={heading.civ} className="h-5 w-5" />
                        {heading.civ}
                      </span>
                    </>
                  )}
                </>
              ) : (
                <span className="font-semibold">Game diary</span>
              )}
            </h1>

            <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-0.5 text-sm text-marble-700">
              {heading?.leader && (
                <span className="font-display text-sm font-bold uppercase tracking-[0.08em]">
                  {heading.leader}
                </span>
              )}
              {result && (
                <span className="inline-flex items-center gap-1.5">
                  <span aria-hidden="true" className="h-2 w-2 rounded-full" style={{ backgroundColor: result.color }} />
                  {result.text}
                </span>
              )}
              {runId && (
                <TooltipProvider>
                  <span className="inline-flex items-center gap-1.5">
                    <span className="font-mono text-xs">{runId}</span>
                    <AdmissibilityBadge
                      admissible={admissible}
                      excludeReason={excludeReason}
                      status={status}
                      evalTrack={evalTrack}
                    />
                  </span>
                </TooltipProvider>
              )}
              {evalTrack && evalTrack !== "civbench_standard" && (
                <span className="rounded-sm bg-marble-200 px-1.5 py-0.5 text-xs font-semibold uppercase tracking-wider text-marble-700">
                  {evalTrack === "development" ? "Dev" : evalTrack}
                </span>
              )}
              {gitDescribe && <span className="font-mono text-xs">{gitDescribe}</span>}
              {logUrl && (
                <a href={logUrl} target="_blank" rel="noopener noreferrer" className={metaLink}>
                  <Download className="h-3.5 w-3.5" aria-hidden="true" />
                  Turn log
                </a>
              )}
              {evalUrl && (
                <a href={evalUrl} target="_blank" rel="noopener noreferrer" className={metaLink}>
                  <Download className="h-3.5 w-3.5" aria-hidden="true" />
                  Eval log
                </a>
              )}
            </div>
          </div>

        </div>

        <Suspense>
          <GameTabs slug={slug} filename={filename} />
        </Suspense>
      </main>
    </PageShell>
  );
}
