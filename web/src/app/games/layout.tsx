import type { Metadata } from "next";

export const metadata: Metadata = {
  // Game pages set their own title; the template keeps the site name on them.
  title: { default: "Games", template: "%s · civ6-mcp" },
  description:
    "Browse CivBench game sessions with filtering by model, scenario, and outcome",
};

export default function GamesLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return children;
}
