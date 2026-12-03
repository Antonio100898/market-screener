// Which figures in the company panel rest on a zero the filing never reported.
// The company route lists the assumed row fields and the history cells it filled
// with 0; operating returns carry their own assumption lists.

export const ASSUMED_ZERO_TITLE = "Assumed 0, not reported";

const DEBT = ["long_term_debt", "short_term_debt"];

/** Each displayed figure, by key, and the row fields it is computed from. */
const LINE_INPUTS = {
  long_term_debt: ["long_term_debt"],
  short_term_debt: ["short_term_debt"],
  // debt = long + short, reconciled
  lease_adjusted_debt: DEBT,
  total_capitalisation: DEBT,
  debt_to_equity: DEBT,
  working_capital_to_debt: DEBT,
};

const RETURN_KEYS = new Set([
  "nopat_roic", "nopat_return_including_cash", "ronta", "lease_neutral_ronta",
]);

const any = (list) => Array.isArray(list) && list.length > 0;

/** Whether the current value shown for `key` rests on an assumed zero. */
export function assumedNow(row, key, { estimated = false } = {}) {
  if (RETURN_KEYS.has(key)) {
    const source = estimated ? row.operating_returns_estimate : row.operating_returns;
    return any(source?.operating_return_assumptions);
  }
  const fields = new Set(row.assumed_zero?.fields ?? []);
  return (LINE_INPUTS[key] ?? []).some((field) => fields.has(field));
}

/** Whether a fiscal year's ratio cell was filled with 0 or computed from one. */
export function assumedInYear(row, year, key) {
  if (RETURN_KEYS.has(key))
    return any(row.annual_ratios?.[year]?.operating_return_assumptions);
  return (row.assumed_zero?.ratios?.[String(year)] ?? []).includes(key);
}

/** Says when the company panel shows strict values instead of the zero-assumption
 * view: the release has none for this company, or the view could not be loaded. */
export function strictViewNotice(assumedRow, request) {
  const mode = assumedRow?.assumption_mode;
  if (mode?.status === "UNAVAILABLE") return `Strict view: ${mode.note ?? "this release has no zero-assumption view."}`;
  if (request === "failed") return "Strict view: the zero-assumption view could not be loaded; strict filing values are shown.";
  return null;
}
