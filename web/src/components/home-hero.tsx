"use client";

import dynamic from "next/dynamic";
import Link from "next/link";
import {
  Component,
  useCallback,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import { ArrowRight, Eye, FileText, Pause, Play } from "lucide-react";
import { GithubIcon } from "@/components/github-icon";
import { CONVEX_MODE } from "@/components/convex-provider";
import { CivSymbol } from "@/components/civ-icon";
import { LeaderPortrait } from "@/components/leader-portrait";
import { getVictoryTypeMeta } from "@/components/game-status-badge";
import { FEATURED_GAME, FEATURED_GAME_HREF } from "@/lib/featured-game";
import { formatModelName } from "@/lib/model-registry";
import { GITHUB_URL, PAPER_URL, PAPER_VENUE } from "@/lib/site-links";
import { EloStrip } from "@/components/model-leaderboard";

// pixi.js and the replay data are only fetched once the hero is on screen.
const HeroReplay = dynamic(() => import("./hero-replay"), { ssr: false });

/** If the replay has not started by then, stop saying it is loading. The poster stays. */
const LOAD_TIMEOUT_MS = 20_000;

const REDUCED_MOTION = "(prefers-reduced-motion: reduce)";

function subscribeReducedMotion(onChange: () => void) {
  const query = window.matchMedia(REDUCED_MOTION);
  query.addEventListener("change", onChange);
  return () => query.removeEventListener("change", onChange);
}

function subscribeVisibility(onChange: () => void) {
  document.addEventListener("visibilitychange", onChange);
  return () => document.removeEventListener("visibilitychange", onChange);
}

/** Renders nothing if the replay chunk or one of its queries throws; the poster underneath stays. */
class ReplayBoundary extends Component<
  { onError: () => void; children: ReactNode },
  { failed: boolean }
> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  componentDidCatch() {
    this.props.onError();
  }
  render() {
    return this.state.failed ? null : this.props.children;
  }
}

const chip =
  "rounded-sm border border-white/15 bg-black/65 whitespace-nowrap px-1.5 py-1 text-[11px] leading-none sm:px-2 text-white/90 sm:text-[13px]";

const secondaryButton =
  "inline-flex min-h-11 flex-1 items-center justify-center gap-2 sm:flex-none rounded-sm border border-marble-400 bg-marble-100 px-4 py-2 text-[15px] font-semibold text-marble-800 transition-colors hover:border-marble-500 hover:bg-marble-200";

