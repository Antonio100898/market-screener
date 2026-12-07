# Engine reads filings from storage (plan)

Owner decision 2026-12-05 (approach 2): the engine asks storage for a company's
source file instead of opening a file in its cache folder. On this Mac storage is
`local/` (compressed files plus an index); in the cloud it is S3 plus PostgreSQL.

Done when: `derive` for every company runs with no cache folder, every source file
is read by checksum from storage, and `regress --all` shows no change in computed
figures against a baseline made by today's code.

## Today

The engine opens about 15 kinds of file in `~/.cache/graham-screener/` by path.
About 20 modules build those paths themselves (the EDINET archive path in 7 places).

Raw files (exact source bytes, or close to them):

| Kind | Today's path | Source |
|---|---|---|
| SEC Company Facts | `companyfacts_{cik}.json` | data.sec.gov companyfacts (saved re-encoded, not byte-exact) |
| SEC ticker list | `company_tickers.json` | sec.gov/files (re-encoded) |
| SEC filing list | not saved; fetched each time | data.sec.gov submissions |
| Main filing document | `covers/{accn}/primary/{doc}` | EDGAR Archives |
| Inline-XBRL filing package | `sec-inline/accessions/{accn}/{doc}` | EDGAR Archives |
| Share-count instance | `filing-shares/{cik}/{accn}/{doc}` | EDGAR Archives |
| SEC quarterly data set | `dera_{q}.zip` | sec.gov/files/dera |
| Insider data set | `insiders_{q}.zip` | sec.gov |
| EDINET archive | `edinet/{doc}.zip` | EDINET API |
| EDINET daily list | `edinet/lists/{date}.json` (only `results`, re-encoded) | EDINET API |

Files our code builds from those (derived):

| Kind | Today's path | Built from |
|---|---|---|
| EDINET company bundle | `companyfacts_E{code}.json` (same name pattern as SEC facts) | EDINET archives and lists |
| Dimension sidecar | `dimensioned_{cik}.json` | quarterly data sets |
| Share-count records | `filing_shares_{cik}.json` | share-count instances |
| Inline-XBRL manifest | `sec-inline/current/{cik}.json` | filing packages |
| Parsed EDINET cache | `edinet-parsed/.../{sha}.pickle` | one archive (speed only) |
| Assumed-view cache | `assumed-derived/{cik}.pickle` | derive result (speed only) |

Change detection in `refresh.py` and `assumed_view.py` compares file size and
modification time; `EdgarClient._cached` re-downloads after 24 hours.

## Target shape

One owner, `source_files`, used by every reader and writer:

- `put(kind, key, data, url, company, filing, form, filed)`: stores exact bytes by
  checksum and records them in the index.
- `get(kind, key)`: the latest stored bytes, checked by checksum, or missing.
- `list(kind, company)`: what is stored for a company (replaces folder globs and the
  manifest and share-count record files).

Backends: local = `LocalObjectStore` + SQLite index shaped like the cloud tables
`source_item` / `source_observation` / `evidence_artifact`; cloud = the existing
`ImmutableObjectStore` (S3) + those PostgreSQL tables.

- Raw files go to storage, byte-exact (Company Facts and the ticker list stop being
  re-encoded).
- Derived files stop being source files: the EDINET bundle and the manifests are
  built from stored raw files and the index when read; the two speed caches stay as
  disposable caches keyed by checksum. The dimension sidecar is kept as a derived
  object in storage, keyed by the quarterly data sets it came from (rebuilding it
  scans every quarter).
- Change detection uses checksums from the index, not file times. No 24-hour expiry:
  a source changes only when a new version is stored.
- Fetching: the engine's own fetch paths write through `source_files`.
  `local/download.py` duplicates those fetches today; it becomes a thin command that
  calls them (one copy of each fetch).

## Steps

1. Baseline: before any switch, today's code derives the ~200 hard companies
   (`backend/screener/data/quick_check.json`) from a cache folder filled from `local/`.
   Kept as the comparison point.
2. `source_files` with the local backend; the existing `local/data/index.db` rows
   move into it.
3. Raw readers switch: Company Facts, ticker list, filing list, main documents,
   EDINET archives and lists. Quick check against the baseline.
4. Derived files: EDINET bundle and manifests from storage, sidecar as a derived
   object, checksum change detection. Quick check.
5. Writers: engine fetch paths and `local/download.py` share one fetch; the missing
   kinds (quarterly and insider data sets, filing packages, share-count instances)
   are downloaded into storage.
6. Full proof: `derive` for every company, `regress --all`, `audit --all`.
7. Cloud backend on S3 + PostgreSQL (later, same interface).

## Decided

2026-12-05 owner: the backend code (`LocalObjectStore`, the SQLite index) moves into
`backend/screener`; `local/` keeps the download command and the data folder `local/data/`.
