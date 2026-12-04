import type { Metadata } from "next";
import { Suspense } from "react";
import { GameDetail } from "./game-detail";

// Static export: one page per known game, listed at build time. A game that
// appears after the last build is served by the Worker's fallback shell.
interface ListedGame {
  gameId: string;
  label?: string;
  leader?: string;
  agentModel?: string;
}

async function listGames(): Promise<ListedGame[]> {
  const base = process.env.NEXT_PUBLIC_CONVEX_URL;
  if (!base) return [];
  const res = await fetch(`${base}/api/query`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path: "diary:listGames", args: {}, format: "json" }),
  });
  if (!res.ok) throw new Error(`listGames failed: ${res.status}`);
  const body = (await res.json()) as { value: ListedGame[] };
  return body.value;
}

export async function generateStaticParams() {
  const games = await listGames();
  return [{ slug: "_" }, ...games.map((g) => ({ slug: g.gameId }))];
}

export async function generateMetadata(props: {
  params: Promise<{ slug: string }>;
}): Promise<Metadata> {
  const { slug } = await props.params;
  const game = (await listGames()).find((g) => g.gameId === slug);
  if (!game) return { title: "Game" };
  const who = game.agentModel ?? "An LLM agent";
  const civ = game.label ?? "a civilization";
  const title = `${who} as ${civ}`;
  const description = `Turn-by-turn replay of ${who} playing ${civ}${game.leader ? ` (${game.leader})` : ""} in Civilization VI.`;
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
