# Backend layout (2026-12-07)

Owner decisions 2026-12-07: `api/` is renamed `backend/`; the Python package
`backend/screener/` is split into folders by job; unused files are removed.
The check of every file (what it does, who uses it) was done before the move.

## Folders in `backend/screener/`

| Folder | What it holds |
|---|---|
| `api/` | Web app. `app.py` is the starting point; `routes/routes.py` holds its routes; `company_query_api`, `research_api`, `research_run_api` add their own routes; `auth` checks the write token. |
| `sources/` | Fetch and parse SEC, EDINET, JPX and price data. |
| `engine/` | Filings to figures on the local SQLite path: `normalize`, `models`, `balance`, `evidence`, `profiles`, `sectors`, `pricestats`, `filing_corrections`, `store`, `sync` (derive and export), `payload`, `jobs`, `workers`, `assumed_view`, `portfolio`. |
| `ingest/` | Postgres ingest: SEC and EDINET ingestion, input plans, captured inputs, figure history, source observations and validity, company import, shared companies. |
| `publish/` | Postgres data releases: publication, display publication, retained release, company projection and queries, live prices. |
| `db/` | Postgres connection and tables (`postgres`, `company_query_schema`). |
| `storage/` | Filing files: `source_files`, `object_store`, `storage_config`, `artifacts`. |
| `scheduler/` | Postgres job queue (`durable_jobs`, `job_runtime`) and the daily `refresh`. |
| `checks/` | Proving a change: `audit`, `regress`, `quick`, `gate`, `coverage`. |
| `research/` | Private workspaces and AI research runs: `workspace_config`, `workspaces`, `research_runs`, `research_tools`. |
| `data/` | `filing_corrections.json`, `quick_check.json`. |
| `static/` | Built UI and `dashboard.json` (not in git). |

## Tests

Each folder has its own `tests/` with the tests for its code, including the
Postgres tests (named `*_storage.py` and `*_migration.py`) and their saved data
in `tests/fixtures/`. Shared helpers stay in `backend/tests/helpers.py`.
`backend/pytest.ini` lists every `tests/` folder, so tests can load helpers from
one another by name.

## Commands that changed

`python -m screener.engine.sync ...`, `screener.checks.audit`, `.regress`, `.quick`,
`.gate`, `.coverage`, `screener.scheduler.refresh`, `screener.publish.retained_release`,
`screener.ingest.company_import`. The server starts with `screener.api.app:app`.
`make` targets are unchanged.

## Findings from the check that remain

1. **Two data paths live side by side.** `engine/` (local SQLite) and `ingest/` +
   `publish/` (Postgres releases) do overlapping jobs. Whether one goes away is a
   product decision.
2. **Import loops.** `sec_ingestion`, `captured_assembly`, `figure_history`,
   `shared_companies` and `primary_input_transport` import each other in a circle;
   `models` and `figure_history` too. Folders do not untangle them.
3. **Sources reach into the engine.** `sources/edinet.py` and `sources/edinet_mapper.py`
   import `engine/normalize`.
