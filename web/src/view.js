import { compareRows, rowSortValue, tableSort } from "./sort.js";
import { tablePe } from "./screen.js";
import { initialQueryView } from "./querySession.js";

// Filters, sort and scroll position survive a refresh. Kept in localStorage rather
// than the URL: this is a working view you return to, not something you link to,
// and Sets serialise badly as query strings.
const KEY = "screener-view";

/** Every table-filter control in its genuinely unfiltered state. Range bounds are
 * null when unset; market cap bounds are billions of USD. */
export function unfilteredView() {
  return {
    sectors: [],
    venues: [],
    indexes: [],
    peMin: null,
    peMax: null,
    capMin: null,
    capMax: null,
  };
}

export const PE_STOPS = Array.from({ length: 51 }, (_, i) => i);   // 0..50; the right end is 50+
// $B, roughly logarithmic so micro caps and mega caps both get room
export const CAP_STOPS = [0, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 25, 50, 100, 250, 500, 1000];
export const fmtCapStop = (b) => (b === 0 ? "$0" : b < 1 ? `$${Math.round(b * 1000)}M` : b >= 1000 ? `$${b / 1000}T` : `$${b}B`);

const selected = (value) => value?.size ?? value?.length ?? 0;

/** Whether the table is narrower than the full loaded universe. */
export function hasActiveFilters(view) {
  return selected(view.sectors) > 0
    || selected(view.venues) > 0
    || selected(view.indexes) > 0
    || [view.peMin, view.peMax, view.capMin, view.capMax].some((bound) => bound != null);
}

/** Whether a value lies inside an optional [min, max] range. A missing value is
 * outside any range that has a bound; it is never treated as zero. */
export function inRange(value, min, max) {
  if (min == null && max == null) return true;
  if (value == null) return false;
  return (min == null || value >= min) && (max == null || value <= max);
}

const DEFAULTS = {
  q: "",
  ...unfilteredView(),
  sort: { key: "fit", dir: 1 },
  scroll: 0,
};

const TABLE_SORT_KEYS = new Set([
  "ticker", "name", "sector", "eps10", "returns", "mcap", "price", "offhigh",
  "pe", "pe3", "dividend",
]);

const SAVED_SORT_KEYS = new Set([...TABLE_SORT_KEYS, "grade", "ptbv", "fit"]);
const labels = (value) => Array.isArray(value) && value.every((item) => typeof item === "string");
const bound = (value) => value === null || (Number.isFinite(value) && value >= 0);

/** The Research view saved in this browser, as the shared dashboard's view.
 * Both use the same filters, so nothing is translated or dropped. */
export function readSavedBrowserView(storage = localStorage) {
  let raw;
  try { raw = storage.getItem(KEY); }
  catch { throw new Error("This browser's saved view could not be read."); }
  if (raw === null) throw new Error("No saved browser view was found.");
  if (typeof raw !== "string" || new TextEncoder().encode(raw).length > 65536)
    throw new Error("This browser's saved view is too large or unsupported.");
  let saved;
  try { saved = JSON.parse(raw); }
  catch { throw new Error("This browser's saved view is not valid JSON."); }
  if (saved === null || typeof saved !== "object" || Array.isArray(saved)
    || Object.keys(saved).some((key) => !Object.hasOwn(DEFAULTS, key)))
    throw new Error("This browser's saved view has unsupported fields.");
  if (Object.hasOwn(saved, "scroll") && (!Number.isFinite(saved.scroll) || saved.scroll < 0))
    throw new Error("This browser's saved scroll position is invalid.");
  const { scroll, ...view } = { ...DEFAULTS, ...saved };
  if (typeof view.q !== "string" || !labels(view.sectors) || !labels(view.venues) || !labels(view.indexes)
    || ![view.peMin, view.peMax, view.capMin, view.capMax].every(bound))
    throw new Error("This browser's saved view has unsupported fields.");
  const sorts = Array.isArray(view.sort) ? view.sort : [view.sort];
  if (!sorts.length || sorts.some((item) => !item || typeof item !== "object" || Array.isArray(item)
    || Object.keys(item).length !== 2 || !Object.hasOwn(item, "key") || !Object.hasOwn(item, "dir")
    || !SAVED_SORT_KEYS.has(item.key) || ![1, -1].includes(item.dir)))
    throw new Error("This browser's saved sort is unsupported.");
  return {
    view: {
      ...initialQueryView(), q: view.q, sectors: view.sectors, venues: view.venues, indexes: view.indexes,
      peMin: view.peMin, peMax: view.peMax, capMin: view.capMin, capMax: view.capMax,
      sort: tableSort(view.sort, TABLE_SORT_KEYS),
    },
    excludedScroll: Object.hasOwn(saved, "scroll"),
  };
}

