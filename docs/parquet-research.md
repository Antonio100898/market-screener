# How experts store company financial data in Parquet (research, 2026-12-07)

Web research for the agent's Parquet tables. Each finding says what it means for
us. Most practical sources are tool authors or data vendors; treat their claims as
practice, not proof. The DuckDB guidance is the engine's own documentation.

## 1. Raw facts: one long table, one row per filed number

- SEC's own bulk "Financial Statement Data Sets" store one row per number in a `num`
  table (submission, tag, version, date, quarters covered, unit, segments,
  co-registrant, value), joined to a `sub` table with one row per filing. The
  "Notes" version adds note disclosures and is about ten times larger.
- The XBRL standards body's tabular format (xBRL-CSV, from the Open Information
  Model) is the same idea: each fact is a value plus its "dimensions": concept,
  entity, period, unit, and any extra breakdown (segment, member).
- EDINET gives the same thing for Japan: its API returns an official CSV per
  report (type=5) with element ID, context ID, unit and value. Cross-company use
  still needs a mapping step, as the element IDs differ.
- Open-source tools (`secfsdstools`) convert SEC's quarterly bulk files straight to
  Parquet and keep a small index on the side; `edgartools` returns facts as a data
  frame and maps lines to about 95 standard concepts.

**For us:** `raw_facts` should be one long table: company, filing (accession, form,
filed date), taxonomy, tag, unit, value, period start/end, fiscal year/period, and
dimensions (segment/member, consolidated or standalone for Japan). Sources:
SEC Company Facts, SEC quarterly data sets (they carry the segments Company Facts
lacks), EDINET archives. Keep tags as filed; do not normalize this table.

## 2. Normalized figures: store long, show wide

- Practitioners agree: store facts long (company, period, metric, value). A new
  metric is new rows, not a schema change. Turn it wide only for display or for
  maths that needs a grid.
- For AI agents that write SQL, research on text-to-SQL says the main error
  sources are huge schemas, very wide tables and cryptic column names. The fix that
  works in production (Kensho's FLINT, the "semantic layer" papers) is a small set
  of clear, documented views, plus a lookup of what each metric means.

**For us:** store `annual` long (company, fiscal year, figure, value, unit,
source). Give the agent a few wide views with plain names for the common
questions (`companies` with current figures; an `annual_wide` view with one row
per company-year), and a `figures` dictionary table: name, meaning, unit, how it
is computed, when it may be missing or estimated. `describe` reads from it.

## 3. Restatements: keep every version, stamp each with its filing date

- Standard data sets keep only the latest number, so history silently changes
  when a company restates; backtests then "see the future". Experts stamp each
  number with the date it became public (the filing date), not the period end.
- Keep both the first-reported value and the latest value; an amended filing
  (10-K/A, EDINET correction) adds a row, it never overwrites. An "as of date D"
  view keeps rows filed on or before D, then the latest per key.
- SEC's "frames" API returns only the latest value per period, so it is unfit for
  history. Q4 must be derived (annual minus Q1-Q3); quarterly cash flow is filed
  year-to-date.

**For us:** this matches P-09 (show changed numbers, old and new values, the
source). Every row in `raw_facts` and `annual` carries `filed` and `accession`;
`annual` also carries `first_reported_value` and a `restated` flag. Withdrawn
EDINET filings are dropped (P-19).

## 4. File layout (DuckDB's own guidance)

- File size 100 MB to 10 GB; row groups of 100,000 to 1,000,000 rows; at least
  as many row groups as query threads.
- Sort each file by the columns queries filter on most, so DuckDB skips row groups.
- zstd compression for data written once and read many times.
- Hive-style folders (`key=value/`) let DuckDB skip whole files on a filter;
  avoid many small files.

**For us:** one folder per release: `release=<id>/`. Small tables (`companies`,
`figures`, `sources`) are one file each. `annual` is one file, sorted by company
then year. `raw_facts` (tens of millions of rows) is split by source and filing
year (`raw_facts/source=sec/year=2024/`), sorted by company, tag, period end.
zstd everywhere.

## Sources

- [SEC Financial Statement Data Sets](https://www.sec.gov/data/financial-statement-data-sets) and [Financial Statement and Notes Data Sets](https://www.sec.gov/data-research/financial-statement-notes-data-sets)
- [Getting SEC EDGAR XBRL data (Ian Gow, DuckDB/Parquet workflow)](https://iangow.github.io/notes/published/getting_dera_notes.html)
- [secfsdstools project](https://hansjoergw.github.io/sec-fincancial-statement-data-set) and [its Parquet configuration](https://socket.dev/pypi/package/secfsdstools)
- [EdgarTools XBRL API](https://edgartools.readthedocs.io/en/stable/api/xbrl/) and [standard concepts](https://edgartools.readthedocs.io/en/stable/xbrl/concepts/standardization/)
- [xBRL-CSV guidance (XBRL International)](https://www.xbrl.org/guidance/xbrl-csv/) and [mapping from the Open Information Model](https://www.xbrl.org/Specification/xbrl-csv/CR-2019-10-09/xbrl-csv-CR-2019-10-09.html)
- [Structuring Japanese securities report XBRL (edinetdb.jp)](https://edinetdb.jp/blog/xbrl-japan-securities-reports-structuring)
- [Long vs wide data (Wikipedia)](https://en.wikipedia.org/wiki/Wide_and_narrow_data), [tidy financial data (IBKR/Robot Wealth)](https://ibkrcampus.com/?p=63585), [long or wide data tables (IBM)](https://community.ibm.com/community/user/blogs/diane-reynolds/2018/07/26/data-tables-long-or-wide)
- [Towards Agentic Schema Refinement (semantic layer of views)](https://arxiv.org/html/2412.07786v1), [FLINT: text-to-SQL for complex financial data](https://arxiv.org/pdf/2610.03524), [FinAI Data Assistant](https://arxiv.org/html/2510.14162v1)
- [S&P: point-in-time vs lagged fundamentals](https://spglobal.com/content/dam/spglobal/mi/en/documents/general/sp-capitaliq-quantamental-point-in-time-vs-lagged-fundamentals.pdf), [Yale: look-ahead bias in standardized data](https://som.yale.edu/sites/default/files/2024-07/Re-Standardized%20Financial%20Statement%20Data.pdf)
- [As-reported vs restated data (Tradevo, vendor)](https://dev.to/tradevodata/as-reported-vs-restated-financial-data-why-the-difference-matters-for-backtesting-1big), [Building a point-in-time database from EDGAR (Tradevo, vendor)](https://dev.to/tradevodata/how-to-build-a-point-in-time-fundamentals-database-from-sec-edgar-and-when-not-to-2gn6)
- [SEC EDGAR API documentation (frames, bulk files)](https://www.sec.gov/page/sec-api-documentation)
- [DuckDB: file formats performance](https://duckdb.org/docs/preview/guides/performance/file_formats) and [Parquet tips](https://duckdb.org/docs/current/data/parquet/tips)
