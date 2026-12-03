import { cashFlowEvidence, fcfRevenueHistory, capexOcfHistory } from "./ownerEarnings.js";
import { latestEpsLabel } from "./earningsEvidence.js";

// Ratios shared by the table and the detail panel. P/E and P/TBV are settled
// once, at export; nothing here recomputes them from a price.

/** Balance-sheet and valuation ratios shared by the Research table and detail
 * panel. Missing or non-positive denominators stay unavailable, never zero. */
export function currentRatio(row) {
  return row.current_assets != null && row.current_liabilities > 0
    ? row.current_assets / row.current_liabilities
    : null;
}

export function valuationFx(row) {
  const reporting = row.reporting_currency ?? row.currency ?? "USD";
  const quote = row.quote_currency ?? row.currency ?? "USD";
  if (reporting === quote) return null;
  const fx = Object.hasOwn(row, "valuation_fx") ? row.valuation_fx : row.fx;
  return fx?.base === quote && fx?.counter === reporting
    && Number.isFinite(fx.rate) && fx.rate > 0 ? fx : null;
}

export function valuationPrice(row) {
  const reporting = row.reporting_currency ?? row.currency ?? "USD";
  const quote = row.quote_currency ?? row.currency ?? "USD";
  return reporting === quote ? row.price : row.price_reporting_currency;
}

// Quote-currency amounts in USD, so one range or sort compares US and Japanese
// companies alike. The row's explicit USD rate converts a non-USD quote; without
// one the amount stays unknown.
export function toUsd(row, amount) {
  if (amount == null) return null;
  const quote = row.quote_currency ?? row.currency ?? "USD";
  if (quote === "USD") return amount;
  return row.fx?.base === "USD" && row.fx.counter === quote && row.fx.rate > 0
    ? amount / row.fx.rate : null;
}

export function priceToBook(row) {
  const price = valuationPrice(row);
  return price != null && row.bvps > 0 ? price / row.bvps : null;
}

/** Whether a trailing-figure basis label names year-to-date figures scaled to 12 months (P-21). */
export const isEstimateBasis = (label) => typeof label === "string" && label.startsWith("estimate");

/** The basis label of a new listing's estimated trailing EPS; null for real trailing figures. */
export const ttmEstimate = (row) => (isEstimateBasis(row.ttm_basis) ? row.ttm_basis : null);

const TRAILING = [
  ["ttm_revenue", "TTM revenue", "money", "ttm_revenue_basis"],
  ["ttm_net_income", "TTM net income", "money", "ttm_net_income_basis"],
  ["ttm_operating_income", "TTM operating income", "money", "ttm_operating_income_basis"],
  ["ttm_operating_cash_flow", "TTM operating cash flow", "money", "ttm_cash_flow_basis"],
  ["ttm_capital_expenditure", "TTM capital expenditure", "money", "ttm_cash_flow_basis"],
  ["ttm_free_cash_flow", "TTM free cash flow", "money", "ttm_cash_flow_basis"],
  ["ttm_net_margin", "TTM net margin", "rate", "ttm_net_income_basis"],
  ["ttm_operating_margin", "TTM operating margin", "rate", "ttm_operating_income_basis"],
  ["ttm_fcf_margin", "TTM FCF margin", "rate", "ttm_cash_flow_basis"],
];

/** The trailing figures the payload carries, each with its period basis and source.
 * An absent figure is left out, never shown as zero; margins are percent. */
export function trailingFigures(row) {
  return TRAILING.filter(([key]) => row[key] != null).map(([key, label, kind, basisKey]) => ({
    key, label, kind, value: row[key], basis: row[basisKey] ?? null,
    estimate: isEstimateBasis(row[basisKey]), source: row.sources?.[key] ?? null,
  }));
}

/** Market cap over trailing revenue, else the newest fiscal year's; no positive revenue, no ratio. */
export function priceToSales(row) {
  const price = valuationPrice(row);
  const years = Object.keys(row.annual_ratios ?? {}).map(Number).filter(Number.isFinite);
  const latest = years.length ? row.annual_ratios[Math.max(...years)]?.revenue : null;
  const revenue = row.ttm_revenue ?? latest;
  return price != null && row.shares > 0 && revenue > 0 ? price * row.shares / revenue : null;
}

const ESTIMATED_RETURN_CREDIT = 0.75;

function penalizedQuality(base, debtToEquity, capexOcf) {
  // An unknown uncapped CapEx penalty cannot safely be treated as no penalty.
  if (!Number.isFinite(capexOcf)) return 0;
  const debtDivisor = Number.isFinite(debtToEquity)
    ? 1 + Math.min(debtToEquity, 1) : 2;
  return base / debtDivisor / (1 + capexOcf / 100);
}

/** Bounded returns with fixed weights and debt/CapEx penalties.
 * Missing inputs earn no credit; validated return estimates earn partial credit.
 * Unreported debt may be assumed zero and labelled.
 * The table replaces this base with the weighted percentile base below.
 * Shared facts remain untouched. */
