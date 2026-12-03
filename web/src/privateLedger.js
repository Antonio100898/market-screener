import { useCallback, useEffect, useMemo, useState } from "react";
import { fetchJson, send } from "./api.js";
import { matchesPortfolio, matchesPortfolioAsset, openPortfolioCiks } from "./portfolio.js";

// The owner's tracked companies and portfolio ledger, kept by FastAPI. Research
// and the tracked/portfolio pages share them, whichever data source lists companies.

const PAGES = { "#portfolio": "portfolio", "#tracked": "tracked" };
const pageFromHash = () => PAGES[window.location.hash] ?? "screener";

/** Research, Tracked or Portfolio, kept in the URL hash. */
export function usePage() {
  const [page, setPage] = useState(pageFromHash);
  useEffect(() => {
    const changed = () => setPage(pageFromHash());
    window.addEventListener("hashchange", changed);
    return () => window.removeEventListener("hashchange", changed);
  }, []);
  const navigate = (next) => {
    window.location.hash = next === "screener" ? "" : next;
    setPage(next);
  };
  return [page, navigate];
}

export function useTracked() {
  const [tracked, setTracked] = useState(new Set());
  const [trackedList, setTrackedList] = useState([]);
  const [trackingError, setTrackingError] = useState(null);

  useEffect(() => {
    fetch("/tracked")
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then((d) => {
        if (!Array.isArray(d.tracked)) throw new Error("invalid tracking response");
        setTrackedList(d.tracked);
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
      setTrackedList((prev) => on ? prev.filter((item) => item.cik !== row.cik)
        : [{ cik: row.cik, ticker: row.ticker, name: row.name }, ...prev]);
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
  return { tracked, trackedList, trackingError, toggleTracked };
}

export function usePortfolio(page, query) {
  const [portfolioData, setPortfolioData] = useState(null);
  const [portfolioError, setPortfolioError] = useState(null);
  const [portfolioLoading, setPortfolioLoading] = useState(true);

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
  const portfolioMatches = useMemo(() => [
    ...(portfolioData?.positions ?? []),
    ...(portfolioData?.assets?.bonds ?? []),
    ...(portfolioData?.assets?.crypto ?? []),
  ].filter((holding) => holding.cik
    ? matchesPortfolio(holding, query)
    : matchesPortfolioAsset(holding, query)).length, [portfolioData, query]);

  return { portfolioData, setPortfolioData, portfolioError, portfolioLoading, loadPortfolio,
    deleteTrade, portfolioCiks, portfolioMatches };
}
