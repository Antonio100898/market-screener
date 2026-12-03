import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import Detail from "./Detail.jsx";
import MultiSelect from "./MultiSelect.jsx";
import RangeSlider from "./RangeSlider.jsx";
import { epsEvidence } from "./EarningsEvidence.jsx";
import AppHeader from "./AppHeader.jsx";
import CompanyTable from "./CompanyTable.jsx";
import MarketReference from "./MarketReference.jsx";
import { CAP_STOPS, PE_STOPS, fmtCapStop, hasActiveFilters, loadView, matcher, saveView, screenRows,
         takeOverScrollRestoration, unfilteredView } from "./view.js";
import { indexValuation, pe3, toUsd,
         returnQualityPercentiles, valuationPrice } from "./screen.js";
import { compareRows, normalizeSort, rowSortValue, tableSort, updateSort } from "./sort.js";
import { payloadWarnings } from "./warnings.js";
import Portfolio from "./Portfolio.jsx";
import TradeModal from "./TradeModal.jsx";
import { usePage, usePortfolio, useTracked } from "./privateLedger.js";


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
  const [page, navigate] = usePage();
  const [portfolioQ, setPortfolioQ] = useState("");
  const [trackedQ, setTrackedQ] = useState("");
  const [tradeTarget, setTradeTarget] = useState(null);
  const { tracked, trackingError, toggleTracked } = useTracked();
  const { portfolioData, setPortfolioData, portfolioError, portfolioLoading, loadPortfolio,
    deleteTrade, portfolioCiks, portfolioMatches } = usePortfolio(page, portfolioQ);

  const load = useCallback(() => {
    // cache-bust so a finished sync shows immediately rather than the stale payload
    fetch(`/dashboard.json?t=${Date.now()}`)
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then((next) => { setData(next); setError(null); })
      .catch((e) => setError(e.message));
  }, []);

  useEffect(load, [load]);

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
        eps10: epsEvidence(r.annual_eps, r.latest_fy),
        netNet: r.ncavps != null && financialPrice != null
          && r.ncavps > 0 && financialPrice <= r.ncavps,
        idx: r.index_memberships ?? [],
        pe3: pe3(r),
        returnQuality: returnQualities[index],
        dividendYield: r.dividend_yield ?? null,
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

  const view = useMemo(() => screenRows(rows, {
    q, sort, sectors: sectors_, venues, indexes: idxSel, peMin, peMax, capMin, capMax,
  }), [rows, q, sort, sectors_, venues, idxSel, peMin, peMax, capMin, capMax]);

  // The Tracked tab lists every tracked company, whatever the Research filters;
  // only its own search narrows it.
  const trackedAll = useMemo(() => rows.filter((r) => tracked.has(r.cik)), [rows, tracked]);
  const trackedView = useMemo(() => {
    const match = matcher(trackedQ);
    return (match ? match(trackedAll) : [...trackedAll])
      .sort((a, b) => compareRows(a, b, sort, rowSortValue));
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
        <div className="msg err">
          No data yet — {error}
          <br />
          The server builds this file automatically; run <code>make export</code> to build it now.
        </div>
      </div>
    );
  if (!data) return <div className="msg">Loading universe…</div>;

  const sortBy = (key, additive) => setSort((current) => updateSort(current, key, additive));
  const recordTrade = (row) => setTradeTarget(row ?? {});

  if (page === "portfolio") return (
    <div className="app">
      <AppHeader page={page} onNavigate={navigate} summary={`${rows.length.toLocaleString()} companies · engine v${data.engine_version}`}
                 portfolioData={portfolioData} portfolioQ={portfolioQ}
                 setPortfolioQ={setPortfolioQ} portfolioMatches={portfolioMatches}
                 trackedCount={tracked.size} />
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
      <AppHeader page={page} onNavigate={navigate} summary={`${rows.length.toLocaleString()} companies · engine v${data.engine_version}`}
                 portfolioData={portfolioData} q={page === "tracked" ? trackedQ : q}
                 setQ={page === "tracked" ? setTrackedQ : setQ} matches={shown.length}
                 trackedCount={tracked.size} />

      {page === "screener" && <MarketReference overview={sp500} />}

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

      <CompanyTable rows={shown.slice(0, visibleCount)} sort={sort} onSort={sortBy} onSelect={setSelected}
                    tracked={tracked} portfolioCiks={portfolioCiks} onToggleTracked={toggleTracked} />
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

