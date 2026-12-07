# Backend structure check (2026-12-07)

Owner decisions 2026-12-07: the `api/` folder is renamed `backend/`. The web API
lives in `backend/screener/api/`. Unused files are removed.

Done: `api/` is now `backend/`. Five web API files moved to `backend/screener/api/`
(`api.py` became `app.py`; the server starts with `screener.api.app:app`).
`dera_ab.py` and the empty `screener/screens/` folder were removed. The other
groups below are not moved yet.

Done 2026-12-07 (second step): group 3 moved to `screener/storage/`, group 5 to
`screener/checks/` (commands are now `python -m screener.checks.audit`, `.regress`,
`.quick`, `.gate`, `.coverage`).

Done 2026-12-07 (third step): group 9 moved to `screener/research/`. Its web
routes stay in `screener/api/`.

This file checks every file in the backend against the code: what it does, who
uses it, and which group it belongs to.

How it was checked: a script read each module's docstring, size and imports
(`uses` / `used by`), and searched tests, `Makefile`, CI, `local/` and docs for
other callers.

## Groups, checked against the code

Line counts are in brackets. A module listed under one group may be used by
others; the group is where its main job belongs.

### 1. Web API (`backend/screener/api/`, moved)
- `app.py` (was `api.py`): the starting point. It creates the FastAPI app, starts and
  stops background work, adds middleware, plugs in the routers and serves the built UI.
- `routes/routes.py`: the app's own routes (companies, sync, tracked, portfolio,
  crypto, company dashboard, `dashboard.json`, config, health) and their helpers.
- `auth.py` [39]: write protection when the app is not on localhost.
- `company_query_api.py` [284]: public company query routes.
- `research_api.py` [144]: private research routes.
- `research_run_api.py` [121]: research run lifecycle routes.

`company_query_schema.py` [94] stays out of this folder. It defines database
tables used by publication, live prices and migrations, so it belongs with
`postgres.py` (group 7).

### 2. Sources: fetch and parse filings and prices (`sources/`, already a folder)
`edgar`, `edinet`, `edinet_mapper`, `inline_xbrl`, `sec_json`, `sec_submission`,
`statements`, `cover`, `dera`, `insiders`, `jpx`, `indexes`, `filing_shares`,
`prices`, `crypto`, `parsed_cache`.
Problem: `sources/edinet.py` and `sources/edinet_mapper.py` import `normalize`,
and `sources/edgar.py` imports `source_files`. Sources should not reach up into
the engine.

### 3. Storage of raw files (`screener/storage/`, moved)
- `source_files.py` [148]: stores source files once by checksum, with an index.
- `object_store.py` [167]: local or S3 file store.
- `storage_config.py` [86]: storage settings.
- `artifacts.py` [112]: stored artifacts in object store and Postgres.

### 4. Engine: filings to figures (local SQLite path)
- `normalize.py` [9,988]: Company Facts to snapshot. Largest file in the project.
- `models.py` [590]: shared data model.
- `balance.py` [91], `pricestats.py` [90], `profiles.py` [121], `sectors.py` [122].
- `evidence.py` [331]: collects inputs for one filer.
- `filing_corrections.py` [72] + `data/filing_corrections.json`.
- `store.py` [1,135]: local SQLite store.
- `sync.py` [3,861]: derive and export, main command line.
- `payload.py` [46]: reads dashboard rows.
- `jobs.py` [230]: one background sync at a time.
- `workers.py` [83]: how many processes the machine can run.
- `assumed_view.py` [183]: company detail with absent figures as zero.
- `portfolio.py` [419]: portfolio accounting.

### 5. Checks (proving a change) (`screener/checks/`, moved)
- `audit.py` [2,869], `regress.py` [269], `quick.py` [258] + `data/quick_check.json`,
  `gate.py` [201], `coverage.py` [957].

### 6. Shared data in Postgres: ingest
- `postgres.py` [958]: connection and tables.
- `sec_ingestion.py` [4,370], `sec_inventory_plan.py` [1,113], `edinet_ingestion.py` [1,072],
  `automatic_ingestion.py` [281].
- `source_observations.py` [1,318], `source_validity.py` [210], `company_availability.py` [223].
- `captured_assembly.py` [588], `captured_metadata.py` [212], `market_captures.py` [280].
- `primary_input_plan.py` [424], `primary_input_transport.py` [970], `complete_input_plan.py` [485],
  `complete_accounting.py` [145], `exact_annual.py` [334], `figure_history.py` [2,442].
- `company_import.py` [696]: imports SQLite evidence into Postgres.
- `shared_companies.py` [885].

### 7. Shared data in Postgres: publish releases
- `company_query_schema.py` [94], `publication.py` [669], `display_publication.py` [475], `primary_plan_publication.py` [130],
  `retained_release.py` [549], `company_projection.py` [316], `company_queries.py` [913],
  `live_prices.py` [286].

### 8. Jobs and schedule
- `durable_jobs.py` [1,065], `job_runtime.py` [395]: Postgres job queue.
- `refresh.py` [396]: daily refresh, the full checked run, then a new release.

### 9. Private research and workspaces (`screener/research/`, moved)
- `workspaces.py` [218], `workspace_config.py` [83], `research_runs.py` [231],
  `research_tools.py` [66] (used only by tests).

### Other folders
- `migrations/` (28): Alembic database schema changes 0001–0026. Stays as is.
- `tests/` (194): 127 test files flat, `integration/` (61, need Postgres), `fixtures/` (6).
- Top files: `AGENTS.md`, `alembic.ini`, `conftest.py`, `pytest.ini`, `requirements.txt`.

## Findings

1. **Two data paths live side by side.** Group 4 (local SQLite: `store`, `sync`)
   and groups 6–7 (Postgres releases) do overlapping jobs. They are linked through
   `company_import`, `assumed_view` and `sync`. The folder layout should show this
   split. Whether one path should go away is a product decision, not part of this
   move.
2. **Import loops.** `sec_ingestion`, `captured_assembly`, `figure_history`,
   `shared_companies` and `primary_input_transport` import each other in a circle.
   `models` ↔ `figure_history` and `api` ↔ `assumed_view` also loop. Moving files
   does not break these, but folders will not untangle them.
3. **Unused files.** Removed: `dera_ab.py` (no callers, no tests) and the empty
   `screener/screens/` folder. Every `sources/` file is used (a first pass missed
   imports written as `from .sources import X`). `research_tools.py` is used only
   by tests but kept: it is the start of the checked app tools the research agent
   must use (`product/personal-research.md`).
4. **Command-line entry points** (`python -m screener.X`): `sync`, `audit`,
   `regress`, `quick`, `gate`, `coverage`, `refresh`, `retained_release`,
   `company_import`, and `sources.edinet` (CI). Moving them changes
   these commands in `Makefile`, CI and docs.
5. **Rename cost.** Python imports use `screener.…`, not the folder name, so the
   rename `api/` → `backend/` did not change imports. About 55 tracked files named
   the `api/` path: `Makefile`, both CI workflows, `.gitignore`, `share.sh`,
   `share.ps1`, `README.md`, `AGENTS.md`, `CLAUDE.md`, `decisions.md`, 3 docs,
   `local/baseline.py`, `local/download.py`, `web/next.config.js`,
   `web/vite.config.js`, a web test, 6 engine files and about 30 Python tests.
