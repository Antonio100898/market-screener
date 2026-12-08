# Agent data tools (design for review)

## Goal

An AI agent screens, filters and computes over thousands of companies and returns
the winners, using as few tokens as possible. The data never flows through the
agent's context: the agent sends SQL or Python, the server runs it next to the data,
and only a small, capped result comes back. The same tools serve our own agent and
any MCP client.

Done when: an agent answers "rank all US and Japanese companies by X over 10 years,
give me the top 20 with sources" in a few tool calls, each result under a few
thousand tokens, with every winner's figures traceable to its filing.

## Data the agent can read (read-only, one set per release)

| Table | Rows | Content |
|---|---|---|
| `companies` | one per company | Identity, sector, exchange, ~150 current figures and ratios, live price fields, freshness |
| `annual` | company × fiscal year × figure | Ten years of normalized yearly figures and ratios |
| `sources` | company × figure | Filing behind each current figure: tag, form, accession, filed, period |
| `raw_facts` | every filed fact | Every XBRL fact as the company filed it (SEC and EDINET): taxonomy, tag, unit, value, period, form, accession, filed, dimensions. **Not normalized**: tags, units and periods differ from company to company |

Normalized tables come only from checked releases. Prices come from the
`company_market` table (one row per company, updated every minute). Format: column files (Parquet) queried with DuckDB, rebuilt per release.

## Tools

| Tool | Does | Returns |
|---|---|---|
| `query(sql, save_as?)` | DuckDB SQL over the tables and workspace files | CSV, at most N rows; with `save_as`, writes a file and returns row count + first rows |
| `run_python(code)` | Locked sandbox: pandas, DuckDB, the tables and workspace files loaded | What the script prints, capped |
| `list_files()`, `view_file(name, rows, offset)` | Browse workspace files | Names and sizes; a few rows as CSV |
| `company(ticker, fields)` | One company's chosen figures | CSV |
| `source(ticker, figure)` | Where a figure came from | Filing, tag, period, link |

## Data guide (replaces a `describe` tool)

The agent never has to ask what the data means: a fixed guide tells it, every
session, the same way. It lists every table, every column and every figure with
its exact meaning, unit, currency and when it is missing or estimated. Raw facts
are marked as not normalized.

- **Generated, not hand-written.** Each release builds the guide from the
  `figures` table, so it cannot disagree with the data it describes. A figure
  without an entry fails the export.
- **Where it goes.** Our agent's system prompt, and the `query` tool's description,
  because MCP clients read tool descriptions, not our prompt. Same text in both.
- **Size.** About 3,000 to 4,000 tokens; cached by the model provider.

Each figure entry states the definition precisely, so the agent cannot guess.
Examples:

| Figure | Entry |
|---|---|
| `pe` | Price / trailing-twelve-month diluted EPS. Never forward. Empty when TTM EPS is zero or negative, or when the figures are more than 450 days older than the price. Same currency on both sides, so exchange rates do not affect it. |
| `return_on_equity` | Net income attributable to the parent / average common equity (start and end of the fiscal year), in %. 12.3 means 12.3%. Empty when equity is not positive. |
| `nopat_roic` | Operating income after a normalized tax rate / average invested capital, in %. `basis = estimated` when an input was assumed; such values earn 75% credit in Return Quality. |
| `revenue` | Annual revenue as filed, in the company's reporting currency; `value_usd` converts it at the fiscal year-end rate. |

## Prices: one market table

Before 2026-12-07 the release stored price, market value, P/E and yield, the release JSON
repeated them, and `live_market` stored them again as columns and a JSON patch;
a view laid live over release. The live loop also kept the USD/JPY rate from
release export (`publish/live_prices.py:129`), so USD values of Japanese companies
drifted with the yen. Built as `company_market` (migration 20261207_0027).

Plan:
1. The release is price-free, like company snapshots already are.
2. One market table, one row per company: quote price and time, quote currency,
   USD rate and its time, USD price, USD market value, P/E, P/TBV, dividend yield,
   P/E on 3-year EPS, net-net flag.
3. Release export writes the first row; the live loop updates it, fetching the
   exchange rates (`USDJPY=X` and others) in the same cycle as the quotes.
4. The API and the agent join to it. The agent's Parquet stores prices only in the
   company's own currency; the `query` tool exposes the market table (about 10,600
   rows plus rates, refreshed each minute) and USD is computed at query time.
5. Price-dependent values stay computed by the engine's pricing rules (for
   example P/E withheld on stale figures), not by SQL.

Done when: the API returns the same answers as before for every company, except
USD values now follow the current rate; release tables hold no price; no price
figure is stored twice.

## Rules on every result

- CSV by default (names once, empty for missing); columnar JSON only for nested values.
- Caps on rows, cell length and number precision; a truncation note names the file
  that holds the full result.
- Shared data is read-only; the agent writes only its own workspace (P-07, P-10).
- Sandbox: no network, time and memory limits, no access outside the workspace and
  the release tables.

## MCP

The tools above are the MCP server's tools. MCP adds sign-in for remote clients and
per-user limits on calls and compute.

## The existing API

Owner decision 2026-12-03: data is read only through these tools, by our agent and
the MCP server. The current HTTP API (`/api/v1` and the older routes) stays in the
code, marked unused, and is switched off. Done when a test proves every one of its
routes is uncallable.

Open: the web screen (research table, company pages, public `/stocks` pages, live
prices, portfolio) reads its data through that API, so switching it off stops the
screen. Owner to decide: retire the screen too, keep it on a small internal read
path, or keep only the public pages.

## Open questions

- Number of rows and token cap per result (proposal: 50 rows, ~4,000 tokens).
- Workspace storage limit per user.
- Agent model and hosting (P-15).
