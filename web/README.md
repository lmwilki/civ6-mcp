This is a [Next.js](https://nextjs.org) project bootstrapped with [`create-next-app`](https://nextjs.org/docs/app/api-reference/cli/create-next-app).

## Getting Started

First, run the development server:

```bash
npm run dev
# or
yarn dev
# or
pnpm dev
# or
bun dev
```

Open [http://localhost:3000](http://localhost:3000) with your browser to see the result.

You can start editing the page by modifying `app/page.tsx`. The page auto-updates as you edit the file.

This project uses [`next/font`](https://nextjs.org/docs/app/building-your-application/optimizing/fonts) to automatically optimize and load [Geist](https://vercel.com/font), a new font family for Vercel.

## Learn More

To learn more about Next.js, take a look at the following resources:

- [Next.js Documentation](https://nextjs.org/docs) - learn about Next.js features and API.
- [Learn Next.js](https://nextjs.org/learn) - an interactive Next.js tutorial.

You can check out [the Next.js GitHub repository](https://github.com/vercel/next.js) - your feedback and contributions are welcome!

## Deploy

The site is a static export served by Cloudflare Workers static assets at
https://civ6-mcp.lwilko.com. There is no server: pages are plain files in
`out/`, and game data is read in the browser from Convex.

GitHub Actions deploys it (`.github/workflows/deploy-web.yml`):

- on every push to `main` that touches `web/`;
- every three hours, so new games get their pages;
- by hand: Actions, "Deploy website", "Run workflow".

Each run deploys the Convex functions, then builds and uploads the site.

The workflow reads the repository secrets `CLOUDFLARE_API_TOKEN` and
`CONVEX_DEPLOY_KEY`, and the repository variables `CLOUDFLARE_ACCOUNT_ID`,
`NEXT_PUBLIC_CONVEX_URL` and `NEXT_PUBLIC_BLOB_BASE_URL`.

To deploy from a local checkout instead:

```bash
NEXT_PUBLIC_CONVEX_URL=... NEXT_PUBLIC_BLOB_BASE_URL=... bun run deploy
```

`bun run deploy` runs `next build` and then `wrangler deploy` (see
`wrangler.jsonc`, which carries the production domain). Things to know:

- The build asks Convex for the list of games and writes one page per game.
  A game that first appears after a build has no page until the next deploy.
  The build fails rather than publish a site with no games.
- `next dev` keeps the two disk-reading API routes (`route.local.ts`) for
  watching a local game; they are left out of the export.
- Response headers are in `public/_headers`.
- Convex functions deploy with `bunx convex deploy`.
