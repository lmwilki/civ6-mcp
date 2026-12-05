"use client";

import Link from "next/link";
import { ThemeToggle } from "./theme-toggle";
import { PAPER_URL } from "@/lib/site-links";

interface NavBarProps {
  active: "home" | "about" | "docs" | "games" | "leaderboard";
  turn?: number | null;
}

export function NavBar({ active, turn }: NavBarProps) {
  return (
    <header className="shrink-0 border-b border-marble-300 bg-marble-50">
      <div className="mx-auto grid max-w-5xl items-center px-4 py-3 sm:px-6 lg:grid-cols-[1fr_1px_340px]">
        {/* Left — civ6-mcp brand + project nav */}
        <div className="flex items-center gap-3 sm:gap-6 lg:pr-12">
          <Link href="/">
            <span
              className={`brand-glow font-display text-sm font-bold tracking-[0.08em] uppercase transition-all duration-300 hover:text-gold-dark ${
                active === "home" ? "text-gold-dark" : "text-marble-800"
              }`}
            >
              civ6-mcp
            </span>
          </Link>
          <nav aria-label="Main navigation" className="flex gap-4">
            <Link
              href="/about"
              className={`text-sm transition-colors ${
                active === "about"
                  ? "font-semibold text-gold-dark"
                  : "text-marble-600 hover:text-marble-700"
              }`}
            >
              About
            </Link>
            <Link
              href="/docs"
              className={`text-sm transition-colors ${
                active === "docs"
                  ? "font-semibold text-gold-dark"
                  : "text-marble-600 hover:text-marble-700"
              }`}
            >
              Docs
            </Link>
            {/* No room next to four links on a phone; the footer has it there. */}
            <a
              href={PAPER_URL}
              target="_blank"
              rel="noopener noreferrer"
              className="order-last hidden text-sm text-marble-600 transition-colors hover:text-marble-700 sm:inline lg:order-none"
            >
              Paper
            </a>
            <Link
              href="/games"
              className={`text-sm transition-colors lg:hidden ${
                active === "games"
                  ? "font-semibold text-gold-dark"
                  : "text-marble-600 hover:text-marble-700"
              }`}
            >
              Games
            </Link>
            <Link
              href="/civbench"
              className={`text-sm transition-colors lg:hidden ${
                active === "leaderboard"
                  ? "font-semibold text-gold-dark"
                  : "text-marble-600 hover:text-marble-700"
              }`}
            >
              CivBench
            </Link>
          </nav>
          <div className="flex-1 lg:hidden" />
          <div className="lg:hidden">
            <ThemeToggle />
          </div>
        </div>

        {/* Vertical divider */}
        <div className="hidden lg:block self-stretch bg-marble-300/50" />

        {/* Right — CivBench brand + bench nav */}
        <div className="hidden lg:flex items-center gap-3 sm:gap-6 pl-12">
          <Link href="/civbench">
            <span
              className={`font-display text-sm font-bold tracking-[0.08em] uppercase transition-colors hover:text-gold-dark ${
                active === "leaderboard" ? "text-gold-dark" : "text-marble-800"
              }`}
            >
              CivBench
            </span>
          </Link>
          <nav aria-label="Benchmark navigation" className="flex items-baseline gap-4">
            <Link
              href="/games"
              className={`text-sm transition-colors ${
                active === "games"
                  ? "font-semibold text-gold-dark"
                  : "text-marble-600 hover:text-marble-700"
              }`}
            >
              Games
            </Link>
            <Link
              href="/civbench"
              className={`text-sm transition-colors ${
                active === "leaderboard"
                  ? "font-semibold text-gold-dark"
                  : "text-marble-600 hover:text-marble-700"
              }`}
            >
              Leaderboard
            </Link>
          </nav>
          <div className="flex-1" />
          {turn !== null && turn !== undefined && (
            <span className="font-mono text-xs tabular-nums text-marble-600">
              Turn {turn}
            </span>
          )}
          <ThemeToggle />
        </div>
      </div>
    </header>
  );
}