export function returnQuality(row) {
  const assumption = row.return_quality_assumption?.status === "APPLIED"
    ? row.return_quality_assumption : null;
  const estimate = !assumption
    && row.operating_returns_estimate?.status === "CONSERVATIVE_LOWER_BOUND"
    ? row.operating_returns_estimate : null;
  const inputAssumptions = assumption?.input_assumptions ?? {};
  const rankingEstimate = (name, value) => (
    !assumption?.invalid_inputs?.[name]
    && !inputAssumptions[name]?.includes("operating_income")
    // Older overlays did not validate capital and can contain inverted returns.
    && (name === "debt_to_equity" || Object.hasOwn(assumption ?? {}, "invalid_inputs"))
    && Number.isFinite(value) ? value : null
  );
  const roe = Number.isFinite(row.profitability?.on_equity)
    ? row.profitability.on_equity : rankingEstimate("roe", assumption?.roe);
  const metric = (name) => {
    const exact = row.operating_returns?.[name];
    if (Number.isFinite(exact)) return { value: exact, assumed: false, estimated: false };
    if (assumption) {
      const value = rankingEstimate(name, assumption[name]);
      const assumed = (inputAssumptions[name]?.length ?? 0) > 0;
      return {
        value,
        assumed,
        estimated: Number.isFinite(value) && assumed,
      };
    }
    const lowerBound = estimate?.[name];
    return Number.isFinite(lowerBound)
      ? { value: lowerBound, assumed: false, estimated: true }
      : { value: null, assumed: false, estimated: false };
  };
  const roicMetric = metric("nopat_roic");
  const rontaMetric = metric("ronta");
  const roic = roicMetric.value;
  const ronta = rontaMetric.value;
  const fcfRevenue = fcfRevenueHistory(row);
  const capexOcf = capexOcfHistory(row);
  const cashFlow = cashFlowEvidence(row);
  const cashFlowMissing = !cashFlow.fcf || !cashFlow.ocf;
  const debt = Number.isFinite(row.debt_to_equity)
    ? row.debt_to_equity : rankingEstimate("debt_to_equity", assumption?.debt_to_equity);
  const debtToEquity = Number.isFinite(debt) && debt >= 0 ? debt : null;
  const returns = [[roe, 1],
    [roic, roicMetric.estimated ? ESTIMATED_RETURN_CREDIT : 1],
    [ronta, rontaMetric.estimated ? ESTIMATED_RETURN_CREDIT : 1],
    [fcfRevenue.median, 1]].filter(([value]) => Number.isFinite(value));
  const values = returns.map(([value]) => value);
  const returnScore = cashFlowMissing ? 0 : values.length
    ? returns.reduce((sum, [value, credit]) => sum + credit * (50 + 50 * (value / (20 + Math.abs(value)))), 0) / 4
    : 0;
  const missingInputs = Object.entries({
    ROE: roe, ROIC: roic, RONTA: ronta, "FCF/revenue": fcfRevenue.median,
    "D/E": debtToEquity, "CapEx/OCF": capexOcf.median,
  }).filter(([, value]) => !Number.isFinite(value)).map(([name]) => name);
  const assumedInputs = {
    roe: !Number.isFinite(row.profitability?.on_equity) && (inputAssumptions.roe?.length ?? 0) > 0,
    roic: roicMetric.assumed,
    ronta: rontaMetric.assumed,
    debtToEquity: !Number.isFinite(row.debt_to_equity) && (inputAssumptions.debt_to_equity?.length ?? 0) > 0,
  };
  const selectedReturns = { roe, nopat_roic: roic, ronta };
  const invalidInputs = Object.fromEntries(Object.entries(assumption?.invalid_inputs ?? {})
    .filter(([name]) => !Number.isFinite(selectedReturns[name])));
  return {
    score: penalizedQuality(returnScore, debtToEquity, capexOcf.median),
    returnScore,
    missingInputs,
    inputsPresent: 6 - missingInputs.length,
    noReturnEvidence: values.length === 0,
    cashFlowMissing,
    roe: Number.isFinite(roe) ? roe : null,
    roic: Number.isFinite(roic) ? roic : null,
    ronta: Number.isFinite(ronta) ? ronta : null,
    fcfRevenue: fcfRevenue.median,
    fcfRevenueYears: fcfRevenue.yearsPresent,
    capexOcf: capexOcf.median,
    capexOcfYears: capexOcf.yearsPresent,
    debtToEquity: Number.isFinite(debtToEquity) && debtToEquity >= 0 ? debtToEquity : null,
    assumptionMode: assumption != null,
    assumptionApplied: Object.values(assumedInputs).some(Boolean),
    assumedInputs,
    debtAssumed: assumedInputs.debtToEquity && debtToEquity != null,
    estimated: roicMetric.estimated || rontaMetric.estimated,
    estimatedInputs: {
      roic: roicMetric.estimated,
      ronta: rontaMetric.estimated,
    },
    assumptions: assumption?.applied ?? estimate?.operating_return_assumptions ?? [],
    estimateNote: assumption?.note ?? estimate?.note ?? null,
    invalidInputs,
  };
}

