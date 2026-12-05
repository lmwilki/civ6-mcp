import type { Metadata } from "next";
import { canonicalCivName, leaderDisplayName } from "@/lib/civ-registry";
import type { GameOutcome } from "@/lib/diary-types";
import { formatModelName } from "@/lib/model-registry";
import { SHARE_IMAGE } from "@/lib/site-links";
import { GameDetail, type GameHeading } from "./game-detail";

// Static export: one page per game, listed at build time. A game that first
// appears after a build has no page until the next build.
interface ListedGame {
  gameId: string;
  label?: string;
  leader?: string;
  agentModel?: string;
  outcome?: GameOutcome | null;
}

// Every page's params, metadata and heading read this list: fetch it once per build worker.
let gamesPromise: Promise<ListedGame[]> | null = null;
function listGames(): Promise<ListedGame[]> {
  gamesPromise ??= fetchGames();
  return gamesPromise;
}

async function fetchGames(): Promise<ListedGame[]> {
  const base = process.env.NEXT_PUBLIC_CONVEX_URL;
  if (!base) {
    // `next dev` reads games from disk through the local API, so any slug is allowed there.
    if (process.env.NODE_ENV !== "production") return [];
    throw new Error("NEXT_PUBLIC_CONVEX_URL is not set: a production build would export no game pages");
  }
  const res = await fetch(`${base}/api/query`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path: "diary:listGames", args: {}, format: "json" }),
  });
  if (!res.ok) throw new Error(`listGames failed: ${res.status}`);
  const games = ((await res.json()) as { value: ListedGame[] }).value;
  if (games.length === 0) throw new Error("listGames returned no games: refusing to export an empty site");
  return games;
}

export async function generateStaticParams() {
  return (await listGames()).map((g) => ({ slug: g.gameId }));
}

export async function generateMetadata(props: {
  params: Promise<{ slug: string }>;
}): Promise<Metadata> {
  const { slug } = await props.params;
  const game = (await listGames()).find((g) => g.gameId === slug);
  if (!game) return { title: "Game" };
  const who = game.agentModel ? formatModelName(game.agentModel) : "An LLM agent";
  const civ = game.label ? canonicalCivName(game.label) : "a civilization";
  const leader = game.leader ? ` under ${leaderDisplayName(game.leader)}` : "";
  const title = `${who} plays ${civ}`;
  const description = `Turn-by-turn replay of ${who} playing ${civ}${leader} in Civilization VI.`;
  // A page's openGraph/twitter replace the root layout's, so repeat the share image.
  return {
    title,
    description,
    openGraph: {
      type: "website",
      siteName: "civ6-mcp",
      title,
      description,
      images: [SHARE_IMAGE],
    },
    twitter: {
      card: "summary_large_image",
      title,
      description,
      images: [SHARE_IMAGE],
    },
  };
}

export default async function Page(props: { params: Promise<{ slug: string }> }) {
  const { slug } = await props.params;
  const game = (await listGames()).find((g) => g.gameId === slug);
  // Written into the exported HTML, so the page names its game before any data loads.
  const heading: GameHeading | undefined = game && {
    model: game.agentModel ? formatModelName(game.agentModel) : null,
    civ: game.label ? canonicalCivName(game.label) : null,
    leader: game.leader ? leaderDisplayName(game.leader) : null,
    outcome: game.outcome ?? null,
  };
  return <GameDetail heading={heading} />;
}
