# Decisions and work

This file records owner decisions and open work for this project. Add each decision
the moment it is taken, as a dated line. Product requirements (P-xx) stay in
`product.md`.

## Decisions

- 2026-12-04: All work and commits go directly on `main`. No feature branches.
- 2026-12-04: Old plans, handoffs and tracked run logs in `local/` removed from git
  (commit `89e445e`). `local/` is ignored; its files stay on disk.
- 2026-12-04: `api/screener/data/filing_corrections.json` stays. Each entry corrects
  how a company's machine-readable facts differ from its own printed filing, and
  cites that filing. It adds no data from outside SEC or EDINET filings, so it does
  not break the 2026-12-03 "SEC and EDINET filings only" rule.
- 2026-12-04: Ticker, class title and exchange come from the tags in each annual
  report's main filing document (not SEC's rendered cover page, not the monthly
  bulk data set, which runs up to a month late). Data must be current the day a
  report is filed. Older companies whose latest annual report has no saved main
  document get it downloaded once. Security type and receipt ratio still come from
  the class title text.
- 2026-12-04: Data architecture. All historical filings are downloaded and kept in
  S3. All data is stored per company in PostgreSQL. A cloud job keeps downloading
  new filings and extracts, normalizes and stores them. Reading order: tags first,
  then figures; raw text only for data that has no structured form.
- 2026-12-04: Remove cover pages R1-R3 from SEC ingestion. Read a later filing's
  ticker change from its cover tags, not its text. All work runs on this Mac; no
  Windows machine.
- 2026-12-04: Local storage lives in `local/` in the repo: tracked code that
  stores and reads source files compressed (gzip per file, read in memory), as the
  local alternative to PostgreSQL and S3. Data stays only on each machine, in
  `local/data/` (git-ignored). Old run folders moved to `local/data/old-runs/`.
- 2026-12-05: The engine reads filings from storage, not from a cache folder
  (approach 2). It asks storage for a company's file; on this Mac storage is
  `local/` with its index, in the cloud S3 with PostgreSQL. One copy of each
  filing, every read checked by checksum. Proof: `regress --all` shows no change
  in computed figures. The kinds of files the engine reads but the download does
  not keep yet are added to the download.
- 2026-12-05: Agent tables are Parquet files queried with DuckDB (as in
  `docs/agent-data-tools.md`). Owner asked why; answered: column reads, no server,
  same file later in S3.
- 2026-12-07: Rename the `api/` folder to `backend/`. The web API code goes in
  `backend/screener/api/` (the `screener` package stays). Remove unused files.
  Check of every file and what moved: `docs/backend-structure-check.md`.
- 2026-12-07: Move the checks (`audit`, `regress`, `quick`, `gate`, `coverage`) into
  `screener/checks/` and file storage (`source_files`, `object_store`,
  `storage_config`, `artifacts`) into `screener/storage/`.
- 2026-12-07: Keep the workspace and research code (`workspace_config`,
  `workspaces`, `research_runs`, `research_tools`, research routes); no legacy
  folder. Target product: a UI where a user sees all companies, opens a company's
  details and filters companies, plus an AI agent that works in the user's own
  workspace. The four files move into `screener/research/`.
- 2026-12-07: The routes in `api/app.py` move to `api/routes/routes.py`; `app.py`
  stays the app's starting point.
- 2026-12-07: All remaining flat modules move into folders: `engine/`, `ingest/`,
  `publish/`, `db/`, `scheduler/`. Layout: `docs/backend-structure-check.md`.
- 2026-12-07: Tests move next to their code: each folder in `backend/screener/`
  gets its own `tests/`. Shared helpers stay in `backend/tests/helpers.py`.

## Current work

