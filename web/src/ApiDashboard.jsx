import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import AppHeader from "./AppHeader.jsx";
import CompanyTable from "./CompanyTable.jsx";
import DashboardFilters from "./DashboardFilters.jsx";
import MarketReference from "./MarketReference.jsx";
import Detail from "./Detail.jsx";
import IntrinsicValueTool from "./IntrinsicValueTool.jsx";
import { compareRows, rowSortValue, updateSort } from "./sort.js";
import { matcher, readSavedBrowserView, saveView } from "./view.js";
import Portfolio from "./Portfolio.jsx";
import TradeModal from "./TradeModal.jsx";
import { usePage, usePortfolio, useTracked } from "./privateLedger.js";
import { payloadWarnings } from "./warnings.js";
import { createQuerySession, emptyQueryState, initialQueryView, queryFiltersActive, readPinnedDetail, readTrackedRows, refreshNotice } from "./querySession.js";
import WorkspacePresentation from "./WorkspacePresentation.jsx";
import { createWorkspaceSession } from "./workspaceSession.js";

function PinnedDetail({ selected, release, live, onClose, onRestart, ...ledger }) {
  const [row, setRow] = useState(null);
  const [error, setError] = useState(null);
  const [attempt, setAttempt] = useState(0);
  const load = useCallback(async (base, signal, assumed = true) => {
    try { return await readPinnedDetail(base, release, assumed, signal); }
    catch (error) { if (error.status === 409 && !signal?.aborted) onRestart(); throw error; }
  }, [release, onRestart]);
  useEffect(() => {
    const controller = new AbortController();
    setRow(null); setError(null);
    load(selected, controller.signal, false).then((next) => {
      if (!controller.signal.aborted) setRow(next);
    }).catch((error) => {
      if (!controller.signal.aborted) setError(error.message);
    });
    return () => controller.abort();
  }, [selected, load, attempt]);
  // new minute prices (P-22): a new loader makes the panel reload its company quietly
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const loadLive = useCallback((base, signal, assumed) => load(base, signal, assumed), [load, live]);
  if (row) return <Detail row={row} onClose={onClose} loadAssumedRow={loadLive} historyContext={{ security_id: selected.security_id, release_id: release }} {...ledger} />;
  return <><div className="scrim" onClick={onClose} /><aside className="detail clean-detail">
    <button className="close-btn" onClick={onClose} aria-label="Close company details">×</button>
    <h2>{selected.ticker}</h2>
    {error ? <p className="msg err" role="alert">{error} <button onClick={() => setAttempt((value) => value + 1)}>Retry</button></p>
      : <p role="status">Loading company evidence…</p>}
  </aside></>;
}

/** The tracked companies' rows in the shown release. */
// ponytail: one detail request per tracked company; use a server tracked-only query once private queries exist.
function useTrackedRows(list, release, enabled) {
  const [state, setState] = useState({ rows: [], missing: [], loading: true, error: null });
  useEffect(() => {
    if (!enabled || release == null) return undefined;
    const controller = new AbortController();
    setState((old) => ({ ...old, loading: true, error: null }));
    readTrackedRows(list, release, controller.signal)
      .then((result) => setState({ ...result, rows: result.rows.map((row) => ({ ...row, warnings: payloadWarnings(row) })), loading: false, error: null }))
      .catch((error) => { if (!controller.signal.aborted) setState({ rows: [], missing: [], loading: false, error: error.message }); });
    return () => controller.abort();
  }, [list, release, enabled]);
  return state;
}

const dataAsOf = (published) => {
  const date = new Date(published);
  return Number.isNaN(date.getTime()) ? published : date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
};

/** The filters, search and sort this browser saved, in the Vite app's format and key;
 * an unreadable or absent saved view starts unfiltered. */
function savedQueryView() {
  try { return readSavedBrowserView().view; }
  catch { return initialQueryView(); }
}

