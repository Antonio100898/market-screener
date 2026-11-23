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