export function loadView() {
  try {
    return { ...DEFAULTS, ...(JSON.parse(localStorage.getItem(KEY)) || {}) };
  } catch {
    return { ...DEFAULTS };   // corrupt or unavailable storage must not break the app
  }
}

let pending = null;
let pendingPatch = null;

export function saveView(patch) {
  // scrolling fires constantly; coalesce writes into one per frame. Patches made
  // before the frame runs are merged in memory: storage does not hold them yet,
  // so rebuilding from storage alone would drop every patch but the last.
  pendingPatch = { ...pendingPatch, ...patch };
  if (pending != null) return;
  pending = requestAnimationFrame(() => {
    const next = { ...loadView(), ...pendingPatch };
    pending = null;
    pendingPatch = null;
    try {
      localStorage.setItem(KEY, JSON.stringify(next));
    } catch {
      /* private mode or quota — the view simply will not persist */
    }
  });
}

/** Browsers restore scroll before the rows exist, which lands in the wrong place. */
export function takeOverScrollRestoration() {
  if ("scrollRestoration" in history) history.scrollRestoration = "manual";
}

// OR semantics: any typed word matching any field keeps the row. Short and
// common words are dropped first, or "pays no dividend" would match half the
// market on "no". The whole phrase is always tried too, so exact wording wins.
const STOPWORDS = new Set(["the", "and", "for", "with", "not", "are", "was", "its", "inc", "corp"]);

export function matcher(query) {
  const phrase = query.trim().toLowerCase();
  if (!phrase) return null;
  const words = phrase
    .split(/[\s,]+/)
    .filter((w) => w.length > 2 && !STOPWORDS.has(w));
  const needles = words.length ? [phrase, ...words] : [phrase];
  return (rows) => rows.filter((r) => needles.some((n) => r.hay.includes(n)));
}

/** The Research list as the browser-side screen computes it: filters, search, then sort.
 * Sets hold the selected sectors, venues and indexes ("Outside" means no index). */
export function screenRows(rows, { q, sort, sectors, venues, indexes, peMin, peMax, capMin, capMax }) {
  const match = matcher(q);
  let out = rows;
  if (sectors.size) out = out.filter((r) => sectors.has(r.sector ?? "Unclassified"));
  if (venues.size) out = out.filter((r) => venues.has(r.exchange));
  if (indexes.size)
    out = out.filter((r) =>
      r.idx.some((m) => indexes.has(m)) || (indexes.has("Outside") && r.idx.length === 0));
  // Market cap is compared in USD; a company that cannot be sized in USD is
  // excluded by any bound. A P/E bound is meaningful only for positive
  // earnings, so missing or non-positive multiples never fall inside it.
  out = out.filter((r) => inRange(r.mcapUsd == null ? null : r.mcapUsd / 1e9, capMin, capMax));
  if (peMin != null || peMax != null) out = out.filter((r) => {
    const value = tablePe(r);
    return value != null && value > 0 && inRange(value, peMin, peMax);
  });
  if (match) out = match(out);
  return out.sort((a, b) => compareRows(a, b, sort, rowSortValue));
}
