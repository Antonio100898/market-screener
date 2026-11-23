import test from "node:test";
import assert from "node:assert/strict";
import { priceToSales } from "../src/screen.js";

test("P/S is market cap over trailing revenue", () => {
  assert.equal(priceToSales({ price: 10, shares: 100, ttm_revenue: 500 }), 2);
});

test("P/S falls back to the newest fiscal year's revenue", () => {
  const row = { price: 10, shares: 100, annual_ratios: { 2023: { revenue: 100 }, 2024: { revenue: 250 } } };
  assert.equal(priceToSales(row), 4);
});

test("P/S is blank without positive revenue, shares or price", () => {
  assert.equal(priceToSales({ price: 10, shares: 100, ttm_revenue: 0 }), null);
  assert.equal(priceToSales({ price: 10, shares: 100 }), null);
  assert.equal(priceToSales({ price: null, shares: 100, ttm_revenue: 5 }), null);
  assert.equal(priceToSales({ price: 10, shares: null, ttm_revenue: 5 }), null);
});