- Engine reads from storage (decision 2026-12-05). Plan with 7 steps:
  `docs/source-storage-plan.md`. 2026-12-05 owner: storage code (object store and
  file index) moves into `api/screener`; `local/` keeps the download command and
  `local/data/`.
  2026-12-05 progress: step 1 done (`local/baseline.py`, saved in
  `local/data/baseline-2026-12-05.json`: 178 quick-check companies; 17 more are no
  longer on SEC's ticker list). Step 2 done (`api/screener/storage/source_files.py`,
  `LocalObjectStore` in `object_store.py`). Step 3 mostly done: Company Facts,
  ticker list, filing lists, main documents, EDINET lists and archives are read
  and written through storage; EDINET company facts are built from stored
  archives (no `companyfacts_E*.json`); `local/download.py` uses the engine's
  clients. Same results on all 178 (later 177: E00327 since got 11 older reports
  from the history download, so its inputs changed). Tests moved to storage
  fixtures; tests use their own empty storage (`api/conftest.py`). Full suite:
  3,989 passed, 1 failed (the old Mac `workers.py:36` failure).
  Behaviour changes to note: a withdrawn EDINET correction now restores the
  report it replaced at once (before: only after `edinet-rebuild`); a new
  EDINET report whose derive is not "ok" stays stored and enters the facts at
  the next rebuild (before: never merged).
  Step 4 done in code: DERA quarters and per-company sidecars, filing-share
  instances, Inline-XBRL files and manifests, insider data sets all in storage;
  `refresh.py` and `assumed_view.py` compare stored checksums, not file times.
  Engine-built files (sidecar, manifest) are stored as kinds `dera_sidecar` and
  `inline_manifest` with `derived:` URLs. Storing the same bytes again makes
  them the newest version (fixes A->B->A and a refetch loop after 24 h).
  Step 5: `local/download.py --only datasets` downloads the quarterly data
  sets (2009 on) and insider data sets (2016 on). Filing-share instances and
  Inline-XBRL packages come from the engine's own steps (they need the
  company database), so they arrive when the engine runs.
  Cloud import (`company_import.py`, `retained_release.py`) reads storage too.
  Full suite: 3,992 passed, 1 failed (old Mac failure). Quick-check: 177 of
  178 same (E00327 explained). Next: step 6, a full engine run on this Mac
  from storage, compared with today's engine on the same stored files.
  Open items: integration tests `test_company_import_storage.py` and
  `test_refresh_storage.py` (skipped without Postgres/S3) still use the old
  cache paths; a corrupted stored file raises `ObjectVerificationError`
  (RuntimeError), which Inline-XBRL reuse checks do not catch (they stop
  loudly instead of refetching); `audit()` keeps an unused `cache` argument.
- Agent data tools, step 1: per-release read-only tables (`companies`, `annual`,
  `sources`, `raw_facts`) plus the `describe` and `query` tools, 50 rows and about
  4,000 tokens per result. Design: `docs/agent-data-tools.md`. State: proposed,
  waiting for owner go.

- Cover tags from the main filing document (decision 2026-12-04). Done on this Mac:
  `cover.securities` reads the tags from the main document; the cover step
  (`sync.py`), SEC ingestion, company import and evidence use it; cover-page
  parsing removed. `python -m screener.engine.sync cover --every` re-reads every company's
  cover from its main document and downloads the ones not yet kept (the one-time
  download for older companies). Checked: 12 real filings give the same tickers,
  titles and ratios as the cover pages; live run on ZLAB, GOOGL, AMRN; full test
  suite as before. No engine version bump: derivation code is unchanged.
  Also done: SEC ingestion no longer downloads cover pages R1-R3; a later filing's
  ticker change is read from its cover tags (8-K), and from text only for filings
  that carry no cover tags (6-K, 8-A, F-3, S-3). Next: load the data on this Mac,
  run `cover --every`, then the gated full run. State: waiting for local data.

- Local storage (decision 2026-12-04). `local/object_store.py` (owner approved):
  the local stand-in for S3, compressed. `local/download.py`: downloads SEC and
  EDINET source files into it, with an index in `local/data/index.db`. Trial: 3 SEC
  and 2 EDINET companies. Owner approved; committed ed930a1.
  2026-12-05: latest-report download done: 7,956 SEC companies, 6,356 main
  documents, 6,965 Company Facts; 3,659 EDINET archives. 36.7 GB downloaded,
  5.3 GB stored. 9 files failed (6 SEC server errors, 2 SEC files from 2000-2001
  not found, 1 EDINET timeout); a rerun retries them.

## Deferred

- Agent data tools, later steps: workspace files, `company` and `source`,
  `run_python` sandbox, MCP server and sign-in, switching off the old HTTP API.
- Open questions in `docs/agent-data-tools.md`: result caps, workspace storage
  limit, agent model and hosting (P-15), the web screen's future.
- Python test fails on Mac: `api/screener/engine/workers.py:36` uses `SC_AVPHYS_PAGES`,
  which macOS lacks (`tests/test_audit.py`).
- Web test `test/publicRender.test.mjs` fails: the `next` package is not installed
  locally.
- `cover.is_common_equity_security` treats "Capital Stock" as not common equity.
  No harm for Alphabet (GOOGL is priced; share count covers all classes), but a
  company whose only listed class is named "Capital Stock" would be left out.
  Count affected companies on the machine that holds the covers, then fix.
- Test inputs moved from `local/` to `api/tests/fixtures/` (2026-12-04): untracking
  `local/` had left 4 test files reading missing inputs.

- `normalize._class_member` matches a class title's words to share-class member
  names to pick a class's share count, and `_CELL_RAN_ON` cleans titles damaged
  by the old cover-page reader. The cover tags now give the exact class member;
  use it directly under the tags-first rule.
- Integration tests write proof files into `local/*.json`
  (`api/tests/integration/`); with `local/` tracked they now land beside the code.
  Point them at `local/data/`.
