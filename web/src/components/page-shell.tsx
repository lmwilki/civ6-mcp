import { NavBar } from "./nav-bar";
import { GITHUB_URL, PAPER_URL } from "@/lib/site-links";

interface PageShellProps {
  active: "home" | "about" | "docs" | "games" | "leaderboard";
  turn?: number | null;
  footer?: boolean;
  children: React.ReactNode;
}

/** First stop for keyboard users: jumps past the nav to the page's content. */
export function SkipLink({ target = "content" }: { target?: string }) {
  return (
    <a
      href={`#${target}`}
      className="sr-only z-50 rounded-sm bg-marble-50 px-3 py-2 text-sm font-semibold text-marble-800 focus:not-sr-only focus:fixed focus:left-3 focus:top-3"
    >
      Skip to content
    </a>
  );
}

export function PageShell({
  active,
  turn,
  footer = true,
  children,
}: PageShellProps) {
  return (
    <div className="flex min-h-screen flex-col">
      <SkipLink />
      <NavBar active={active} turn={turn} />
      <div id="content" tabIndex={-1} className="flex min-h-0 flex-1 flex-col outline-none">
        {children}
      </div>
      {footer && (
        <footer className="border-t border-marble-300 px-6 py-4 text-center">
          <p className="text-sm text-marble-600">
            <a
              href={PAPER_URL}
              target="_blank"
              rel="noopener noreferrer"
              className="underline-offset-4 transition-colors hover:text-marble-800 hover:underline"
            >
              Paper
            </a>
            <span aria-hidden="true" className="mx-2">&middot;</span>
            <a
              href={GITHUB_URL}
              target="_blank"
              rel="noopener noreferrer"
              className="underline-offset-4 transition-colors hover:text-marble-800 hover:underline"
            >
              GitHub
            </a>
            <span aria-hidden="true" className="mx-2">&middot;</span>
            MIT License
            {process.env.NEXT_PUBLIC_GIT_VERSION && (
              <>
                <span aria-hidden="true" className="mx-2">&middot;</span>
                <span className="font-mono text-xs">{process.env.NEXT_PUBLIC_GIT_VERSION}</span>
              </>
            )}
          </p>
        </footer>
      )}
    </div>
  );
}
