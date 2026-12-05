import Link from "next/link";
import { ArrowRight } from "lucide-react";
import { PageShell } from "@/components/page-shell";
import { RecentGames } from "@/components/recent-games";
import { HomeHero } from "@/components/home-hero";
import { FEATURED_EXCERPT, FEATURED_GAME_HREF } from "@/lib/featured-game";
import { TOOL_COUNT } from "@/lib/site-links";

const moreLink =
  "inline-flex min-h-11 items-center gap-1.5 text-[15px] font-semibold text-gold-dark underline-offset-4 hover:underline";

/** One real plan from the featured game's diary, and the tool call that carried it out. */
function DiaryExcerpt() {
  const { plan, call } = FEATURED_EXCERPT;
  return (
    <figure className="mt-3">
      <dl className="space-y-4">
        <div>
          <dt className="text-sm text-marble-700">
            Turn <span className="tabular-nums">{plan.turn}</span>, the plan
          </dt>
          <dd className="mt-1">
            <blockquote className="font-serif text-xl italic leading-snug text-marble-900">
              &ldquo;{plan.text}&rdquo;
            </blockquote>
          </dd>
        </div>
        <div>
          <dt className="text-sm text-marble-700">
            Turn <span className="tabular-nums">{call.turn}</span>, the move
          </dt>
          <dd className="mt-1 overflow-x-auto rounded-sm border border-marble-300 bg-marble-100 px-3 py-2.5 font-mono text-[13px] leading-relaxed text-marble-800">
            <div className="whitespace-nowrap">
              {call.tool}({call.args})
            </div>
            <div className="whitespace-nowrap text-marble-700">
              <span aria-hidden="true">&rarr; </span>
              {call.result}
            </div>
          </dd>
        </div>
      </dl>
      <figcaption>
        <Link href={FEATURED_GAME_HREF} className={`${moreLink} mt-1`}>
          Read the diary
          <ArrowRight className="h-4 w-4" aria-hidden="true" />
        </Link>
      </figcaption>
    </figure>
  );
}

export default function LandingPage() {
  return (
    <PageShell active="home">
      <main className="flex-1">
        <HomeHero />

        <div className="mx-auto grid max-w-5xl gap-12 px-4 pt-10 pb-12 sm:px-6 lg:grid-cols-[minmax(0,1fr)_320px] lg:gap-16">
          <section aria-labelledby="project-head" className="min-w-0">
            <h2 id="project-head" className="section-head">
              civ6-mcp
            </h2>
            <p className="measure-lead mt-2 text-lg leading-relaxed text-marble-800">
              {`An MCP server that hands an LLM a live game of Civilization VI: ${TOOL_COUNT} tools to scout, build, trade and fight, all under the engine's own rules.`}
            </p>

            <h3 className="section-head mt-8">From the diary</h3>
            <DiaryExcerpt />
          </section>

          <section aria-labelledby="recent-head" className="min-w-0">
            <h2 id="recent-head" className="section-head mb-3">
              Recent games
            </h2>
            <RecentGames />
            <Link href="/games" className={`${moreLink} mt-1`}>
              All games
              <ArrowRight className="h-4 w-4" aria-hidden="true" />
            </Link>
          </section>
        </div>
      </main>
    </PageShell>
  );
}
