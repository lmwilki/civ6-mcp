import type { Metadata } from "next";
import { Suspense } from "react";
import { canonicalCivName, canonicalLeaderName } from "@/lib/civ-registry";
import { formatModelName } from "@/lib/model-registry";
import { GameDetail } from "./game-detail";

// Static export: one page per game, listed at build time. A game that first
// appears after a build has no page until the next build.
interface ListedGame {
  gameId: string;
  label?: string;
  leader?: string;
  agentModel?: string;
}

async function listGames(): Promise<ListedGame[]> {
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
  const leader = game.leader ? ` under ${canonicalLeaderName(game.leader)}` : "";
  const title = `${who} plays ${civ}`;
  const description = `Turn-by-turn replay of ${who} playing ${civ}${leader} in Civilization VI.`;
  return { title, description, openGraph: { title, description } };
}

export default function Page() {
  // useSearchParams (the ?tab= switch) needs a boundary in a static export.
  return (
    <Suspense>
      <GameDetail />
    </Suspense>
  );
}
