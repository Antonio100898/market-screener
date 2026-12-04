# From filing to screen: how company data is stored and calculated

Short answer: we keep the original filing files unchanged, turn them once into one
normalized JSON document per company (the "snapshot"), calculate every figure and
ratio ahead of time, and publish them as numbered releases in PostgreSQL. The API
only reads, filters and sorts. Prices are laid over the release every minute. The
browser calculates a small set of display-only figures from what the API sends.

```
SEC / EDINET filings
   │ 1. download (daily refresh)
   ▼
Raw files on disk + fixed copies in S3            (unchanged source bytes)
   │ 2. normalize + derive (engine, Python)
   ▼
SQLite snapshot: one JSON per company, no prices  (figures, ratios, provenance)
   │ 3. export: add today's price
   ▼
dashboard.json rows (priced)                      (checked: regress + audit)
   │ 4. publish: release N in PostgreSQL
   ▼
PostgreSQL release: snapshot + display row + query columns + assumed-zero view
   │ 5. live prices every minute (P-22)
   ▼
live_market overlay  ──►  6. API /api/v1 (reads, filters, sorts)  ──►  7. Browser
```

## 1. What we download and keep

Every file is kept exactly as received, on disk (`~/.cache/graham-screener/`) and as
a content-addressed copy in S3. PostgreSQL lists each copy (`evidence_artifact`) and
where and when it was seen (`source_item`, `source_observation`).

| Source | What we keep | Used for |
|---|---|---|
| SEC Company Facts API | `companyfacts_<CIK>.json`: every XBRL fact the company tagged, with tag, value, unit, period, form, accession, filed date | All statement figures |
| SEC DERA quarterly data | `dimensioned_<CIK>.json`: facts tagged by segment or class | Share classes, figures only reported per class |
| Filing XBRL instances | `filing_shares_<CIK>.json` + the instance files | Exact share counts per class (P-21 sums classes) |
| Inline XBRL statements | `sec-inline/` manifests and documents | Foreign filers whose statements Company Facts lacks |
| Annual report main document | `covers/<accession>/primary/<document>`; cover tags (`dei:TradingSymbol`, `dei:Security12bTitle`, by share class) parsed into SQLite `security_cover` | Which security the ticker prices; receipt ratio read from the class title (AMRN: 1 ADS = 20 shares) |
| SEC ticker list | `company_tickers.json` | P-20: only tickers SEC maps to the company |
| SEC daily index | read each day, not kept as data | Which companies filed; triggers a re-download |
| EDINET reports | `edinet/<document>.zip`: the full annual report archive | Japanese statement figures (P-19) |
| EDINET parse | `companyfacts_E#####.json` rebuilt from the archives | Same shape as SEC facts, with `JP-AR` form |
| Yahoo | weekly price history (SQLite `price_history`), FX history (`fx_history`), live quotes | Prices only, never statement figures |

## 2. Engine: one normalized snapshot per company (Python, `normalize.py`, `sync.py`)

The engine reads the retained files, never the internet. It runs again only when a
company's files change or the engine version rises (now 203). Output: SQLite
`snapshot` row = one JSON document per company. It contains no price.

What the snapshot holds:
- **Normalized figures** in one common naming, US-GAAP and IFRS mapped to the same
  names: revenue, net income, diluted EPS, shares, equity, debt parts, cash, current
  assets and liabilities, goodwill, intangibles, operating cash flow, capital spending,
  dividends, equity awards.
- **Provenance for every figure** (`sources`): tag, form, accession, filed date,
  period end. Stale facts (over 400 days older than the balance sheet) are dropped.
- **Ten-year history** per fiscal year (`annual_eps`, `annual_revenue`, ...).
- **Calculated values**: trailing 12-month figures (estimates for new listings,
  P-21), book value, tangible book and net current assets per share, margins, ROE,
  NOPAT ROIC, RONTA, debt/equity, owner earnings, dividend series, Return Quality
  inputs, management holdings (P-18).
- **Disclosures**: pending newer filing (`data_pending`), open questions
  (`prose_gaps`), assumptions used.

Missing stays missing: no figure is filled with zero here.

## 3. Export: add the price (`sync.export`)

