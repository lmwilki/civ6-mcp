/** Outbound links and share metadata used across the site. */

export const GITHUB_URL = "https://github.com/lmwilki/civ6-mcp";

export const PAPER_URL = "https://arxiv.org/abs/2609.02459";

/**
 * Default social card (og:image / twitter:image). A static file in public/,
 * because the site is exported as plain files. Regenerate it together with
 * the hero poster: see scripts/capture-hero-images.mjs.
 */
export const SHARE_IMAGE = {
  url: "/og-image.png",
  width: 1200,
  height: 630,
  alt: "Map replay of an LLM agent playing a full game of Civilization VI",
};