export default function ApiDashboard({ accountContext = null }) {
  const [view, setView] = useState(savedQueryView);
  const [state, setState] = useState(emptyQueryState);
  const [session] = useState(() => createQuerySession(setState));
  const [selected, setSelected] = useState(null);
  const [columns, setColumns] = useState(undefined);
  const [presentation, setPresentation] = useState(null);
  const workspaceRef = useRef(null), admitted = useRef(false), blocked = useRef(false);
  const sessionContext = useRef(accountContext), requestedContext = useRef(accountContext);
  requestedContext.current = accountContext;
  const contextCurrent = sessionContext.current === accountContext;
  const viewRef = useRef(view);
  const applyView = (next) => { viewRef.current = next; setView(next); };
  const [workspace] = useState(() => createWorkspaceSession((next) => {
    admitted.current = !!next.draft;
    blocked.current = next.applicationBlocked;
    setPresentation(next);
  }, {
    onApply: applyView,
    onColumns: setColumns,
    onClear: () => {
      const draft = workspaceRef.current?.getState().draft;
      if (!draft && !admitted.current) return;
      blocked.current = true;
      session.cancel(); setSelected(null); setState({ ...emptyQueryState(), phase: "idle" });
      applyView(draft ? draft.view : initialQueryView());
      if (!draft) setColumns(undefined);
    },
  }));
  workspaceRef.current = workspace;
  const applicationBlocked = !contextCurrent || (presentation?.applicationBlocked ?? false);
  const visibleView = contextCurrent ? view : initialQueryView();
  const restart = useCallback(() => {
    if (blocked.current || sessionContext.current !== requestedContext.current) return;
    setSelected(null); session.start(viewRef.current);
  }, [session]);
  useEffect(() => {
    sessionContext.current = accountContext;
    workspace.open();
    return () => { workspace.close(); session.cancel(); };
  }, [workspace, session, accountContext]);
  useEffect(() => {
    if (contextCurrent && !blocked.current && view === viewRef.current) session.start(view);
    return session.cancel;
  }, [session, view, applicationBlocked, accountContext]);
  useEffect(() => { setSelected(null); }, [state.generation]);
  useEffect(() => {
    // a private workspace draft is that account's view, not this browser's
    if (!contextCurrent || workspace.getState().draft) return;
    const { q, sectors, venues, indexes, peMin, peMax, capMin, capMax, sort } = view;
    saveView({ q, sectors, venues, indexes, peMin, peMax, capMin, capMax, sort });
  }, [view, contextCurrent]);
  useEffect(() => {
    const check = () => {
      if (!blocked.current && sessionContext.current === requestedContext.current && document.visibilityState !== "hidden") session.check();
    };
    window.addEventListener("focus", check);
    window.addEventListener("online", check);
    document.addEventListener("visibilitychange", check);
    const timer = window.setInterval(check, 60000);
    return () => {
      window.removeEventListener("focus", check);
      window.removeEventListener("online", check);
      document.removeEventListener("visibilitychange", check);
      window.clearInterval(timer);
    };
  }, [session]);
  const changeView = (patch) => {
    if (sessionContext.current !== requestedContext.current) return;
    const draft = workspace.getState().draft;
    if (draft) workspace.patchView(typeof patch === "function" ? patch(draft.view) : patch);
    else applyView({ ...viewRef.current, ...(typeof patch === "function" ? patch(viewRef.current) : patch) });
  };
  const clear = () => changeView((current) => ({ ...initialQueryView(), q: current.q, sort: current.sort }));
  const [page, navigate] = usePage();
  const [portfolioQ, setPortfolioQ] = useState("");
  const [trackedQ, setTrackedQ] = useState("");
  const [tradeTarget, setTradeTarget] = useState(null);
  const { tracked, trackedList, trackingError, toggleTracked } = useTracked();
  const { portfolioData, setPortfolioData, portfolioError, portfolioLoading, loadPortfolio,
    deleteTrade, portfolioCiks, portfolioMatches } = usePortfolio(page, portfolioQ);
  const ready = !applicationBlocked && state.phase === "ready" && state.view === view;
  const notice = refreshNotice(state.refresh);
  const release = ready ? state.release : null;
  const trackedRows = useTrackedRows(trackedList, release?.release_id, page === "tracked");
  const trackedView = useMemo(() => {
    const match = matcher(trackedQ);
    return (match ? match(trackedRows.rows) : [...trackedRows.rows])
      .sort((a, b) => compareRows(a, b, view.sort, rowSortValue));
  }, [trackedRows.rows, trackedQ, view.sort]);
  const rows = state.rows.map((row) => ({ ...row, warnings: payloadWarnings(row) }));
  const more = () => {
    if (!blocked.current && sessionContext.current === requestedContext.current) session.more();
  };
  // As in the file-based screen, the next page loads when the reader nears the end.
  const loadMoreRef = useRef(null);
  const moreRef = useRef(more);
  moreRef.current = more;
  useEffect(() => {
    const node = loadMoreRef.current;
    if (!node || typeof IntersectionObserver === "undefined") return undefined;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) moreRef.current();
    }, { rootMargin: "600px" });
    observer.observe(node);
    return () => observer.disconnect();
  }, [state.cursor, page]);
  const sortBy = (key, additive) => changeView((current) => ({ sort: updateSort(current.sort, key, additive) }));
  const recordTrade = (row) => setTradeTarget(row ?? {});
  const ledger = { tracked, portfolioCiks, onToggleTracked: toggleTracked };
  const header = <AppHeader page={page} onNavigate={navigate} portfolioData={portfolioData} trackedCount={tracked.size}
    summary={release ? `${release.total.toLocaleString()} companies · engine v${release.engine_revisions.join(", ")}` : "Published screening data"}
    q={page === "tracked" ? trackedQ : visibleView.q}
    setQ={page === "tracked" ? setTrackedQ : (q) => changeView({ q })}
    matches={page === "tracked" ? trackedView.length : state.matched}
    portfolioQ={portfolioQ} setPortfolioQ={setPortfolioQ} portfolioMatches={portfolioMatches} />;
  const tradeModal = tradeTarget !== null && portfolioData && (
    // ponytail: the company picker lists loaded and tracked rows only; a search-backed picker can replace it.
    <TradeModal portfolio={portfolioData.portfolio} rows={[...rows, ...trackedRows.rows]}
                initialRow={tradeTarget.cik ? tradeTarget : null}
                onClose={() => setTradeTarget(null)}
                onSaved={(next) => { setPortfolioData(next); setTradeTarget(null); loadPortfolio(); }} />);
  if (page === "portfolio") return <><div className="app">
    {header}
    <Portfolio data={portfolioData} loading={portfolioLoading} error={portfolioError} query={portfolioQ}
               onRecordTrade={recordTrade} onDeleteTrade={deleteTrade} onDataChange={setPortfolioData} />
    {tradeModal}
  </div><IntrinsicValueTool /></>;
  return <><div className="app">
    {header}
    {contextCurrent && presentation && presentation.phase !== "denied" && <WorkspacePresentation state={presentation} session={workspace} />}
    {!applicationBlocked && state.phase === "loading" && <p className="msg" role="status">Loading published screening data…</p>}
    {!applicationBlocked && state.phase === "error" && <p className="msg err" role="alert">{state.error}{" "}
      {state.reload ? <button onClick={() => window.location.reload()}>Reload page</button> : <button onClick={restart}>Retry</button>}</p>}
    {trackingError && <div className="msg err">{trackingError}</div>}
    {release && <>
      <p className="sub release-line">Data as of {dataAsOf(release.published_at)}, release {release.release_id}
        {" · "}<button className="linkish" onClick={restart}>Refresh snapshot</button></p>
      {notice.failure && <p className="msg err refresh-failure" role="alert">{notice.failure}</p>}
      {notice.warnings.map((warning) => <p key={warning} className="msg refresh-warning" role="status">{warning}</p>)}
      {page === "screener" ? <>
        <MarketReference overview={state.overview} />
        <DashboardFilters view={view} onChange={changeView}
          facets={state.facets} total={release.total} matched={state.matched}
          activeFilters={queryFiltersActive(view)} onClear={clear} />
        <CompanyTable rows={rows} sort={view.sort} columns={columns} onSort={sortBy} onSelect={setSelected} {...ledger} />
        {state.error && <p className="msg err" role="alert">{state.error}</p>}
        {state.cursor && <div ref={loadMoreRef} className="load-more" aria-live="polite"><button className="linkish" disabled={state.moreLoading} onClick={more}>
          {state.moreLoading ? "Loading…" : `Load more (${Math.min(100, state.matched - rows.length).toLocaleString()})`}</button></div>}
        {state.matched === 0 && state.matchesAnywhere > 0 && <p className="msg">
          No match inside the current filters, but <b>{state.matchesAnywhere.toLocaleString()}</b> elsewhere.{" "}
          <button className="linkish" onClick={clear}>search everything</button></p>}
        {state.matched === 0 && state.matchesAnywhere === 0 && visibleView.q.trim() &&
          <p className="msg dim">Nothing matches “{visibleView.q.trim()}”.</p>}
      </> : <>
        <div className="filters graham-controls">
          <span className="showing">
            {trackedQ.trim() ? `showing ${trackedView.length.toLocaleString()} of ` : ""}{trackedRows.rows.length.toLocaleString()} tracked compan{trackedRows.rows.length === 1 ? "y" : "ies"} · Research filters do not apply here
          </span>
          <span className="sort-help">Shift-click headers to add sort</span>
        </div>
        {trackedRows.loading && <p className="msg" role="status">Loading tracked companies…</p>}
        {trackedRows.error && <p className="msg err" role="alert">{trackedRows.error}</p>}
        <CompanyTable rows={trackedView} sort={view.sort} columns={columns} onSort={sortBy} onSelect={setSelected} {...ledger} />
        {trackedRows.missing.length > 0 && <p className="msg dim">Not in data release {release.release_id}:{" "}
          {trackedRows.missing.map((item) => item.ticker ?? item.cik).join(", ")}</p>}
        {!trackedRows.loading && trackedList.length === 0 &&
          <p className="msg dim">No tracked companies yet. Click ☆ next to a company in Research to track it.</p>}
      </>}
      {selected && <PinnedDetail key={`${release.release_id}:${selected.security_id}`} selected={selected}
        release={release.release_id} live={state.live} onClose={() => setSelected(null)} onRestart={restart}
        tracked={tracked.has(selected.cik)} onToggleTracked={() => toggleTracked(selected)}
        onRecordTrade={(detailRow) => recordTrade(detailRow ?? selected)} />}
      {tradeModal}
    </>}
  </div><IntrinsicValueTool /></>;
}
