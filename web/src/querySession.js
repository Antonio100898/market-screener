import { normalizeSort } from "./sort.js";
import { hasActiveFilters, unfilteredView } from "./view.js";

export const PAGE_SIZE = 100;
export const initialQueryView = () => ({
  ...unfilteredView(), q: "", trackedOnly: false, sort: [{ key: "ticker", dir: 1 }],
});

/** Whether any filter a dashboard control sets narrows the shared query. */
export function queryFiltersActive(view) {
  return hasActiveFilters(view) || view.trackedOnly;
}
export const emptyQueryState = () => ({ phase: "loading", rows: [], release: null, facets: null,
  overview: null, counts: {}, matched: 0, matchesAnywhere: 0, cursor: null, moreLoading: false, error: null, reload: false, refresh: null, generation: 0, live: null });

export class QueryError extends Error {
  // `reload`: this page's code cannot read the server's contract; only a page reload can recover.
  constructor(message, status = 503, reload = false) { super(message); this.status = status; this.reload = reload; }
}

const record = (value) => value != null && typeof value === "object" && !Array.isArray(value);
const integer = (value) => Number.isSafeInteger(value) && value >= 0;
const fail = () => { throw new QueryError("The server returned an unsupported data response. Reload or try again."); };
const nullableNumber = (value) => value == null || Number.isFinite(value);

export function queryParameters(view, release, cursor) {
  const params = new URLSearchParams({ limit: String(PAGE_SIZE), row_fields: "full" });
  params.set("q", view.q);
  // P/E and market-cap ranges; market cap in billions of USD. An unset bound is absent.
  for (const [field, parameter] of Object.entries({ peMin: "pe_min", peMax: "pe_max", capMin: "cap_min", capMax: "cap_max" })) {
    if (view[field] != null) params.set(parameter, String(view[field]));
  }
  for (const [field, parameter] of Object.entries({ sectors: "sector", venues: "venue", indexes: "index" })) {
    for (const value of view[field]) params.append(parameter, value);
  }
  for (const { key, dir } of normalizeSort(view.sort)) params.append("sort", `${key}:${dir}`);
  if (release != null) params.set("release", String(release));
  if (cursor != null) params.set("cursor", cursor);
  return params;
}

export async function readQueryApi(path, signal, fetcher = fetch) {
  const timeout = new AbortController();
  const abort = () => timeout.abort();
  signal?.addEventListener("abort", abort, { once: true });
  if (signal?.aborted) abort();
  const timer = setTimeout(abort, 15000);
  try {
    const response = await fetcher(`/api/v1/${path}`, { cache: "no-store", signal: timeout.signal,
      headers: { Accept: "application/json" } });
    const body = await response.json().catch((error) => {
      if (error?.name === "AbortError") throw error;
      return null;
    });
    if (timeout.signal.aborted) throw new DOMException("Request canceled", "AbortError");
    if (!response.ok) throw new QueryError(body?.detail?.message ?? (typeof body?.detail === "string" ? body.detail : `Data request failed (HTTP ${response.status}).`), response.status);
    if (!record(body)) fail();
    return body;
  } catch (error) {
    if (signal?.aborted) throw error;
    if (error.name === "AbortError") throw new QueryError("Data request timed out. Try again.");
    throw error;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", abort);
  }
}

export function checkQueryRelease(body, expected) {
  const release = body?.release;
  if (!record(release) || !integer(release.release_id) || release.release_id === 0
    || release.projection_revision !== 1 || !integer(release.total)
    || !Array.isArray(release.engine_revisions) || !release.engine_revisions.every(integer)
    || typeof release.published_at !== "string" || !Number.isFinite(Date.parse(release.published_at))) fail();
  if (expected != null && release.release_id !== expected) fail();
  return release;
}

function checkPage(body, expected) {
  const release = checkQueryRelease(body, expected);
  if (!Array.isArray(body.rows) || body.rows.length > PAGE_SIZE || !integer(body.matched)
    || body.matched > release.total || !record(body.counts) || body.counts.matched !== body.matched
    || !integer(body.matches_anywhere) || body.matches_anywhere > release.total
    || !(body.next_cursor === null || (typeof body.next_cursor === "string" && body.next_cursor.length > 0 && body.next_cursor.length <= 8192))) fail();
  const ids = new Set();
  for (const row of body.rows) {
    const quality = row?.returnQuality;
    if (!record(row) || !integer(row.security_id) || row.security_id === 0 || ids.has(row.security_id)
      || typeof row.ticker !== "string" || !row.ticker || typeof row.name !== "string"
      || typeof row.profile !== "string"
      || ![row.price, row.mcap, row.pe3, row.dividendYield].every(nullableNumber)
      || (row.annual_eps != null && (!record(row.annual_eps) || !Object.values(row.annual_eps).every(nullableNumber)))
      || !record(quality) || !Array.isArray(quality.missingInputs) || !Array.isArray(quality.assumptions)
      || !record(quality.estimatedInputs) || !record(quality.assumedInputs)
      || !Number.isFinite(quality.score) || quality.score < 0 || quality.score > 100) fail();
    ids.add(row.security_id);
  }
  if ((body.rows.length === 0 && body.next_cursor != null) || body.rows.length > body.matched) fail();
  return body;
}

