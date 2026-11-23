import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import Detail from "./Detail.jsx";
import LoadBar from "./LoadBar.jsx";
import MultiSelect from "./MultiSelect.jsx";
import RangeSlider from "./RangeSlider.jsx";
import EarningsEvidence, { epsEvidence } from "./EarningsEvidence.jsx";
import { fetchJson, send } from "./api.js";
import { below, currencySymbol } from "./format.js";
import { hasActiveFilters, inRange, loadView, saveView, takeOverScrollRestoration, unfilteredView } from "./view.js";
import { indexValuation, pe3, tablePe,
         returnQualityPercentiles, valuationPrice } from "./screen.js";
import { compareRows, normalizeSort, tableSort, updateSort } from "./sort.js";
import { profileMeta } from "./profile.js";
import { payloadWarnings } from "./warnings.js";
import Portfolio from "./Portfolio.jsx";
import TradeModal from "./TradeModal.jsx";
import { matchesPortfolio, matchesPortfolioAsset, openPortfolioCiks, portfolioHoldingCount } from "./portfolio.js";
import { quoteIcon, quoteStatus, quoteTitle, quoteTone } from "./quote.js";


// OR semantics: any typed word matching any field keeps the row. Short and
// common words are dropped first, or "pays no dividend" would match half the
// market on "no". The whole phrase is always tried too, so exact wording wins.
const STOPWORDS = new Set(["the", "and", "for", "with", "not", "are", "was", "its", "inc", "corp"]);

function matcher(query) {
  const phrase = query.trim().toLowerCase();
  if (!phrase) return null;
  const words = phrase
    .split(/[\s,]+/)
    .filter((w) => w.length > 2 && !STOPWORDS.has(w));
  const needles = words.length ? [phrase, ...words] : [phrase];
  return (rows) => rows.filter((r) => needles.some((n) => r.hay.includes(n)));
}


// These columns sort best-first by negating their value, so ascending order puts the
// largest at the top. The arrow must describe what the reader sees, not the sign.
const DESCENDING_BY_DEFAULT = new Set([
  "mcap", "offhigh", "eps10", "returns", "dividend",
]);
const PAGES = { "#portfolio": "portfolio", "#tracked": "tracked" };
const pageFromHash = () => PAGES[window.location.hash] ?? "screener";

// Quote-currency amounts in USD, so one range or sort compares US and Japanese
// companies alike. The row's explicit USD rate converts a non-USD quote; without
// one the amount stays unknown.
function toUsd(row, mcap) {
  if (mcap == null) return null;
  const quote = row.quote_currency ?? row.currency ?? "USD";
  if (quote === "USD") return mcap;
  return row.fx?.base === "USD" && row.fx.counter === quote && row.fx.rate > 0
    ? mcap / row.fx.rate : null;
}

// null means "no value" — never a number. Returning Infinity here would park
// those rows at the top as soon as the sort flipped to descending.
function sortValue(r, key) {
  if (key === "ticker") return r.ticker ?? "";
  if (key === "sector") return r.sector ?? null;
  if (key === "name") return r.name ?? "";
  if (key === "pe") return tablePe(r);
  if (key === "pe3") return r.pe3 ?? null;
  if (key === "dividend") return r.dividendYield == null ? null : -r.dividendYield;
  // the interesting end is the most beaten-down, so sort those to the top
  if (key === "offhigh")
    return r.price_stats?.pct_below_52w_high == null
      ? null : -r.price_stats.pct_below_52w_high;
  if (key === "price") return r.priceUsd;
  if (key === "mcap") return r.mcapUsd == null ? null : -r.mcapUsd;
  // sorted by the visible positive-year count; negative puts the most first
  if (key === "eps10") return r.eps10 ? -r.eps10.positive : null;
  if (key === "returns")
    return r.returnQuality.score == null ? null : -r.returnQuality.score;
  return 0;
}

const PE_STOPS = Array.from({ length: 51 }, (_, i) => i);   // 0..50; the right end is 50+
// $B, roughly logarithmic so micro caps and mega caps both get room
const CAP_STOPS = [0, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 25, 50, 100, 250, 500, 1000];
const fmtCapStop = (b) => (b === 0 ? "$0" : b < 1 ? `$${Math.round(b * 1000)}M` : b >= 1000 ? `$${b / 1000}T` : `$${b}B`);