export function HomeHero() {
  const game = FEATURED_GAME;
  const modelName = formatModelName(game.agentModel);
  const victory = `${getVictoryTypeMeta(game.victoryType).label} victory`;

  const frameRef = useRef<HTMLDivElement>(null);
  const [inView, setInView] = useState(false);
  const [seen, setSeen] = useState(false);
  const [range, setRange] = useState<{ initialTurn: number; maxTurn: number } | null>(null);
  const [turn, setTurn] = useState<number>(game.finalTurn);
  const [paused, setPaused] = useState(false);
  const [requested, setRequested] = useState(false); // reduced motion: the visitor pressed play
  const [failed, setFailed] = useState(false);
  const [timedOut, setTimedOut] = useState(false);

  const reducedMotion = useSyncExternalStore(
    subscribeReducedMotion,
    () => window.matchMedia(REDUCED_MOTION).matches,
    () => false,
  );
  const pageVisible = useSyncExternalStore(
    subscribeVisibility,
    () => document.visibilityState !== "hidden",
    () => true,
  );

  useEffect(() => {
    const el = frameRef.current;
    if (!el) return;
    const observer = new IntersectionObserver(
      ([entry]) => {
        setInView(entry.isIntersecting);
        if (entry.isIntersecting) setSeen(true);
      },
      { threshold: 0.2 },
    );
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  const wanted = !reducedMotion || requested;
  const mountReplay = CONVEX_MODE && seen && wanted && !failed;
  const liveRange = mountReplay ? range : null;
  const live = liveRange !== null;
  const playing = live && inView && pageVisible && !paused;
  const loading = mountReplay && !live && !timedOut;

  useEffect(() => {
    if (!mountReplay || live) return;
    const timer = setTimeout(() => setTimedOut(true), LOAD_TIMEOUT_MS);
    return () => clearTimeout(timer);
  }, [mountReplay, live]);

  const handleFail = useCallback(() => setFailed(true), []);

  // Until the replay is live, the frame shows the poster: the final turn.
  const shownTurn = live ? turn : game.finalTurn;
  const atEnd = !liveRange || turn >= liveRange.maxTurn;
  const progress = liveRange
    ? (turn - liveRange.initialTurn) / (liveRange.maxTurn - liveRange.initialTurn)
    : 1;

  return (
    <section
      aria-labelledby="home-hero-heading"
      className="mx-auto w-full max-w-5xl px-4 pt-6 sm:px-6 sm:pt-8"
    >
      {/* The page's one display statement, in the heading face at full contrast. */}
      <h1
        id="home-hero-heading"
        className="max-w-[22ch] font-display text-[clamp(2.25rem,4vw,3.25rem)] font-medium leading-[1.08] tracking-[-0.02em] text-balance text-marble-900 md:max-w-none"
      >
        LLM agents playing full games of Civilization VI,{" "}
        <em className="italic">one tool call at a time.</em>
      </h1>

      {/* The frame. Its box is set by CSS alone (aspect-ratio, capped so the
          caption stays in the first screen), so nothing moves as the replay
          loads; poster and canvas are both cropped to it with object-fit. */}
      <div
        ref={frameRef}
        data-hero-frame
        data-live={live ? "true" : "false"}
        data-turn={shownTurn}
        data-max-turn={liveRange?.maxTurn}
        className="relative mt-4 aspect-[4/3] max-h-[calc(100svh-29rem)] min-h-60 w-full overflow-hidden rounded-sm border border-marble-300 bg-[#1a1a2e] sm:mt-5 sm:aspect-[16/9]"
      >
        <picture>
          <source media="(max-width: 640px)" srcSet={game.poster.srcSmall} />
          <img
            src={game.poster.src}
            width={game.poster.width}
            height={game.poster.height}
            alt={`Map of the featured game on its final turn. Most of the world is dark; the lit region around ${game.civ} is what the model looked at.`}
            fetchPriority="high"
            decoding="async"
            className="absolute inset-0 h-full w-full object-cover"
            style={{ objectPosition: game.focus }}
          />
        </picture>

        {mountReplay && (
          <ReplayBoundary onError={handleFail}>
            <HeroReplay
              gameId={game.gameId}
              playing={playing}
              focus={game.focus}
              startAt={requested ? "start" : "end"}
              onReady={setRange}
              onTurn={setTurn}
              onFail={handleFail}
            />
          </ReplayBoundary>
        )}

        {/* The whole frame opens the interactive replay. */}
        <Link
          href={`${FEATURED_GAME_HREF}?tab=map`}
          aria-label={`Open the interactive map replay of ${modelName} playing ${game.civ}`}
          className="absolute inset-0 z-10 rounded-sm outline-offset-[-3px] focus-visible:outline-2 focus-visible:outline-gold-light"
        />

        <div
          data-hero-overlay
          className="pointer-events-none absolute inset-x-2 top-2 z-20 flex items-start justify-between gap-2 sm:inset-x-3 sm:top-3"
        >
          <span data-hero-chip className={chip}>
            Turn <span className="tabular-nums">{shownTurn}</span>
            {atEnd && <span className="text-gold-light"> · {victory}</span>}
          </span>
          {/* What the light on the map means. */}
          <span data-hero-chip className={`${chip} flex items-center gap-1.5`}>
            <Eye className="h-3 w-3" aria-hidden="true" />
            Lit where the model looked
          </span>
        </div>

        <div
          data-hero-overlay
          className="absolute bottom-3 left-2 z-20 sm:bottom-4 sm:left-3"
        >
          {live ? (
            <button
              type="button"
              onClick={() => setPaused((p) => !p)}
              aria-label={paused ? "Play replay" : "Pause replay"}
              className={`${chip} flex h-8 w-8 items-center justify-center !p-0 transition-colors hover:bg-black/80 focus-visible:outline-2 focus-visible:outline-gold-light`}
            >
              {paused ? (
                <Play className="h-3.5 w-3.5" aria-hidden="true" />
              ) : (
                <Pause className="h-3.5 w-3.5" aria-hidden="true" />
              )}
            </button>
          ) : reducedMotion && CONVEX_MODE && !failed && !timedOut ? (
            <button
              type="button"
              onClick={() => setRequested(true)}
              disabled={loading}
              className={`${chip} flex h-8 items-center gap-1.5 !px-2.5 transition-colors hover:bg-black/80 focus-visible:outline-2 focus-visible:outline-gold-light disabled:opacity-70`}
            >
              <Play className="h-3.5 w-3.5" aria-hidden="true" />
              {loading ? "Loading replay" : "Play replay"}
            </button>
          ) : null}
        </div>

        <div
          data-hero-overlay
          aria-hidden="true"
          className="pointer-events-none absolute inset-x-0 bottom-0 z-20 h-0.5 bg-white/10"
        >
          <div
            className="h-full bg-gold"
            style={{ width: `${Math.round(progress * 1000) / 10}%` }}
          />
        </div>
      </div>

      {/* Who is playing, and where to go next. */}
      <div className="mt-4 flex flex-col gap-4 md:flex-row md:items-center md:justify-between">
        <div className="flex min-w-0 items-center gap-3">
          <LeaderPortrait
            leader={game.leader}
            agentModel={game.agentModel}
            size="lg"
          />
          <div data-hero-caption className="min-w-0">
            <p className="flex flex-wrap items-center gap-x-1.5 text-base leading-snug text-marble-900">
              <span className="font-semibold">{modelName}</span>
              <span className="text-marble-700">playing</span>
              <span className="inline-flex items-center gap-1 font-semibold">
                <CivSymbol civ={game.civ} />
                {game.civ}
              </span>
            </p>
            <p className="mt-0.5 text-[15px] leading-snug text-marble-700">
              {victory} on turn {game.finalTurn}.
            </p>
          </div>
        </div>

        <div className="flex shrink-0 flex-wrap gap-2">
          <Link
            href={FEATURED_GAME_HREF}
            className="inline-flex min-h-11 w-full items-center justify-center gap-2 rounded-sm sm:w-auto border border-gold/40 bg-gold/10 px-4 py-2 text-[15px] font-semibold text-gold-dark transition-colors hover:bg-gold/20"
          >
            See the full game
            <ArrowRight className="h-4 w-4" aria-hidden="true" />
          </Link>
          <a
            href={PAPER_URL}
            target="_blank"
            rel="noopener noreferrer"
            className={secondaryButton}
          >
            <FileText className="h-4 w-4" aria-hidden="true" />
            Paper
            <span className="border-l border-marble-400 pl-2 text-sm font-medium text-marble-700">
              {PAPER_VENUE}
            </span>
          </a>
          <a
            href={GITHUB_URL}
            target="_blank"
            rel="noopener noreferrer"
            className={secondaryButton}
          >
            <GithubIcon className="h-4 w-4" />
            GitHub
          </a>
        </div>
      </div>

      {/* The benchmark, straight under the game it measures. */}
      <div className="mt-8 border-t border-marble-300 pt-5">
        <div className="flex flex-wrap items-baseline justify-between gap-x-6 gap-y-1">
          <h2 className="section-head">Which LLM plays Civ best?</h2>
          <Link
            href="/civbench"
            className="inline-flex min-h-11 items-center gap-1.5 text-[15px] font-semibold text-gold-dark underline-offset-4 hover:underline sm:min-h-0"
          >
            Full leaderboard
            <ArrowRight className="h-4 w-4" aria-hidden="true" />
          </Link>
        </div>
        <p className="mt-1 text-[17px] leading-snug text-marble-800">
          CivBench Elo ratings from full games against the game&apos;s
          built-in AI.
        </p>
        <div className="mt-2">
          <EloStrip />
        </div>
      </div>
    </section>
  );
}