function checkFacets(body, release) {
  checkQueryRelease(body, release);
  for (const key of ["sectors", "venues", "indexes"]) {
    if (!Array.isArray(body[key]) || !body[key].every((item) => Array.isArray(item) && item.length === 2 && typeof item[0] === "string" && integer(item[1]))) fail();
  }
  return body;
}

function checkOverview(body, release) {
  checkQueryRelease(body, release);
  if (!integer(body.members)) fail();
  for (const key of ["pe", "pe3"]) {
    const metric = body[key];
    if (!record(metric) || !integer(metric.count) || metric.count > body.members
      || !(metric.median === null || (Number.isFinite(metric.median) && metric.median > 0))) fail();
  }
  return body;
}

export async function negotiateQuery(read, signal) {
  const [capabilities, status] = await Promise.all([read("capabilities", signal), read("data-status", signal)]);
  if (capabilities?.api_contract_major !== 1 || capabilities.projection_revision !== 1
    || !integer(capabilities.max_page_size) || capabilities.max_page_size < PAGE_SIZE
    || !Array.isArray(capabilities.row_fields) || !capabilities.row_fields.includes("full")) {
    throw new QueryError("This page is older than the data service. Reload the page to continue.", 503, true);
  }
  if (status?.projection_ready !== true || status.query_configuration_ready !== true) {
    throw new QueryError("Published screening data is unavailable. Try again later.");
  }
  const release = checkQueryRelease(status);
  if (status.active_release_id !== release.release_id) fail();
  return { release, refresh: lastRefresh(status.last_refresh), live: liveGeneration(status.live_prices) };
}

/** The generation of the minute prices laid over the release (P-22), or null without them. */
export function liveGeneration(value) {
  return record(value) && integer(value.generation) ? value.generation : null;
}

const LIVE_ROWS = 500;

/** The given release rows with their newest prices; rows the server no longer returns stay as they were. */
export async function readLiveRows(rows, release, signal, read = readQueryApi) {
  const fresh = new Map();
  for (let start = 0; start < rows.length; start += LIVE_ROWS) {
    const ids = rows.slice(start, start + LIVE_ROWS).map((row) => row.security_id);
    const body = await read(`companies/rows?release=${release}&ids=${ids.join(",")}`, signal);
    checkQueryRelease(body, release);
    if (!Array.isArray(body.rows)) fail();
    for (const row of body.rows) {
      if (!record(row) || !integer(row.security_id)) fail();
      fresh.set(row.security_id, row);
    }
  }
  return rows.map((row) => { const next = fresh.get(row.security_id); return next && next.ticker === row.ticker ? next : row; });
}

/** The server's latest daily refresh attempt, or null when none is reported. An
 * unreadable record is dropped: it never blocks the published data. */
export function lastRefresh(value) {
  if (!record(value) || typeof value.status !== "string") return null;
  const text = (item) => (typeof item === "string" && item ? item : null);
  return { status: value.status, step: text(value.failed_step), reason: text(value.reason),
    at: text(value.finished_at) ?? text(value.started_at),
    warnings: Array.isArray(value.warnings) ? value.warnings.filter((item) => text(item)) : [] };
}

/** What the screen says about the daily refresh: a failure while the current release
 * stays live, and any warnings (such as filings that were not refreshed). */
export function refreshNotice(refresh) {
  if (!refresh) return { failure: null, warnings: [] };
  const failure = ["blocked", "failed"].includes(refresh.status)
    ? `Daily data refresh ${refresh.status}${refresh.step ? ` at the ${refresh.step} step` : ""}${refresh.at ? ` (${refresh.at})` : ""}: ${refresh.reason ?? "no reason given"}. The current release stays live.`
    : null;
  return { failure, warnings: refresh.warnings };
}

export async function readPinnedDetail(row, release, assumed, signal, read = readQueryApi) {
  const body = await read(`companies/${row.security_id}?release=${release}&assume_absent_zero=${assumed}`, signal);
  checkQueryRelease(body, release);
  if (body.security_id !== row.security_id || !record(body.row) || body.row.ticker !== row.ticker) fail();
  return { ...body.row, security_id: body.security_id };
}