export function returnQualityPercentiles(rows) {
  const qualities = rows.map(returnQuality);
  const metrics = [["roe", false], ["roic", false], ["ronta", false], ["fcfRevenue", false],
    ["capexOcf", true], ["debtToEquity", true]];
  const cohorts = Object.fromEntries(metrics.map(([key]) => [key,
    qualities.map((quality) => quality[key]).filter(Number.isFinite).sort((a, b) => a - b)]));
  const percentile = (key, value, lowerBetter) => {
    const cohort = cohorts[key]; let low = 0; let high = cohort.length;
    while (low < high) { const middle = (low + high) >> 1; if (cohort[middle] <= value) low = middle + 1; else high = middle; }
    const rank = cohort.length < 2 ? 1 : (low - 1) / (cohort.length - 1);
    return 100 * (lowerBetter ? 1 - rank : rank);
  };
  return qualities.map((quality) => {
    if (quality.cashFlowMissing) return { ...quality, score: 0, returnScore: 0 };
    const highDebt = quality.debtToEquity == null || quality.debtToEquity >= 1;
    const weights = { roe: highDebt ? 5.8333333333 : 15.8333333333, roic: 15.8333333333,
      ronta: 15.8333333333, fcfRevenue: 22.5, capexOcf: 20, debtToEquity: highDebt ? 20 : 10 };
    let weighted = 0;
    for (const [key, lowerBetter] of metrics) if (Number.isFinite(quality[key])) {
      const credit = quality.estimatedInputs[key] ? ESTIMATED_RETURN_CREDIT : 1;
      weighted += weights[key] * percentile(key, quality[key], lowerBetter) * credit;
    }
    const totalWeight = Object.values(weights).reduce((sum, weight) => sum + weight, 0);
    const returnScore = weighted / totalWeight;
    return {
      ...quality,
      score: penalizedQuality(returnScore, quality.debtToEquity, quality.capexOcf),
      returnScore,
      highDebtWeight: highDebt,
    };
  });
}

/** A missing operating margin is materially different from a zero margin.
 * The filing must provide a same-period operating-income/revenue basis; the UI
 * says when it did not instead of leaving an unexplained dash. */
export function reportedRate(value) {
  return value == null ? "Not available" : `${Number(value).toFixed(1)}%`;
}

/** Graham smoothed a lucky or disastrous single year by pricing the average of
 * several: current price over the mean of the three latest annual EPS. TTM is
 * deliberately not mixed in — the annual series is the only dated one we have.
 * Null when years are missing, the average is not positive, or the newest year
 * is too old to price (dormant filers keep tickers and stale earnings). */
export function pe3(row) {
  const eps = row.annual_eps;
  const price = valuationPrice(row);
  if (!eps || !price) return null;
  const years = Object.keys(eps).map(Number).sort((a, b) => b - a).slice(0, 3);
  if (years.length < 3) return null;
  if (latestEpsLabel(eps, row.latest_fy) > years[0]) return null;
  const priceYear = Number((row.price_asof ?? "").slice(0, 4));
  if (priceYear && years[0] < priceYear - 2) return null;
  const avg = (eps[years[0]] + eps[years[1]] + eps[years[2]]) / 3;
  return avg > 0 ? price / avg : null;
}

/** Median of usable valuation multiples. A loss-making company has no meaningful
 * positive P/E, and missing evidence stays missing rather than becoming zero. */
export function medianPositive(values) {
  const usable = values
    .filter((value) => Number.isFinite(value) && value > 0)
    .sort((a, b) => a - b);
  if (!usable.length) return null;
  const middle = Math.floor(usable.length / 2);
  return usable.length % 2
    ? usable[middle]
    : (usable[middle - 1] + usable[middle]) / 2;
}

/** Valuation reference for one index over the complete, unfiltered UI universe.
 * Current P/E is the export-settled `pe`; it is never recomputed here. */
export function indexValuation(rows, indexName) {
  const members = rows.filter((row) => row.idx?.includes(indexName));
  const peValues = members
    .map((row) => row.pe)
    .filter((value) => Number.isFinite(value) && value > 0);
  const pe3Values = members
    .map((row) => row.pe3)
    .filter((value) => Number.isFinite(value) && value > 0);
  return {
    members: members.length,
    pe: { median: medianPositive(peValues), count: peValues.length },
    pe3: { median: medianPositive(pe3Values), count: pe3Values.length },
  };
}

/** Trailing P/E as the Research table filters, sorts and shows it: the
 * export-settled `pe`. Export prices only positive earnings, so a stored 0 is a
 * positive multiple that rounded away at two decimals: below 0.01, never zero. */
export const TINY_PE = 0.005;
export function tablePe(row) {
  if (row.pe == null) return null;
  return row.pe === 0 ? TINY_PE : row.pe;
}
