import test from "node:test";
import assert from "node:assert/strict";

import {
  matchesPortfolio, matchesPortfolioAsset, openPortfolioCiks, portfolioHoldingCount,
  prefillPrice,
} from "../src/portfolio.js";


test("portfolio search matches ticker and company name case-insensitively", () => {
  const paypal = { ticker: "PYPL", name: "PayPal Holdings, Inc." };

  assert.equal(matchesPortfolio(paypal, "pypl"), true);
  assert.equal(matchesPortfolio(paypal, "PAYPAL"), true);
  assert.equal(matchesPortfolio(paypal, "Adobe"), false);
});


test("portfolio multi-word search uses the same OR behavior as Research", () => {
  const paypal = { ticker: "PYPL", name: "PayPal Holdings, Inc." };

  assert.equal(matchesPortfolio(paypal, "Adobe PayPal"), true);
});


test("research holding markers include only positive open portfolio positions", () => {
  const ciks = openPortfolioCiks({ positions: [
    { cik: "0001", quantity: 2 },
    { cik: "0002", quantity: "0" },
    { cik: "0003", quantity: -1 },
    { cik: null, quantity: 4 },
  ] });

  assert.deepEqual([...ciks], ["0001"]);
});


test("portfolio search includes manual asset identifiers, names and notes", () => {
  const bond = { symbol: "US91282C", name: "US Treasury note", note: "retirement account" };

  assert.equal(matchesPortfolioAsset(bond, "treasury"), true);
  assert.equal(matchesPortfolioAsset(bond, "91282"), true);
  assert.equal(matchesPortfolioAsset(bond, "retirement"), true);
  assert.equal(matchesPortfolioAsset(bond, "bitcoin"), false);
});


test("portfolio holding count includes stocks, bonds and crypto", () => {
  assert.equal(portfolioHoldingCount({
    positions: [{ cik: "1" }],
    assets: { bonds: [{ id: 1 }, { id: 2 }], crypto: [{ id: 3 }] },
  }), 4);
  assert.equal(portfolioHoldingCount({ summary: { holdings: 7 } }), 7);
});

test("a fill price is pre-filled only from a quote in the ledger currency", () => {
  assert.equal(prefillPrice({ price: 101.5 }, "USD"), "101.5", "US rows quote in USD");
  assert.equal(prefillPrice({ price: 13.47, quote_currency: "USD", currency: "CNY" }, "USD"), "13.47");
  assert.equal(prefillPrice({ price: 1300, quote_currency: "JPY", currency: "JPY" }, "USD"), "",
    "a yen quote never becomes a dollar fill price");
  assert.equal(prefillPrice({ price: null }, "USD"), "");
  assert.equal(prefillPrice(null, "USD"), "");
});
