/**
 * The game that plays at the top of the home page.
 *
 * To feature a different game, change this one object, then regenerate the
 * still images that are tied to it (hero poster + social card):
 *
 *   see scripts/capture-hero-images.mjs
 *
 * Pick a completed game with map data and spatial (attention) data, ideally
 * one whose replay is stored inline (well under 1 MB) so it starts quickly.
 * The caption fields are written out here rather than queried, so the hero
 * text is in the exported HTML and never waits on the network.
 */
export const FEATURED_GAME = {
  /** Convex gameId, which is also the /games/<slug> page. */
  gameId: "babylon_stk_-1851106432_volcanic-vermil-ember-37",
  agentModel: "gemini-3.1-pro-preview",
  civ: "Babylon",
  leader: "Hammurabi",
  /** Shown on the final frame and in the caption. */
  victoryType: "Technology",
  finalTurn: 300,
  /** Final frame of the replay, attention overlay on. Shown until (and unless) the live replay takes over. */
  poster: {
    src: "/images/hero/featured-game.webp",
    srcSmall: "/images/hero/featured-game-800.webp",
    width: 1600,
    height: 887,
  },
  /**
   * CSS object-position for the map inside the hero frame. The frame crops
   * the world: at the sides on phones, at the top on short screens. This is
   * the point to hold on to (here: the agent's territory, low and a little
   * right of centre). Applies to both the poster and the live canvas, so
   * they always line up.
   */
  focus: "56% 100%",
} as const;

export const FEATURED_GAME_HREF = `/games/${FEATURED_GAME.gameId}`;
