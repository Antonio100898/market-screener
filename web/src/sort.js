import { tablePe } from "./screen.js";

const DEFAULT_SORT = { key: "fit", dir: 1 };

export function normalizeSort(value) {
  const candidates = Array.isArray(value) ? value : [value];
  const seen = new Set();
  const result = [];

  for (const item of candidates) {
    if (!item || typeof item.key !== "string" || seen.has(item.key)) continue;
    seen.add(item.key);
    result.push({ key: item.key, dir: item.dir === -1 ? -1 : 1 });
  }
  return result.length ? result : [{ ...DEFAULT_SORT }];
}

export function updateSort(value, key, additive = false) {
  const current = normalizeSort(value);
  if (!additive) {
    const direction = current[0].key === key ? -current[0].dir : 1;
    return [{ key, dir: direction }];
  }

  const existing = current.findIndex((item) => item.key === key);
  if (existing === -1) return [...current, { key, dir: 1 }];
  return current.map((item, index) =>
    index === existing ? { ...item, dir: -item.dir } : item
  );
}

export function compareRows(a, b, sorts, valueOf) {
  for (const { key, dir } of normalizeSort(sorts)) {
    const x = valueOf(a, key);
    const y = valueOf(b, key);

    // Missing values stay last for this criterion in either direction. If both
    // are missing, the next requested sort column still gets a chance to decide.
    if (x == null || y == null) {
      if (x == null && y == null) continue;
      return x == null ? 1 : -1;
    }

    const comparison = typeof x === "string" ? x.localeCompare(y) : x - y;
    if (comparison) return comparison * dir;
  }
  return (a.ticker ?? "").localeCompare(b.ticker ?? "");
}

const LEGACY_SORT_KEYS = new Set(["grade", "ptbv", "fit"]);
const DEFAULT_TABLE_SORT = { key: "mcap", dir: 1 };

/** A saved sort restricted to the table's sortable keys. Retired grade/fit keys
 * become market cap (largest first), and an empty result falls back to it too, so
 * the default order is a real sort on a visible column. */
export function tableSort(saved, allowed) {
  const kept = normalizeSort(saved)
    .map((item) => (LEGACY_SORT_KEYS.has(item.key) ? { ...DEFAULT_TABLE_SORT } : item))
    .filter((item) => allowed.has(item.key));
  return kept.length ? normalizeSort(kept) : [{ ...DEFAULT_TABLE_SORT }];
}

// null means "no value" — never a number. Returning Infinity here would park
// those rows at the top as soon as the sort flipped to descending.
/** A table row's value for a sort key, as compareRows reads it. */
export function rowSortValue(r, key) {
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
