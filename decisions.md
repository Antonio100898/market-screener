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

## Current work

- Agent data tools, step 1: per-release read-only tables (`companies`, `annual`,
  `sources`, `raw_facts`) plus the `describe` and `query` tools, 50 rows and about
  4,000 tokens per result. Design: `docs/agent-data-tools.md`. State: proposed,
  waiting for owner go.

- Cover tags from the main filing document (decision 2026-12-04). Done on this Mac:
  `cover.securities` reads the tags from the main document; the cover step
  (`sync.py`), SEC ingestion, company import and evidence use it; cover-page
  parsing removed. `python -m screener.sync cover --every` re-reads every company's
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
  and 2 EDINET companies. State: download script waiting for owner review.

## Deferred

- Agent data tools, later steps: workspace files, `company` and `source`,
  `run_python` sandbox, MCP server and sign-in, switching off the old HTTP API.
- Open questions in `docs/agent-data-tools.md`: result caps, workspace storage
  limit, agent model and hosting (P-15), the web screen's future.
- Python test fails on Mac: `api/screener/workers.py:36` uses `SC_AVPHYS_PAGES`,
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
