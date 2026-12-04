# Agent data tools (design for review)

Status: proposal agreed in conversation 2026-12-03; not built. Owner decisions are in
`product.md` (2026-12-03 entries, P-22).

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

Normalized tables come only from checked releases. Live prices are joined from
`live_market`. Format: column files (Parquet) queried with DuckDB, rebuilt per release.

## Tools

| Tool | Does | Returns |
|---|---|---|
| `describe(table?)` | Columns, units, currency, meaning, which may be missing or estimated; marks `raw_facts` as not normalized | Short text; cached by the agent |
| `query(sql, save_as?)` | DuckDB SQL over the tables and workspace files | CSV, at most N rows; with `save_as`, writes a file and returns row count + first rows |
| `run_python(code)` | Locked sandbox: pandas, DuckDB, the tables and workspace files loaded | What the script prints, capped |
| `list_files()`, `view_file(name, rows, offset)` | Browse workspace files | Names and sizes; a few rows as CSV |
| `company(ticker, fields)` | One company's chosen figures | CSV |
| `source(ticker, figure)` | Where a figure came from | Filing, tag, period, link |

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
