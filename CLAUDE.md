# Market Screener

## Product authority

Read `product.md` before any work and the linked `product/*.md` documents for all
affected areas. These are the owner's highest-priority product requirements in
this repository. Identify affected decision IDs, preserve them, and verify the
result before claiming completion. Proposals, code, and tests do not authorize
overriding them. Obtain an explicit owner decision for conflicts and record the
approved change. Follow `AGENTS.md` for the full repository workflow and gates.

Owner decision 2026-11-23: Graham criteria tests removed; the product shows ratios
and evidence only. Keep the UI as it is and remove code and payload fields it does not use.

Covers US-listed SEC filers and TSE-listed EDINET filers, from primary XBRL filings
with per-figure provenance.

## Layout

```
backend/screener/   Python package. Layers: sources/ (SEC, EDINET, prices) ->
       engine/normalize.py (facts -> Snapshot) -> engine/sync.py (derive/export) -> api/ (FastAPI).
       engine/store.py: SQLite at ~/.cache/graham-screener/screener.db. Other folders:
       ingest/ and publish/ (Postgres data releases), db/ (Postgres tables), storage/
       (filing files), scheduler/ (jobs, daily refresh), checks/ (audit, regress, quick,
       gate), research/ (private workspaces and AI research runs).
web/   React SPA (Vite, no runtime deps beyond React). One fetch of dashboard.json,
       all filtering/sorting client-side.
```

## Invariants — do not break

- **Snapshots are stored price-free.** P/E and P/TBV are settled once, at export,
  by `sync.apply_price()`; `sync.ship_row()` is the one payload allowlist, used by
  export, regress and the company route.
- **Missing is never zero in evidence.** A figure with no evidence stays missing.
  Company detail uses the `?assume_absent_zero=true` view. Return
  Quality prefers measured inputs and excludes returns without positive capital.
  Unreported debt may be assumed zero with disclosure; validated estimated
  ROIC/RONTA receive 75% credit. Missing inputs earn no scoring credit. Keep their
  weights and apply the missing-penalty rules in `product/personal-research.md`.
- **Ingest incrementally and reconcile source changes.** New filings, verified
  corrections, withdrawals, and changed source responses follow
  `product/shared-data.md`. An existing filing ID does not prove unchanged content.
  Engine changes use retained evidence: bump `store.ENGINE_VERSION`, run
  `make derive`. Never refetch to fix a code bug.
- Routine derive/export recomputes every ticker-eligible snapshot and defers
  tickerless or preferred-only cache rows until they can enter the dashboard.
  `make derive-all` remains available for exhaustive cache maintenance.
- **Stale facts are missing facts.** Instant facts >400 days older than the
  balance sheet are dropped; fundamentals >450 days older than the quote withhold
  P/E and P/TBV.
- **Foreign forms require a coherent basis.** A current 20-F/40-F filer enters
  only when that annual filing carries a US-GAAP or standard IFRS balance sheet
  in one identifiable ISO currency and its current cover exactly matches the
  ticker to supported common equity. Depositary securities additionally require
  a positive filing-backed underlying-shares-per-receipt ratio. A USD quote is
  converted into the statement currency with an explicit current or fiscal-date
  FX rate; missing FX withholds price arithmetic rather than guessing.
- **Shared company data comes only from SEC and EDINET filings.** No
  company-specific import or hand-maintained source (owner decision 2026-12-03).

## Proving a change

Unit tests pin synthetic fixtures; they cannot tell you what a change did to
every real company. Two harnesses answer that, and both must be run after an engine
change — every defect this project has shipped was found by a one-off script, and
several of those scripts were themselves wrong.

```sh
make regress ARGS=--all        # every field of every row vs the shipped payload (default: 600-row sample)
make audit ARGS=--all          # every displayed number vs the fact it names (default: a spread)
make audit-filings             # ...and vs the statement the company published
```

`regress` calls exactly what `derive` calls — sidecar, cover ratio, export-time
enrichment — because omitting any of them invents differences. `audit` checks three
things a recomputation cannot: that a value matches the filing its own provenance
names, that computed figures are the arithmetic they claim, and that no figure is
assembled from components struck at different balance-sheet dates.

After each engine edit, run the quick check first; before release, the gated full
run. `make` is not available on the Windows machine; run from `backend/`:

```sh
.venv/Scripts/python -m screener.checks.quick   # ~200 hard companies (backend/screener/data/quick_check.json):
                                         # recompute, diff vs stored snapshots, offline audit; exit 1 on audit failure
.venv/Scripts/python -m screener.checks.gate [--accept changes.json] [--no-prices]
                                         # derive --every, regress --all, export a candidate, audit it;
                                         # replaces dashboard.json only if no unexplained change and audit is clean
                                         # (--no-prices checks only and never ships)
```

Run the gate in the background (`... > local/full-run.log 2>&1 &`); reports go to
`local/full-run-<time>/`. Worker counts follow free memory (`screener/engine/workers.py`);
`--workers N` overrides. Retained EDINET archives' parses are cached by content hash
in `~/.cache/graham-screener/edinet-parsed/`; it invalidates itself.

## Commands

```sh
make test      # pytest (backend/.venv) + node --test (web), both required green
make derive    # recompute dashboard-eligible snapshots after an engine change
make derive-all # recompute every cached snapshot, including deferred filers
make export    # live prices + rebuild dashboard.json (python -m screener.engine.sync export [--no-prices] [--out FILE])
python -m screener.checks.quick   # seconds-long check of an engine change (from backend/)
python -m screener.checks.gate    # gated full run: derive, regress, export candidate, audit, then ship
make dev       # API :8000 + Vite :5173
```

## Conventions

- Python tests in `backend/screener/<folder>/tests/` next to their code (shared helpers in
  `backend/tests/helpers.py`), JS tests in `web/test/` (`node --test`, zero deps).
- Every extracted figure carries provenance (tag, form, accession, period end);
  new figures must too.
- Disclose rather than guess: when a number rests on an assumption or a weaker
  tag, say so in the payload (`assumptions`, notes), don't silently proceed.