function Th({ id, sort, onSort, children, className = "" }) {
  const priority = sort.findIndex((item) => item.key === id);
  const active = priority !== -1;
  const direction = active ? sort[priority].dir : 1;
  const up = DESCENDING_BY_DEFAULT.has(id) ? direction !== 1 : direction === 1;
  return (
    <th
      className={`${className} sortable ${active ? "sorted" : ""}`}
      onClick={(event) => onSort(id, event.shiftKey)}
      title="Click for primary sort; Shift-click to add or toggle another column"
    >
      {children}
      <span className="arrow">{active ? (up ? "▲" : "▼") : "↕"}</span>
      {active && sort.length > 1 && <span className="sort-priority">{priority + 1}</span>}
    </th>
  );
}

// narrowest first: 30 companies beat 500 beat ~100 beat every Nasdaq listing
const INDEX_RANK = { "DJIA": 0, "S&P 500": 1, "Nasdaq 100": 2, "Nasdaq Comp": 3 };
const saved = loadView();
takeOverScrollRestoration();

const TABLE_SORT_KEYS = new Set([
  "ticker", "name", "sector", "eps10", "returns", "mcap", "price", "offhigh",
  "pe", "pe3", "dividend",
]);
const initialSort = tableSort(saved.sort, TABLE_SORT_KEYS);

