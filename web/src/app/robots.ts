import type { MetadataRoute } from "next";

// Generated once at build time for the static export.
export const dynamic = "force-static";

export default function robots(): MetadataRoute.Robots {
  return {
    rules: {
      userAgent: "*",
      allow: "/",
    },
    sitemap: "https://civ6-mcp.lwilko.com/sitemap.xml",
  };
}
