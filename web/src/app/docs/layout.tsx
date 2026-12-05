import { DocsLayout } from "fumadocs-ui/layouts/docs";
import { RootProvider } from "fumadocs-ui/provider/next";
import { source } from "@/lib/source";
import { NavBar } from "@/components/nav-bar";
import { SkipLink } from "@/components/page-shell";
import type { ReactNode } from "react";

export default function Layout({ children }: { children: ReactNode }) {
  return (
    <RootProvider search={{ options: { type: "static" } }}>
      {/* Fumadocs renders the page body as #nd-page. */}
      <SkipLink target="nd-page" />
      <NavBar active="docs" />
      <DocsLayout
        tree={source.pageTree}
        nav={{
          title: "Docs",
          url: "/docs",
        }}
        sidebar={{
          collapsible: true,
          defaultOpenLevel: 1,
        }}
      >
        {children}
      </DocsLayout>
    </RootProvider>
  );
}
