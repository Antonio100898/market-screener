# Market Screener product decisions

This is the index of decisions made by the product owner. Read it before working
on this repository. Detailed decisions live in `product/`.

## Authority

These decisions take priority over architecture proposals, implementation plans,
and existing behavior when deciding the product's intended outcome. They do not
claim the target features are implemented. Explicit new owner decisions can
change them; update the affected document and retain the decision history.

Before changing an affected area, name its decision IDs, check for conflicts,
and choose evidence that verifies the decisions still hold. A conflicting task
requires an explicit owner decision. Do not quietly weaken a requirement to fit
the current code. Recommendations and unanswered questions are not approved
product decisions.

## Accepted decisions

| ID | Owner decision | Details |
|---|---|---|
| P-01 | The product and repository are named Market Screener / `market-screener`. Graham is one calculation set. | This document |
| P-02 | All clients share the same official company data. | [Shared data](product/shared-data.md) |
| P-03 | Automatic jobs download source documents to S3. PostgreSQL stores fundamentals and shared derived fields. | [Shared data](product/shared-data.md) |
| P-04 | Default research must use the latest adjusted official numbers. Previously loaded data must not silently stay outdated. | [Shared data](product/shared-data.md) |
| P-05 | Refresh is automatic and does not depend on React or user activity. | [Shared data](product/shared-data.md) |
| P-06 | Each user can ask a dashboard AI to create, edit, and remove their calculations, rules, and columns. This is mandatory. | [Personal research](product/personal-research.md) |
| P-07 | Personal calculations and UI choices are separate from shared official data. | [Personal research](product/personal-research.md) |
| P-08 | Product decisions govern all repository work and must be checked when affected. | This document and `AGENTS.md` |
| P-09 | Track historical data revisions so users can see which number changed, its previous and new values, and the source of the adjustment. | [Shared data](product/shared-data.md#historical-change-history) |
| P-10 | Each user has a persistent private workspace. Its agent can inspect supported tickers' shared fundamentals, run calculations, and research with the user, while editing only private workspace data. | [Personal research](product/personal-research.md) |
| P-11 | Return Quality includes the ten-year median annual FCF/revenue. Higher positive margins raise the score. P-16 supersedes P-11's original equal-weight rule with the current percentile weights. | [Personal research](product/personal-research.md#return-quality) |
| P-12 | Use Next.js for the frontend, including public company pages, blogs, guides, and product pages so people and AI search tools can discover the financial research platform. | [Frontend and compatibility](product/compatibility.md#frontend-choice) |
| P-13 | Divide Return Quality by 1 + the ten-year median annual Total CapEx/OCF; higher capital spending relative to OCF reduces the score. | [Personal research](product/personal-research.md#return-quality) |
| P-17 | Python owns the application PostgreSQL schema and migrations through SQLAlchemy and Alembic. Next.js accesses application data through FastAPI, not Prisma or direct database queries. | [Shared data](product/shared-data.md#database-ownership) |
| P-18 | Every company shows its management's current shareholdings: each director and officer, shares held, total and percent of outstanding shares, as-of date and source filing. Current holdings only; no trade history. | [Shared data](product/shared-data.md#management-holdings) |
| P-19 | Japanese coverage is every company listed on the Tokyo Stock Exchange today, from EDINET annual reports, with the same research view as US companies. Corrections replace the numbers of the report they correct; withdrawn filings do not count. Funds, unlisted and delisted companies are excluded. | [Shared data](product/shared-data.md#japanese-coverage) |
| P-20 | US companies enter the shared database and API only when SEC's current company ticker list maps the company to that ticker. Companies without a verified ticker identity are left out. | [Shared data](product/shared-data.md#us-ticker-identity) |
| P-21 | A new listing with no annual report yet shows full-year revenue, profit, cash flow, P/S and P/E estimated from its year-to-date quarterly figures, scaled to 12 months and labeled as an estimate. Audited full-year figures tagged in an IPO prospectus count as an annual report. | [Shared data](product/shared-data.md#new-listings) |
| P-22 | Market prices served by the API and shown in the UI update every minute, together with the figures computed from them. | This document |

**P-14 — local-first delivery:** Build and test the new data, API, Next.js,
workspace, and AI flows locally before testing a hosted deployment. Railway
accounts and paid infrastructure are not prerequisites for development.
See [delivery order](product/compatibility.md#delivery-order).

**P-16 — always-available Return Quality:** Every ticker has a numeric 0–100
score. Negative returns lower it. Use available inputs and mark missing data.
Missing OCF or FCF makes the score 0. Apply known debt and CapEx penalties.
Investigate extraction bugs before treating gaps as genuine. P-16 supersedes
P-11's earlier equal-weight wording while retaining FCF/revenue as an input.
See [Return Quality](product/personal-research.md#return-quality).

## Questions requiring an owner decision

**P-15 — agent model choice:** Do not use an OpenAI model for the product agent.
Evaluate alternatives such as GLM, DeepSeek, Qwen, and Llama. No specific model
or hosting provider is selected yet. See [personal research](product/personal-research.md).

These are genuine product choices, not implied answers:

- How quickly must new source information reach users? What may remain visible
  during an outage or while a correction is being processed?
- Which sources and kinds of disclosure count as supported official data beyond
  the existing SEC/EDINET coverage? Earnings releases can precede statements.
- Which initial personal functions are sufficient? The capability is mandatory;
  its exact first function set is not yet approved.
- Should clear AI edit requests apply immediately with undo, or always require a
  preview confirmation? Ambiguous requests must be clarified either way.
- Should users connect their own AI provider credentials, use a service-funded
  provider, or have both options? Verify supported connection methods and billing
  before promising existing account/subscription access.

Technical recommendations and proposed defaults are in
[the architecture](docs/production-architecture.md),
[the personal-calculation design](docs/personal-calculations.md), and
[compatibility requirements](product/compatibility.md). They remain proposals
unless explicitly identified above as accepted owner decisions.

## Decision history

- 2026-12-03: Owner changed the final product shape: an AI agent that, through tools,
  fetches all shared data, filters companies, researches and runs Python, using as
  few tokens as possible. Main use: screen and compute over a large set of companies
  and return the winners. Agreed shape: the agent sends SQL or Python to run next to
  the data and gets back only capped, compact results (CSV); it saves larger results
  as files in its private workspace; the same tools are offered through MCP. It can
  read the checked normalized figures and also every raw filed fact, which is marked
  as not normalized and may differ from company to company. Data is read only through
  these tools (our agent and the MCP server); the existing HTTP API stays in the code,
  marked unused and switched off. Design: `docs/agent-data-tools.md`. Open: what
  happens to the web screen, which reads through that API.

- 2026-12-03: Owner decided market prices served by the API and shown in the UI
  update every minute, with the price-based figures (market cap, P/E, P/TBV,
  dividend yield) that depend on them (P-22). A year without a report shows "-",
  not $0. The daily refresh recomputes and checks only companies with new or
  corrected filings since the last published refresh; the full check of every
  company stays the check after an engine change. The MCP layer on the API is
  deferred. Prices come from Yahoo's free multi-ticker requests while each market
  is open; when Yahoo slows requests down, prices update less often and every
  price shows its time. A paid feed can replace Yahoo later. The public company page
  has no "Disclosed notes" or "Stored calculation assumptions" sections; those fields
  stay out of the payload. The Adidas workbook import is removed: shared company data
  comes only from SEC and EDINET filings, with no company-specific code.

- 2026-12-02: Owner decided the backend refreshes automatically every day:
  new filings, recompute, the full checks, then a new database release. Changes
  go live without review only on companies with new or corrected filings since
  the last run; any other change stops the run, keeps the current release live
  and shows the failure. Lost source files that companies need (e.g. SEC inline
  filings for CNI and AERO) are downloaded again.

- 2026-12-02: Owner decided the Next.js dashboard keeps the user's filters across
  a page reload, and has no manual download controls: data refresh runs
  automatically on the backend (P-05). Owner accepted lighter publish checks:
  inputs verified in an earlier release are not re-read, and stored objects are
  verified by content hash.

- 2026-12-02: Owner decided that a company re-registered under a new SEC CIK
  (for example a new holding company, as Exxon Mobil in 2026) keeps only the new
  registration's history; the predecessor's years are not joined.

- 2026-11-26: Owner decided that new listings without an annual report show
  full-year figures estimated from year-to-date quarters, labeled as estimates,
  and that tagged audited full years in an IPO prospectus count as annual (P-21).

- 2026-11-24: Owner decided that US companies missing from SEC's current ticker
  list stay out of the PostgreSQL database and API; no unverified identities (P-20).
  The assumed-zero company detail view will be built with increment 7, not
  increment 6.

- 2026-11-21: Owner chose current management holdings for every company, without
  trade history (P-18). Japan publishes no insider trade reports on EDINET, so
  Japanese holdings come from the annual report's director list. Owner limited
  Japanese coverage to companies buyable today on the Tokyo Stock Exchange and
  required corrected filings to replace original numbers (P-19).

- 2026-10-16: Owner required fixing Return Quality's invalid-return ranking and
  preventing missing data from improving scores, while preserving other scoring
  rules. Owner then explicitly allowed unreported debt to be assumed zero, with
  disclosure; missing or nonpositive equity still cannot imply zero leverage.
  Owner also chose 75% credit for valid estimated ROIC/RONTA, retaining their
  original weights and displaying their assumptions. P-16 retains missing weights
  with no credit, excludes nonpositive-capital returns and assumed operating
  income, applies the existing maximum debt
  penalty when leverage is unknown, and gives 0 when CapEx/OCF is unavailable.
  P-11/P-13 known-input weights, medians and penalty formulas remain unchanged.

- 2026-09-25: Owner approved SQLAlchemy and Alembic as the single application
  database owner in Python and declined Prisma for this architecture (P-17).

- 2026-09-25: Owner required a score for every ticker and set Return Quality to
  0 when OCF or FCF is unavailable, even if other return inputs exist (P-16).
  This supersedes the positive-only harmonic mean and missing-score rules.
- 2026-09-25: Owner capped the Return Quality debt/equity reduction at 50% (P-16).
- 2026-09-25: Owner chose local development and end-to-end testing before Railway
  deployment testing (P-14). Hosting setup is deferred, not required to start.

- 2026-09-25: Owner approved dividing Return Quality by `1 + median(Total
  CapEx / OCF)` over the latest ten fiscal years (P-13). A 50% median reduces
  a score of 30 to 20.
- 2026-09-25: Owner expanded P-12 beyond company pages to public blogs and pages
  for discovery around financial analysis, fundamentals, and agent-assisted research.
- 2026-09-25: Owner selected Next.js for the frontend with SEO and production use
  as motivations (P-12). The current Vite implementation has not yet been migrated.
- 2026-09-25: Owner requested the ten-year median annual FCF/revenue in Return
  Quality and originally confirmed equal weight with ROE, ROIC, and RONTA
  (P-11). P-16 later superseded that weighting with the current percentile
  weights while retaining the FCF/revenue input.
- 2026-09-25: Owner clarified the shared fundamentals/private workspace boundary
  and required the workspace agent to inspect company data, calculate, and help
  with research (P-10). JSON workspace storage and AI provider/account options
  are design proposals to evaluate.
- 2026-09-25: Owner required a visible history of edits and adjustments to historical
  data (P-09), preserving the previous numbers and how they changed.
- 2026-09-25: Owner requested the Market Screener name, shared S3/PostgreSQL data,
  automatic refresh, latest adjusted numbers, personal AI-editable research, and
  this product decision hierarchy. Replaced the earlier architecture proposal.

The earlier ten-year evidence objective remains a coverage goal, subject to
verified source availability. It is separate from the age of an acceptable
balance-sheet fact and from the refresh schedule.
