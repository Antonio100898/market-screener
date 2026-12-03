# Frontend runtimes

Next.js is the frontend. The Vite app remains as a fallback that reads `dashboard.json`; the Next.js app never requests that file. Both reuse the same React components and proxy data requests to FastAPI.

## Next.js locally

Start the existing FastAPI service separately, then run from `web/`:

```sh
npm ci
npm run dev:next
```

Open http://127.0.0.1:3000 for the public introduction, or http://127.0.0.1:3000/dashboard for the screener, tracked companies and portfolio. The dashboard is client-rendered and excluded from indexing.

For a production build and server:

```sh
npm run build:next
npm run start:next
```

`SCREENER_API_ORIGIN` selects FastAPI's origin; the default is http://127.0.0.1:8000. Set it before starting development. Set it before both building and starting production: Next records external rewrites in the build. It is a server variable, not a browser secret. Keep API credentials in the existing token flow.

Both Next scripts bind to localhost. `npm run dev:next -- --port 3001` selects another frontend port. Production needs a Next server; its output is not copied into FastAPI's static directory.

## Vite fallback

`npm run dev`, `npm run build`, and `npm run preview` retain their existing behavior. `make dev` still uses Vite. `make build` still creates FastAPI's static UI. They use the same `SCREENER_API_ORIGIN` and proxy route list.

`npm test` checks the existing financial/display helpers and both proxy configurations. No financial calculation owner moved to Next.js.

## Public page types

`/stocks` reads bounded identity-only API pages; `/stocks/ABT` renders a strict, release-pinned company snapshot through `/api/v1`. Missing evidence stays missing. Unsupported/unavailable APIs return 503; an absent ticker returns 404. No GET starts ingestion or derivation. Neither route forwards browser tokens or private workspace records.

Set `SCREENER_SITE_ORIGIN` to the local frontend URL before building and starting, for example `http://127.0.0.1:3001`; this controls canonical and sitemap URLs. Production must use its approved public origin after deployment approval.

`/blog`, `/guides`, and `/product` each include an authored local sample draft. Drafts and unverified company snapshots are noindex and excluded from the sitemap. The API currently reports source validity as NOT_ASSESSED. Company indexing awaits a verified publication-readiness contract; editorial indexing awaits publication approval. Robots rules do not replace access control on private routes.

## Dashboard data

`/dashboard` keeps the Vite screen's layout: Research, Tracked and Portfolio pages, the S&P 500 reference, filters, sorting and the company panel. It reads companies only through the FastAPI `/api/v1` query contract. Python supplies filtering, ordering, Return Quality, matching counts, facets and the S&P 500 reference; the browser loads 100 rows at a time. List, facets, reference and company detail use one published release. A new release restarts the current query; checks run on focus, reconnect, visibility and once a minute while visible. An incompatible API contract shows a reload button.

Tracked companies and the portfolio ledger come from FastAPI's `/tracked` and `/portfolio`. The Tracked page reads each tracked company from the shown release. Neither app offers manual ingestion controls: the server refreshes data on its own. Filters, search and sort are saved in this browser (`screener-view`, the same key as the Vite app) and survive a reload.

The company panel shows the zero-assumption view when the release has one, and a "Strict view" notice when it does not. It lists published revisions of the company's stored figures (`/companies/{id}/revisions`) and the captured figure history. A new listing's P/E and P/S name their year-to-date estimate basis.