export default function App() {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [q, setQ] = useState(saved.q);
  const [sort, setSort] = useState(() => normalizeSort(initialSort));
  const [visibleCount, setVisibleCount] = useState(300);
  const loadMoreRef = useRef(null);
  const [sectors_, setSectors] = useState(new Set(saved.sectors));
  const [idxSel, setIdxSel] = useState(new Set(saved.indexes));
  const [venues, setVenues] = useState(new Set(saved.venues));
  const [peMin, setPeMin] = useState(saved.peMin);
  const [peMax, setPeMax] = useState(saved.peMax);
  const [capMin, setCapMin] = useState(saved.capMin);
  const [capMax, setCapMax] = useState(saved.capMax);
  const [selected, setSelected] = useState(null);
  const [tracked, setTracked] = useState(new Set());
  const [trackingError, setTrackingError] = useState(null);
  const [page, setPage] = useState(pageFromHash);
  const [portfolioData, setPortfolioData] = useState(null);
  const [portfolioError, setPortfolioError] = useState(null);
  const [portfolioLoading, setPortfolioLoading] = useState(true);
  const [portfolioQ, setPortfolioQ] = useState("");
  const [trackedQ, setTrackedQ] = useState("");
  const [tradeTarget, setTradeTarget] = useState(null);

  const load = useCallback(() => {
    // cache-bust so a finished sync shows immediately rather than the stale payload
    fetch(`/dashboard.json?t=${Date.now()}`)
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then((next) => { setData(next); setError(null); })
      .catch((e) => setError(e.message));
  }, []);

  useEffect(load, [load]);

  const loadPortfolio = useCallback((silent = false) => {
    if (!silent) setPortfolioLoading(true);
    fetchJson(`/portfolio?t=${Date.now()}`, { timeoutMs: 15_000 })
      .then((result) => { setPortfolioData(result); setPortfolioError(null); })
      .catch((err) => setPortfolioError(err.message))
      .finally(() => { if (!silent) setPortfolioLoading(false); });
  }, []);

  useEffect(() => {
    loadPortfolio();
    if (page !== "portfolio") return undefined;
    const timer = window.setInterval(() => loadPortfolio(true), 30_000);
    return () => window.clearInterval(timer);
  }, [loadPortfolio, page]);

  useEffect(() => {
    const changed = () => setPage(pageFromHash());
    window.addEventListener("hashchange", changed);
    return () => window.removeEventListener("hashchange", changed);
  }, []);

  useEffect(() => {
    saveView({
      q, sectors: [...sectors_], venues: [...venues], indexes: [...idxSel],
      peMin, peMax, capMin, capMax, sort,
    });
  }, [q, sectors_, venues, idxSel, peMin, peMax, capMin, capMax, sort]);

  useEffect(() => {
    const onScroll = () => saveView({ scroll: window.scrollY });
    window.addEventListener("scroll", onScroll, { passive: true });
    return () => window.removeEventListener("scroll", onScroll);
  }, []);

  // restore only after the rows exist, or the page is still too short to scroll
  const restored = useRef(false);
  useLayoutEffect(() => {
    if (restored.current || !data || !saved.scroll) return;
    restored.current = true;
    requestAnimationFrame(() => window.scrollTo(0, saved.scroll));
  }, [data]);

  useEffect(() => {
    fetch("/tracked")
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then((d) => {
        if (!Array.isArray(d.tracked)) throw new Error("invalid tracking response");
        setTracked(new Set(d.tracked.map((t) => t.cik)));
        setTrackingError(null);
      })
      .catch((e) => setTrackingError(`Tracked companies could not be loaded: ${e.message}`));
  }, []);

  const toggleTracked = async (row, e) => {
    e?.stopPropagation();         // the row click opens the detail panel; the detail star has none
    const on = tracked.has(row.cik);
    setTracked((prev) => {        // optimistic: the list is local and cheap to revert
      const next = new Set(prev);
      on ? next.delete(row.cik) : next.add(row.cik);
      return next;
    });
    try {
      const response = await send(on ? `/tracked/${row.cik}` : "/tracked", {
        method: on ? "DELETE" : "POST",
        body: on ? undefined : { cik: row.cik },
      });
      const result = await response.json().catch(() => null);
      if (!response.ok || result?.tracked !== !on || result?.cik !== row.cik)
        throw new Error(result?.detail ?? `HTTP ${response.status}: invalid tracking response`);
      setTrackingError(null);
    } catch (e) {
      // The optimistic star must not claim persistence the server did not confirm.
      setTracked((prev) => {
        const next = new Set(prev);
        on ? next.add(row.cik) : next.delete(row.cik);
        return next;
      });
      setTrackingError(`Tracking change was not saved: ${e.message}`);
    }
  };

  const navigate = (next) => {
    window.location.hash = next === "screener" ? "" : next;
    setPage(next);
  };

  const clearFilters = () => {
    const empty = unfilteredView();
    setSectors(new Set(empty.sectors));
    setVenues(new Set(empty.venues));
    setIdxSel(new Set(empty.indexes));
    setPeMin(empty.peMin);
    setPeMax(empty.peMax);
    setCapMin(empty.capMin);
    setCapMax(empty.capMax);
  };

  const deleteTrade = async (trade) => {
    if (!portfolioData) return;
    const description = `${trade.side} ${trade.quantity} ${trade.ticker} at $${trade.price}`;
    if (!window.confirm(`Delete ${description}?\n\nThis corrects the local ledger and cannot be undone.`)) return;
    try {
      const response = await send(`/portfolio/${portfolioData.portfolio.id}/trades/${trade.id}`, {
        method: "DELETE",
      });
      const result = await response.json().catch(() => null);
      if (!response.ok || !result?.portfolio)
        throw new Error(result?.detail ?? `HTTP ${response.status}: trade was not deleted`);
      setPortfolioData(result.portfolio);
      setPortfolioError(null);
      loadPortfolio();
    } catch (err) {
      setPortfolioError(err.message);
    }
  };

  const portfolioCiks = useMemo(() => openPortfolioCiks(portfolioData), [portfolioData]);

  const rows = useMemo(() => {
    if (!data) return [];
    const returnQualities = returnQualityPercentiles(data.rows);
    return data.rows.map((r, index) => {
      const financialPrice = valuationPrice(r);
      const mcap = r.price && r.shares ? r.price * r.shares : null;
      return {
        ...r,
        mcap,
        mcapUsd: toUsd(r, mcap),
        priceUsd: toUsd(r, r.price ?? null),
        eps10: epsEvidence(r.annual_eps),
        netNet: r.ncavps != null && financialPrice != null
          && r.ncavps > 0 && financialPrice <= r.ncavps,
        idx: r.index_memberships ?? [],
        pe3: pe3(r),
        returnQuality: returnQualities[index],
        dividendYield: dividendYield(r),
        profile: r.graham_profile ?? "REVIEW",
        warnings: payloadWarnings(r),
        // searched fields, flattened once: identity, industry, venue, and country
        hay: [r.ticker, r.name, r.sector, r.industry, r.exchange,
              r.graham_profile, r.incorporation?.split("|")[1]]
          .filter(Boolean).join(" ").toLowerCase(),
      };
    });
  }, [data]);

  // This market reference deliberately ignores the filters below. It describes
  // every S&P 500 member represented in the loaded dashboard payload.
  const sp500 = useMemo(() => indexValuation(rows, "S&P 500"), [rows]);

  const view = useMemo(() => {
    const match = matcher(q);
    let out = rows;
    if (sectors_.size) out = out.filter((r) => sectors_.has(r.sector ?? "Unclassified"));
    if (venues.size) out = out.filter((r) => venues.has(r.exchange));
    if (idxSel.size)
      out = out.filter((r) =>
        r.idx.some((m) => idxSel.has(m)) || (idxSel.has("Outside") && r.idx.length === 0));
    // Market cap is compared in USD; a company that cannot be sized in USD is
    // excluded by any bound. A P/E bound is meaningful only for positive
    // earnings, so missing or non-positive multiples never fall inside it.
    out = out.filter((r) => inRange(r.mcapUsd == null ? null : r.mcapUsd / 1e9, capMin, capMax));
    if (peMin != null || peMax != null) out = out.filter((r) => {
      const value = tablePe(r);
      return value != null && value > 0 && inRange(value, peMin, peMax);
    });
    if (match) out = match(out);
    return out.sort((a, b) => compareRows(a, b, sort, sortValue));
  }, [rows, q, sort, sectors_, venues, idxSel, peMin, peMax, capMin, capMax]);

  // The Tracked tab lists every tracked company, whatever the Research filters;
  // only its own search narrows it.
  const trackedAll = useMemo(() => rows.filter((r) => tracked.has(r.cik)), [rows, tracked]);
  const trackedView = useMemo(() => {
    const match = matcher(trackedQ);
    return (match ? match(trackedAll) : [...trackedAll])
      .sort((a, b) => compareRows(a, b, sort, sortValue));
  }, [trackedAll, trackedQ, sort]);
  const shown = page === "tracked" ? trackedView : view;

  // Keep the initial DOM small, then append another page when the reader reaches
  // the end. Filtering/sorting starts a fresh window; the sentinel below handles
  // the rest without requiring a second click.
  useEffect(() => {
    setVisibleCount(300);
  }, [page, q, trackedQ, sort, sectors_, venues, idxSel, peMin, peMax, capMin, capMax,
    // starring a row on Research must not collapse the rows already loaded
    page === "tracked" ? tracked : null]);
  useEffect(() => {
    const node = loadMoreRef.current;
    if (!node || visibleCount >= shown.length || typeof IntersectionObserver === "undefined") return undefined;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting))
        setVisibleCount((count) => Math.min(count + 300, shown.length));
    }, { rootMargin: "600px" });
    observer.observe(node);
    return () => observer.disconnect();
  }, [visibleCount, shown.length]);

  const portfolioMatches = useMemo(() => [
    ...(portfolioData?.positions ?? []),
    ...(portfolioData?.assets?.bonds ?? []),
    ...(portfolioData?.assets?.crypto ?? []),
  ].filter((holding) => holding.cik
    ? matchesPortfolio(holding, portfolioQ)
    : matchesPortfolioAsset(holding, portfolioQ)).length, [portfolioData, portfolioQ]);

  const sectorCounts = useMemo(() => {
    const c = {};
    rows.forEach((r) => {
      const k = r.sector ?? "Unclassified";
      c[k] = (c[k] ?? 0) + 1;
    });
    return Object.entries(c).sort((a, b) => b[1] - a[1]);
  }, [rows]);
  const exchanges = useMemo(() => {
    const c = {};
    rows.forEach((r) => r.exchange && (c[r.exchange] = (c[r.exchange] ?? 0) + 1));
    return Object.entries(c).sort((a, b) => b[1] - a[1]);
  }, [rows]);
  const indexCounts = useMemo(() => {
    const c = { Outside: 0 };
    rows.forEach((r) => {
      if (!r.idx.length) c.Outside += 1;
      r.idx.forEach((m) => (c[m] = (c[m] ?? 0) + 1));
    });
    return Object.entries(c)
      .sort((a, b) => (INDEX_RANK[a[0]] ?? 9) - (INDEX_RANK[b[0]] ?? 9));
  }, [rows]);

  // a search that hits nothing inside the active filters, but matches elsewhere,
  // must say so rather than showing an empty table
  const matchesAnywhere = useMemo(() => {
    const match = matcher(q);
    return match ? match(rows).length : 0;
  }, [rows, q]);
  const activeFilters = hasActiveFilters({
    sectors: sectors_, venues, indexes: idxSel, peMin, peMax, capMin, capMax,
  });


  // a failed refresh must not hide a universe that is already loaded
  if (error && !data)
    return (
      <div className="app">
        <LoadBar onFinished={load} />
        <div className="msg err">
          No data yet — {error}
          <br />
          Use <b>Load all filers</b> above, or run <code>make bulk &amp;&amp; make export</code>.
        </div>
      </div>
    );
  if (!data) return <div className="msg">Loading universe…</div>;

  const sortBy = (key, additive) => setSort((current) => updateSort(current, key, additive));
  const recordTrade = (row) => setTradeTarget(row ?? {});

  if (page === "portfolio") return (
    <div className="app">
      <AppHeader page={page} onNavigate={navigate} rows={rows} data={data}
                 portfolioData={portfolioData} portfolioQ={portfolioQ}
                 setPortfolioQ={setPortfolioQ} portfolioMatches={portfolioMatches}
                 trackedCount={tracked.size} />
      <LoadBar onFinished={() => { load(); loadPortfolio(); }} shown={rows.length} />
      <Portfolio data={portfolioData} loading={portfolioLoading} error={portfolioError}
                 query={portfolioQ}
                 onRecordTrade={recordTrade} onDeleteTrade={deleteTrade}
                 onDataChange={setPortfolioData} />
      {tradeTarget !== null && portfolioData && (
        <TradeModal portfolio={portfolioData.portfolio} rows={rows}
                    initialRow={tradeTarget.cik ? tradeTarget : null}
                    onClose={() => setTradeTarget(null)}
                    onSaved={(next) => { setPortfolioData(next); setTradeTarget(null); loadPortfolio(); }} />
      )}
    </div>
  );

  return (
    <div className="app">
      <AppHeader page={page} onNavigate={navigate} rows={rows} data={data}
                 portfolioData={portfolioData} q={page === "tracked" ? trackedQ : q}
                 setQ={page === "tracked" ? setTrackedQ : setQ} matches={shown.length}
                 trackedCount={tracked.size} />
      <LoadBar onFinished={load} shown={rows.length} />

      {page === "screener" && <section className="index-valuation" aria-labelledby="sp500-valuation-title">
        <div className="index-valuation-intro">
          <span className="index-valuation-kicker">Market reference</span>
          <h2 id="sp500-valuation-title">S&amp;P 500 valuation</h2>
          <p>
            {sp500.members.toLocaleString()} index members in this dashboard · full cohort,
            unaffected by the filters below
          </p>
        </div>
        <div className="index-valuation-metric">
          <span>Median P/E</span>
          <strong>{fmtMultiple(sp500.pe.median)}</strong>
          <small>{sp500.pe.count.toLocaleString()} companies with a valid positive TTM P/E</small>
        </div>
        <div className="index-valuation-metric">
          <span>Median P/E3</span>
          <strong>{fmtMultiple(sp500.pe3.median)}</strong>
          <small>{sp500.pe3.count.toLocaleString()} companies · price / 3-year average EPS</small>
        </div>
        <p className="index-valuation-note">
          Missing and non-positive multiples are excluded from each median, never counted as zero.
        </p>
      </section>}

      {error && <div className="msg err">Refresh failed: {error}. The previously loaded data is still shown.</div>}
      {trackingError && <div className="msg err">{trackingError}</div>}

      {page === "screener" ? <div className="filters graham-controls">
        <MultiSelect label="Sector" options={sectorCounts} selected={sectors_} onChange={setSectors} />
        <MultiSelect label="Exchange" options={exchanges} selected={venues} onChange={setVenues} />
        <MultiSelect label="Index" options={indexCounts} selected={idxSel} onChange={setIdxSel} />
        <RangeSlider label="P/E" stops={PE_STOPS} min={peMin} max={peMax} onMin={setPeMin} onMax={setPeMax}
                     format={String} title="Trailing P/E range. Companies with missing or non-positive earnings are excluded when a bound is set." />
        <RangeSlider label="Mkt cap" stops={CAP_STOPS} min={capMin} max={capMax} onMin={setCapMin} onMax={setCapMax}
                     format={fmtCapStop} title="Market cap range in billions of US dollars. Non-USD quotes use the row's explicit USD rate; companies without one are excluded when a bound is set." />
        {activeFilters && <button className="chip clear" onClick={clearFilters}>clear all</button>}
        <span className="showing">
          showing {view.length.toLocaleString()} of {rows.length.toLocaleString()}
        </span>
        <span className="sort-help">Shift-click headers to add sort</span>
      </div> : <div className="filters graham-controls">
        <span className="showing">
          {trackedQ.trim() ? `showing ${trackedView.length.toLocaleString()} of ` : ""}{trackedAll.length.toLocaleString()} tracked compan{trackedAll.length === 1 ? "y" : "ies"} · Research filters do not apply here
        </span>
        <span className="sort-help">Shift-click headers to add sort</span>
      </div>}

      <table className="grid">
        <thead>
          <tr>
            <th className="starcol"></th>
            <Th id="ticker" sort={sort} onSort={sortBy}>Ticker</Th>
            <Th id="name" sort={sort} onSort={sortBy}>Company</Th>
            <Th id="sector" sort={sort} onSort={sortBy}>Sector</Th>
            <Th id="eps10" sort={sort} onSort={sortBy}>10Y EPS evidence<em className="sub2">positive years · FCF</em></Th>
            <Th id="returns" sort={sort} onSort={sortBy} className="num returns-col">
              Return quality<em className="sub2">score · ROE · ROIC · RONTA · D/E</em>
              <em className="sub2">FCF/revenue · CapEx/OCF · 10Y medians</em>
            </Th>
            <Th id="mcap" sort={sort} onSort={sortBy} className="num">Mkt cap</Th>
            <Th id="price" sort={sort} onSort={sortBy} className="num">Price</Th>
            <Th id="offhigh" sort={sort} onSort={sortBy} className="num offhigh-col">
              Off high<em className="sub2">52w · 3y</em>
            </Th>
            <Th id="pe" sort={sort} onSort={sortBy} className="num">P/E</Th>
            <Th id="pe3" sort={sort} onSort={sortBy} className="num">
              P/E 3y<em className="sub2">avg EPS</em>
            </Th>
            <Th id="dividend" sort={sort} onSort={sortBy} className="num">Dividend yield</Th>
          </tr>
        </thead>
        <tbody>
          {shown.slice(0, visibleCount).map((r) => (
            <tr key={r.cik} onClick={() => setSelected(r)}
                className={`${tracked.has(r.cik) ? "istracked" : ""}${portfolioCiks.has(r.cik) ? " inportfolio" : ""}`.trim()}>
              <td className="starcol" data-label="">
                <button className={`star-btn ${tracked.has(r.cik) ? "on" : ""}`}
                        title={tracked.has(r.cik) ? "Remove from tracked" : "Track this company"}
                        onClick={(e) => toggleTracked(r, e)}>
                  {tracked.has(r.cik) ? "★" : "☆"}
                </button>
              </td>
              <td className="tick" data-label="Ticker">
                {r.ticker}
                {portfolioCiks.has(r.cik) && (
                  <span className="portfolio-mark" title="Open position in your portfolio"
                        aria-label="In portfolio">◆</span>
                )}
                {r.netNet && (
                  <span className="netnetmark" title="trading at or below net current asset value">
                    net-net
                  </span>
                )}
                {r.prose_gaps?.length > 0 && (
                  <span className="verifymark"
                        title={`Some data cannot be extracted and must be read in the filing:\n\n`
                               + r.prose_gaps.map((g) => `• ${g.what}\n  affects ${g.affects}`).join("\n\n")}>
                    check filing
                  </span>
                )}
                {r.warnings.length > 0 && (
                  <span className="warningmark"
                        title={r.warnings.map((warning) => `${warning.kind}: ${warning.text}`).join("\n\n")}>
                    data warning
                  </span>
                )}
              </td>
              <td className="name" data-label="Company">{r.name}</td>
              <td className="sector" data-label="Sector" title={r.industry ?? ""}>
                <span className={`profile-mini ${r.profile.toLowerCase()}`}>{profileMeta(r).short}</span>
                <span className="sector-name">{r.sector ?? "Unclassified"}</span>
                {r.exchange === "OTC" && <span className="otc">OTC</span>}
              </td>
              <td data-label="10Y EPS evidence"><EarningsEvidence annual={r.annual_eps} fcf={annualFcf(r)} /></td>
              <td className="num return-quality" data-label="Return quality"
                  title={`0–100 score from weighted percentiles: ROE, ROIC, RONTA, FCF/revenue, CapEx/OCF and debt/equity are compared with companies that have the same input. FCF/revenue has 22.5% weight; CapEx/OCF has 20%; debt/equity has 10%, or 20% when D/E is at least 1 or unavailable, taking the extra 10% from ROE. Lower CapEx/OCF and debt/equity score higher. Missing inputs earn no credit and keep their weight. Estimated ROIC and RONTA retain their weights but receive 75% of their percentile credit. The final score is divided by 1 + min(D/E, 1), then by 1 + median CapEx/OCF. Unavailable D/E gets the maximum debt divisor of 2. Missing OCF, FCF or CapEx/OCF makes the score 0. ${r.returnQuality.missingInputs.length ? `Missing: ${r.returnQuality.missingInputs.join(", ")}.` : "All six inputs available."} ${r.returnQuality.assumptionMode
                    ? "Measured inputs take priority. Unreported debt components may be assumed zero with disclosure. Returns without positive capital or with assumed operating income earn no ranking credit."
                    : r.returnQuality.estimated
                    ? `Uses conservative return estimates. ${r.returnQuality.estimateNote ?? ""} Assumed absent: ${r.returnQuality.assumptions.join(", ")}.`
                    : "Missing values remain unavailable; zero scoring credit does not mean a reported zero."}`}>
                <b>{r.returnQuality.assumptionApplied || r.returnQuality.estimated || r.returnQuality.missingInputs.length
                  ? "≈ " : ""}{fmtScore(r.returnQuality.score)}</b>
                <span className="return-quality-parts">
                  {fmtQualityRate(r.returnQuality.roe, r.returnQuality.estimatedInputs?.roe, r.returnQuality.assumedInputs?.roe)} · {fmtQualityRate(r.returnQuality.roic, r.returnQuality.estimatedInputs.roic, r.returnQuality.assumedInputs?.roic)} · {fmtQualityRate(r.returnQuality.ronta, r.returnQuality.estimatedInputs.ronta, r.returnQuality.assumedInputs?.ronta)} · {fmtQualityMultiple(r.returnQuality.debtToEquity, r.returnQuality.assumedInputs?.debtToEquity)}
                </span>
                <span className="return-quality-parts">
                  FCF/revenue {fmtQualityRate(r.returnQuality.fcfRevenue)} · {r.returnQuality.fcfRevenueYears}/10 years
                </span>
                <span className="return-quality-parts"
                      title="Score divided by 1 + median annual Total CapEx / operating cash flow. CapEx uses its positive magnitude as shown in the detail table, which can include accrual-based investment. Only years with positive OCF count. No usable pairs means the score is 0; an unknown penalty cannot improve the score.">
                  CapEx/OCF {fmtQualityRate(r.returnQuality.capexOcf)} · {r.returnQuality.capexOcfYears}/10 years
                </span>
                <span className="return-quality-parts return-quality-evidence">
                  {r.returnQuality.cashFlowMissing ? "Missing OCF/FCF · " : r.returnQuality.capexOcf == null ? "Missing CapEx/OCF · " : r.returnQuality.noReturnEvidence ? "No return evidence · " : ""}{r.returnQuality.inputsPresent}/6 inputs
                  {r.returnQuality.missingInputs.length > 0 && ` · missing ${r.returnQuality.missingInputs.join(", ")}`}
                </span>
                {Object.keys(r.returnQuality.invalidInputs).length > 0 &&
                  <span className="return-quality-estimate">Invalid capital: {Object.keys(r.returnQuality.invalidInputs).map((key) => ({ roe: "ROE", nopat_roic: "ROIC", ronta: "RONTA" }[key] ?? key)).join(", ")}</span>}
                {r.returnQuality.debtAssumed &&
                  <span className="return-quality-estimate">missing debt components assumed 0</span>}
                {Object.entries(r.returnQuality.assumedInputs).some(([key, assumed]) => assumed && r.returnQuality[key] == null)
                  ? <span className="return-quality-estimate">other assumed inputs excluded</span>
                  : r.returnQuality.estimated && <span className="return-quality-estimate">estimated returns: 75% credit</span>}
              </td>
              <td className="num" data-label="Mkt cap">{fmtCap(r.mcap, r.quote_currency ?? r.currency)}</td>
              <td className="num" data-label="Price">
                {fmtPrice(r.price, r.quote_currency ?? r.currency)}
                <span className={`quote-icon ${quoteTone(r)}`} title={quoteTitle(r)}
                      aria-label={quoteStatus(r)}>{quoteIcon(r)}</span>
              </td>
              <td className="num offhigh" data-label="Off high" title={drawdownTitle(r)}>
                {r.price_stats?.pct_below_52w_high == null ? (
                  <span className="dim">—</span>
                ) : (
                  <>
                    <b>{below(r.price_stats.pct_below_52w_high)}</b>
                    <span className="dim"> · {below(r.price_stats.pct_below_3y_high)}</span>
                  </>
                )}
              </td>
              <td className="num" data-label="P/E">{fmtPe(tablePe(r))}</td>
              <td className="num" data-label="P/E 3y"
                  title="current price over the average of the three latest annual EPS — one lucky or disastrous year moves it a third as much as it moves the TTM P/E">
                {fmt(r.pe3)}
              </td>
              <td className="num" data-label="Dividend yield" title={dividendTitle(r)}>
                {fmtPercent(r.dividendYield)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {visibleCount < shown.length && (
        <div ref={loadMoreRef} className="load-more" aria-live="polite">
          <button className="linkish" onClick={() => setVisibleCount((count) => Math.min(count + 300, shown.length))}>
            Load more ({Math.min(300, shown.length - visibleCount).toLocaleString()})
          </button>
        </div>
      )}
      {page === "tracked" && trackedAll.length === 0 && (
        <p className="msg dim">No tracked companies yet. Click ☆ next to a company in Research to track it.</p>
      )}
      {page === "screener" && view.length === 0 && matchesAnywhere > 0 && (
        <p className="msg">
          No match inside the current filters, but <b>{matchesAnywhere.toLocaleString()}</b>{" "}
          elsewhere.{" "}
          <button className="linkish" onClick={clearFilters}>
            search everything
          </button>
        </p>
      )}
      {page === "screener" && view.length === 0 && matchesAnywhere === 0 && q.trim() && (
        <p className="msg dim">Nothing matches “{q.trim()}”.</p>
      )}

      {selected && <Detail row={selected} onClose={() => setSelected(null)}
                           tracked={tracked.has(selected.cik)}
                           onToggleTracked={() => toggleTracked(selected)}
                           onRecordTrade={(detailRow) => recordTrade(detailRow ?? selected)} />}
      {tradeTarget !== null && portfolioData && (
        <TradeModal portfolio={portfolioData.portfolio} rows={rows}
                    initialRow={tradeTarget.cik ? tradeTarget : null}
                    onClose={() => setTradeTarget(null)}
                    onSaved={(next) => { setPortfolioData(next); setTradeTarget(null); }} />
      )}
    </div>
  );
}

function AppHeader({ page, onNavigate, rows, data, portfolioData, q, setQ, matches,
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
            : `${rows.length.toLocaleString()} companies · engine v${data.engine_version}`}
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
        <input className="search" placeholder={page === "portfolio" ? "Search portfolio…" : "Search…"}
               value={searchValue ?? ""}
               onChange={(event) => setSearch(event.target.value)} />
        {(searchValue ?? "").trim() && <span className="searchhint">
          {(searchMatches ?? 0).toLocaleString()} match{searchMatches === 1 ? "" : "es"}
        </span>}
      </div>
    </header>
  );
}

const fmt = (v) => (v == null ? "—" : v.toLocaleString(undefined, { maximumFractionDigits: 2 }));
// a P/E that rounds to 0 at two decimals is still positive; never show it as zero
const fmtPe = (v) => (v != null && v > 0 && v < 0.01 ? "<0.01" : fmt(v));
const annualFcf = (r) => Object.fromEntries(Object.entries(r.owner_earnings?.annual_per_share ?? {})
  .filter(([, v]) => v?.free_cash_flow_per_share != null)
  .map(([year, v]) => [year, v.free_cash_flow_per_share]));
const dividendYield = (r) => r.dividend_yield ?? null;
const fmtPercent = (v) => (v == null ? "—" : `${Number(v).toLocaleString(undefined, { maximumFractionDigits: 2 })}%`);
function dividendTitle(r) {
  const year = r.dividend_yield_year;
  const dps = year == null ? null : r.annual_dividends_per_share?.[year] ?? r.annual_dividends_per_share?.[String(year)];
  if (dps == null || r.dividendYield == null) return "No reported dividends per share for the newest fiscal year and current price pair is available";
  return `FY${year} dividends per share ${fmtPrice(dps, r.currency)} ÷ current price`;
}
const fmtScore = (v) => (v == null ? "—" : Number(v).toLocaleString(undefined, {
  minimumFractionDigits: 1, maximumFractionDigits: 1,
}));
const fmtRate = (v) => (v == null ? "—" : `${Number(v).toLocaleString(undefined, {
  minimumFractionDigits: 1, maximumFractionDigits: 1,
})}%`);
const fmtQualityRate = (v, estimated, assumed) => `${assumed && v != null ? "≈ " : estimated && v != null ? "≥ " : ""}${fmtRate(v)}`;
const fmtMultiple = (v) => (v == null ? "—" : `${v.toLocaleString(undefined, {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
})}×`);
const fmtQualityMultiple = (v, assumed) => `${assumed && v != null ? "≈ " : ""}${fmtMultiple(v)}`;

// penny stocks rounded to 2dp all read "$0.00", which looks like missing data
const fmtPrice = (v, currency = "USD") => {
  if (v == null) return "—";
  const symbol = currencySymbol(currency);
  if (v === 0) return `${symbol}0`;
  if (v < 0.01) return `${symbol}${v.toPrecision(2)}`;
  if (v < 1) return `${symbol}${v.toFixed(3)}`;
  return `${symbol}${v.toFixed(2)}`;
};

/** How long the market has kept the company down, and how far off its own range. */
export function drawdownTitle(r) {
  const p = r.price_stats;
  if (!p) return "no price history available";
  return [
    `${p.pct_below_52w_high}% below the 52-week high`,
    `${p.pct_above_52w_low}% above the 52-week low`,
    `${p.pct_below_3y_high}% below the 3-year high`,
    `${p.pct_vs_3y_average >= 0 ? "+" : ""}${p.pct_vs_3y_average}% versus the 3-year average (${fmtPrice(p.average_3y, r.quote_currency ?? r.currency)})`,
    `${p.price_to_3y_median}× the 3-year median price`,
    "\nweekly closing prices — a high here is the best weekly close, not an intraday spike",
  ].join("\n");
}

const fmtCap = (v, currency = "USD") => {
  if (!v) return "—";
  const symbol = currencySymbol(currency);
  for (const [d, s] of [[1e12, "T"], [1e9, "B"], [1e6, "M"]])
    if (v >= d) {
      const scaled = v / d;
      return `${symbol}${scaled.toFixed(s === "B" ? 2 : (scaled < 10 ? 1 : 0))}${s}`;
    }
  return `${symbol}${(v / 1e3).toFixed(0)}K`;
};
