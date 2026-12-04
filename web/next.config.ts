import { createMDX } from "fumadocs-mdx/next";
import type { NextConfig } from "next";
import { execSync } from "node:child_process";

function gitDescribe(): string {
  try {
    return execSync("git describe --tags --always", { encoding: "utf-8" }).trim();
  } catch {
    return "dev";
  }
}

// `next build` writes plain files to out/ for Cloudflare. `next dev` keeps the
// local-only API routes (route.local.ts) that read ~/.civ6-mcp from disk.
const isBuild = process.argv.includes("build");

const nextConfig: NextConfig = {
  devIndicators: false,
  output: isBuild ? "export" : undefined,
  pageExtensions: isBuild
    ? ["tsx", "ts", "mdx"]
    : ["local.ts", "tsx", "ts", "mdx"],
  images: { unoptimized: true },
  env: {
    NEXT_PUBLIC_GIT_VERSION: gitDescribe(),
  },
  // Response headers live in public/_headers.
};

const withMDX = createMDX();

export default withMDX(nextConfig);
