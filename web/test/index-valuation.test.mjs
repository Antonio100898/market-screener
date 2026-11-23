import assert from "node:assert/strict";
import test from "node:test";
import { currentRatio, indexValuation, medianPositive, priceToBook, reportedRate, valuationPrice } from "../src/screen.js";

const row = ({ index = "S&P 500", pe = null, pe3 = null, ...extra } = {}) => ({
  idx: index ? [index] : [],
  pe,
  pe3,
  ...extra,
});

test("medianPositive averages the middle pair and never treats missing values as zero", () => {
  assert.equal(medianPositive([null, -4, 0, 10, 30, Number.POSITIVE_INFINITY]), 20);
  assert.equal(medianPositive([null, 0, -2]), null);
});

test("a missing reported rate is distinguished from a zero rate", () => {
  assert.equal(reportedRate(null), "Not available");
  assert.equal(reportedRate(0), "0.0%");
  assert.equal(reportedRate(12.114), "12.1%");
});

test("Research balance-sheet ratios preserve missing and invalid denominators", () => {
  assert.equal(currentRatio({ current_assets: 300, current_liabilities: 100 }), 3);
  assert.equal(currentRatio({ current_assets: 300, current_liabilities: 0 }), null);
  assert.equal(currentRatio({ current_assets: null, current_liabilities: 100 }), null);
  assert.equal(priceToBook({ price: 20, bvps: 8 }), 2.5);
  assert.equal(priceToBook({ price: 20, bvps: -8 }), null);
  assert.equal(priceToBook({ price: null, bvps: 8 }), null);
});

test("valuation ratios use the explicitly converted statement-currency price", () => {
  const foreign = {
    price: 200,
    price_reporting_currency: 30000,
    reporting_currency: "JPY",
    quote_currency: "USD",
    bvps: 12000,
  };
  assert.equal(valuationPrice(foreign), 30000);
  assert.equal(priceToBook(foreign), 2.5);
  assert.equal(valuationPrice({ ...foreign, price_reporting_currency: null }), null);
});

test("index valuation uses the full named-index cohort and reports usable denominators", () => {
  const result = indexValuation([
    row({ pe: 10, pe3: 12 }),
    row({ pe: 30, pe3: 42 }),
    row({ pe: null, pe3: -5 }),
    row({ pe: 0, pe3: null }),
    row({ index: "DJIA", pe: 1, pe3: 2 }),
  ], "S&P 500");

  assert.deepEqual(result, {
    members: 4,
    pe: { median: 20, count: 2 },
    pe3: { median: 27, count: 2 },
  });
});

test("current P/E comes from settled criterion 1 rather than browser arithmetic", () => {
  const result = indexValuation([
    row({ pe: 14, pe3: 16, price: 999, ttm_eps: 1 }),
  ], "S&P 500");

  assert.equal(result.pe.median, 14);
});