For each company the export adds the day's quote and calculates everything that
needs a price: P/E, P/TBV, dividend yield, price statistics (52-week high and low,
3- and 5-year ranges), FX conversion, the yearly ratios priced at each fiscal
year-end close, and the company profile. Prices older than 450 days against the
figures withhold P/E and P/TBV. Result: `dashboard.json`, one row per company.

Before anything ships, the gate checks it: `regress` recomputes the changed
companies and compares every field; `audit` checks every shown number against the
filing it names and every ratio against its own arithmetic.

## 4. Publish: a numbered release in PostgreSQL (`retained_release.py`)

A release is a frozen set of companies. Nothing in it changes afterwards.

| Table | One row per | Holds |
|---|---|---|
| `issuer`, `security` | company / listed security | SEC CIK or EDINET code; the priced security |
| `company_snapshot` | company version | The snapshot JSON (no price) and its engine version |
| `company_snapshot_artifact` | snapshot × file | Which retained files built it |
| `data_release` | release | Release number, time, parent |
| `release_company` | company in a release | Which snapshot version the release uses |
| `release_company_projection` | company in a release | The full display row (priced), the assumed-zero view, and query columns |
| `release_company_source`, `_lineage` | company in a release | The source filings behind it |
| `release_company_exit` | company leaving | Why it left (for example P-20) |
| figure history tables | figure change | Old and new value, cause, sources (P-09) |

Calculated at publish, stored in the projection:
- **Query columns** for filtering and sorting: price and market cap in USD, P/E,
  3-year P/E, dividend yield, distance from 52-week high, Return Quality, net-net
  flag, sector, exchange, index memberships, search text.
- **Return Quality score**: needs every company, because it ranks each against all.
- **Assumed-zero view**: the company detail with absent figures set to zero and
  marked; a year without any report stays empty ("-").

## 5. Live prices every minute (`live_prices.py`, P-22)

While a market is open, the backend reads Yahoo quotes (20 tickers per request) and
re-prices each company whose price moved, with the export's own steps. It stores
only the changed fields in `live_market`. The view `company_projection_live` lays
them over the release rows. A company is live-priced only if it re-prices exactly
to its release row at the release price (10,121 of 10,121 priced companies today).

## 6. API (`/api/v1`, FastAPI) — reads only

No financial calculation at request time. The API:
- filters, sorts and pages the query columns in SQL (`/companies`);
- returns a company's display row or assumed-zero view (`/companies/{id}`), plus its
  freshness: newest filing used, filings checked through, pending filing;
- returns revisions and figure history, facets, the S&P 500 reference median P/E,
  the data status (release, last refresh, live prices).

## 7. Browser (Next.js) — display-only calculations

The browser does not recalculate P/E, P/TBV, market cap or Return Quality; it shows
the API's values. It calculates only these, from fields in the row:

| Shown | Calculated as |
|---|---|
| P/B (current) | price ÷ book value per share |
| P/S (current) | price × shares ÷ trailing revenue (else the newest year's revenue) |
| Current ratio (current) | current assets ÷ current liabilities |
| Total capitalisation | price × shares + debt |
| Working capital / debt | (current assets − current liabilities) ÷ debt |
| Equity award overhang | equity awards ÷ shares |
| 3-year P/E in the detail | price ÷ average EPS of the three newest fiscal years |
| Owner earnings trend and growth | from the yearly owner-earnings series |
| EPS evidence labels | count of positive EPS years |
| Quote status | how old the price is |
| "*" marks | which shown values rest on an assumed zero |
| Intrinsic value (DCF) tool | from the inputs the user types |

Yearly ratios in the history table come from the engine (step 2) and export (step 3);
only the "now" column of the few ratios above is worked out in the browser.

## Example: Apple's P/E

1. Apple files its 10-K; the SEC daily index lists it; the refresh downloads Apple's
   Company Facts.
2. The engine reads diluted EPS facts and builds trailing EPS, with source
   `us-gaap:EarningsPerShareDiluted`, 10-K, accession 0000320193-26-000026.
3. Export divides the day's price by trailing EPS: P/E. The audit checks the EPS
   against the filing and the division.
4. Publish stores the row and puts P/E in the query column, so the screen can sort
   and filter by it.
5. Each minute while the market is open, the new price gives a new P/E in
   `live_market`.
6. The API returns the row with the live P/E and price time; the browser shows it.