/** Tracked companies' rows in one release, read one company at a time. A company
 * that is absent, or whose ticker now names another company, is returned as missing. */
export async function readTrackedRows(items, release, signal, read = readQueryApi) {
  const results = await Promise.all(items.map(async (item) => {
    if (!item.ticker) return { missing: item };
    try {
      const body = await read(`companies/by-ticker/${encodeURIComponent(item.ticker)}?release=${release}&assume_absent_zero=false`, signal);
      checkQueryRelease(body, release);
      if (!integer(body.security_id) || !record(body.row) || typeof body.row.ticker !== "string") fail();
      return body.row.cik === item.cik ? { row: { ...body.row, security_id: body.security_id } } : { missing: item };
    } catch (error) {
      if (error.status === 404) return { missing: item };
      throw error;
    }
  }));
  return { rows: results.flatMap((r) => r.row ? [r.row] : []), missing: results.flatMap((r) => r.missing ? [r.missing] : []) };
}

export function createQuerySession(onChange, read = readQueryApi) {
  let state = emptyQueryState(), view, generation = 0, request, checking;
  const emit = (patch) => { state = { ...state, ...patch }; onChange(state); };
  const current = (epoch) => epoch === generation;
  const errorState = (error) => emit({ ...emptyQueryState(), generation, phase: "error", error: error.message, reload: !!error.reload });
  const cancel = () => { generation += 1; request?.abort(); checking?.abort(); };

  const start = async (nextView, mayRestart = true) => {
    cancel(); view = nextView;
    const epoch = generation;
    request = new AbortController();
    const signal = request.signal;
    emit({ ...emptyQueryState(), generation });
    try {
      const { release, refresh, live } = await negotiateQuery(read, signal);
      if (!current(epoch)) return;
      const id = release.release_id;
      const [page, facets, overview] = await Promise.all([
        read(`companies?${queryParameters(view, id)}`, signal).then((body) => checkPage(body, id)),
        read(`facets?release=${id}`, signal).then((body) => checkFacets(body, id)),
        read(`overview?release=${id}`, signal).then((body) => checkOverview(body, id)),
      ]);
      if (!current(epoch)) return;
      emit({ phase: "ready", view: nextView, refresh, live, release: page.release, rows: page.rows, counts: page.counts, matched: page.matched,
        matchesAnywhere: page.matches_anywhere, cursor: page.next_cursor, facets, overview });
    } catch (error) {
      if (!current(epoch)) return;
      request.abort();
      if (error.status === 409 && mayRestart) await start(nextView, false);
      else if (error.status === 409) errorState(new QueryError("The published release changed. Refresh this query to continue."));
      else errorState(error);
    }
  };

  const more = async () => {
    if (state.phase !== "ready" || state.moreLoading || !state.cursor) return;
    const epoch = generation, cursor = state.cursor, id = state.release.release_id;
    emit({ moreLoading: true, error: null });
    try {
      const page = checkPage(await read(`companies?${queryParameters(view, id, cursor)}`, request.signal), id);
      if (!current(epoch)) return;
      const seen = new Set(state.rows.map((row) => row.security_id));
      if (page.rows.some((row) => seen.has(row.security_id)) || page.next_cursor === cursor
        || Object.keys(state.counts).some((key) => state.counts[key] !== page.counts[key])
        || state.rows.length + page.rows.length > state.matched) fail();
      emit({ rows: [...state.rows, ...page.rows], cursor: page.next_cursor, moreLoading: false });
    } catch (error) {
      if (!current(epoch)) return;
      if (error.status === 409) await start(view);
      else emit({ moreLoading: false, error: error.message });
    }
  };

  const check = async () => {
    if (checking || !view) return;
    const epoch = generation;
    const probe = new AbortController(); checking = probe;
    try {
      const { release, refresh, live } = await negotiateQuery(read, probe.signal);
      if (current(epoch) && (state.phase !== "ready" || state.release.release_id !== release.release_id)) await start(view);
      else if (current(epoch) && live !== state.live && !state.moreLoading) {
        // new minute prices: the shown rows take them in place; the query and its order stay
        let rows;
        try { rows = await readLiveRows(state.rows, release.release_id, probe.signal, read); }
        catch (error) {   // the shown prices stay, dated, and the next check tries again
          if (error.status === 409 && current(epoch)) await start(view);
          else if (current(epoch)) emit({ refresh });
          return;
        }
        if (current(epoch)) emit({ refresh, live, rows });
      } else if (current(epoch)) emit({ refresh });
    } catch (error) {
      if (current(epoch)) { request?.abort(); generation += 1; errorState(error); }
    } finally { if (checking === probe) checking = null; }
  };
  return { start, more, check, cancel };
}
