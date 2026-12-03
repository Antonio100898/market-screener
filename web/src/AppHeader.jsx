import { portfolioHoldingCount } from "./portfolio.js";

/** Title, Research / Tracked / Portfolio navigation and the page search. `summary` describes the research data. */
export default function AppHeader({ page, onNavigate, summary, portfolioData, q, setQ, matches,
                     portfolioQ, setPortfolioQ, portfolioMatches, trackedCount = 0 }) {
  const searchValue = page === "portfolio" ? portfolioQ : q;
  const setSearch = page === "portfolio" ? setPortfolioQ : setQ;
  const searchMatches = page === "portfolio" ? portfolioMatches : matches;
  return (
    <header className="app-header">
      <div>
        <h1>Market Screener</h1>
        <p className="sub">
          {page === "portfolio"
            ? `${portfolioHoldingCount(portfolioData)} holdings · stocks, bonds, crypto and liquid cash`
            : summary}
        </p>
        <nav className="app-nav" aria-label="Primary views">
          <button className={page === "screener" ? "active" : ""} onClick={() => onNavigate("screener")}>Research</button>
          <button className={page === "tracked" ? "active" : ""} onClick={() => onNavigate("tracked")}>
            ★ Tracked <span>{trackedCount}</span>
          </button>
          <button className={page === "portfolio" ? "active" : ""} onClick={() => onNavigate("portfolio")}>
            Portfolio <span>{portfolioHoldingCount(portfolioData)}</span>
          </button>
        </nav>
      </div>
      <div className="searchwrap">
        <input className="search" aria-label={page === "portfolio" ? "Search portfolio" : "Search companies"} placeholder={page === "portfolio" ? "Search portfolio…" : "Search…"}
               value={searchValue ?? ""}
               onChange={(event) => setSearch(event.target.value)} />
        {(searchValue ?? "").trim() && <span className="searchhint">
          {(searchMatches ?? 0).toLocaleString()} match{searchMatches === 1 ? "" : "es"}
        </span>}
      </div>
    </header>
  );
}
