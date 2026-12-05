"use client";

import Link from "next/link";
import { ArrowUpRight } from "lucide-react";
import { ThemeToggle } from "./theme-toggle";
import { PAPER_URL } from "@/lib/site-links";

export type NavSection = "home" | "about" | "docs" | "games" | "leaderboard";

interface NavBarProps {
  active: NavSection;
}

const LINKS: { href: string; label: string; section: NavSection }[] = [
  { href: "/civbench", label: "CivBench", section: "leaderboard" },
  { href: "/games", label: "Games", section: "games" },
  { href: "/about", label: "About", section: "about" },
  { href: "/docs", label: "Docs", section: "docs" },
];

const link =
  "inline-flex min-h-11 items-center whitespace-nowrap text-[15px] transition-colors";

/**
 * One nav for the whole site. On a phone the wordmark and theme toggle share
 * the first row and the links get a row of their own, so nothing wraps.
 */
export function NavBar({ active }: NavBarProps) {
  return (
    <header className="shrink-0 border-b border-marble-300 bg-marble-50">
      <div className="mx-auto flex max-w-5xl flex-wrap items-center gap-x-8 px-4 sm:flex-nowrap sm:px-6">
        <Link
          href="/"
          aria-current={active === "home" ? "page" : undefined}
          className={`brand-glow inline-flex min-h-11 items-center whitespace-nowrap font-wordmark text-[15px] font-bold uppercase tracking-[0.08em] transition-colors hover:text-gold-dark ${
            active === "home" ? "text-gold-dark" : "text-marble-800"
          }`}
        >
          civ6-mcp
        </Link>

        <div className="ml-auto sm:order-last">
          <ThemeToggle />
        </div>

        <nav
          aria-label="Main"
          className="-mt-1 w-full border-t border-marble-300/60 sm:mt-0 sm:w-auto sm:border-t-0"
        >
          <ul className="flex flex-wrap items-center gap-x-3.5 min-[360px]:gap-x-5 sm:gap-x-6">
            {LINKS.map(({ href, label, section }) => (
              <li key={href}>
                <Link
                  href={href}
                  aria-current={active === section ? "page" : undefined}
                  className={`${link} ${
                    active === section
                      ? "font-semibold text-gold-dark"
                      : "text-marble-700 hover:text-marble-900"
                  }`}
                >
                  {label}
                </Link>
              </li>
            ))}
            <li>
              <a
                href={PAPER_URL}
                target="_blank"
                rel="noopener noreferrer"
                className={`${link} gap-0.5 text-marble-700 hover:text-marble-900`}
              >
                Paper
                <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
                <span className="sr-only">(opens in a new tab)</span>
              </a>
            </li>
          </ul>
        </nav>
      </div>
    </header>
  );
}
