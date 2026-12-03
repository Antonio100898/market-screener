import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";
import { trailingFigures } from "../src/screen.js";

const estimate = "estimate: 9 months to 2026-09-30 scaled to 12";
const newListing = {
  cik: "0001234567", ticker: "SPCX", name: "New listing", currency: "USD", price: 10, shares: 1e9, pe: 25,
  ttm_basis: estimate, ttm_eps: 0.4,
  ttm_revenue: 4e9, ttm_revenue_basis: estimate,
  ttm_net_income: 4e8, ttm_net_income_basis: estimate,
  ttm_operating_income: 6e8, ttm_operating_income_basis: estimate,
  ttm_operating_cash_flow: 9e8, ttm_capital_expenditure: 5e8, ttm_free_cash_flow: 4e8, ttm_cash_flow_basis: estimate,
  ttm_net_margin: 10, ttm_operating_margin: null, ttm_fcf_margin: 10,
  sources: { ttm_revenue: { tag: "Revenues", form: "10-Q", accn: "0001234567-26-000009", start: "2026-01-01", end: "2026-09-30" } },
};

test("trailing figures keep their basis, mark estimates and leave absent figures out", () => {
  const figures = trailingFigures(newListing);
  assert.deepEqual(figures.map((f) => f.key), ["ttm_revenue", "ttm_net_income", "ttm_operating_income",
    "ttm_operating_cash_flow", "ttm_capital_expenditure", "ttm_free_cash_flow", "ttm_net_margin", "ttm_fcf_margin"]);
  assert.ok(figures.every((f) => f.estimate && f.basis === estimate));
  assert.equal(figures[0].source.accn, "0001234567-26-000009");
  const reported = trailingFigures({ ttm_revenue: 5e9, ttm_revenue_basis: "12 months to 2026-09-30", ttm_net_margin: 0 });
  assert.deepEqual(reported.map((f) => [f.key, f.estimate, f.value]), [["ttm_revenue", false, 5e9], ["ttm_net_margin", false, 0]]);
  assert.deepEqual(trailingFigures({}), []);
});

test("company panel shows trailing figures with basis, estimate marks, and withheld dividend reasons", async (t) => {
  const oldWindow = globalThis.window;
  globalThis.window = { location: { href: "http://localhost/", search: "" }, setTimeout, clearTimeout };
  t.after(() => { if (oldWindow === undefined) delete globalThis.window; else globalThis.window = oldWindow; });
  const vite = await createServer({ appType: "custom", server: { middlewareMode: true, hmr: false },
    optimizeDeps: { noDiscovery: true, entries: [] } });
  t.after(() => vite.close());
  const { default: Detail } = await vite.ssrLoadModule("/src/Detail.jsx");
  const html = renderToStaticMarkup(React.createElement(Detail, { row: newListing, onClose() {} }));
  assert.match(html, /TTM revenue<\/span><b[^>]*>\$4\.00B<span class="estimate-mark"/);
  assert.match(html, /TTM free cash flow<\/span><b[^>]*>\$400M<span class="estimate-mark"/);
  assert.match(html, /TTM net margin<\/span><b[^>]*>10\.0%/);
  assert.doesNotMatch(html, /TTM operating margin/, "a null margin is not shown");
  assert.match(html, /class="estimate-basis">estimate: 9 months to 2026-09-30 scaled to 12</);
  assert.match(html, /Revenues · 10-Q 0001234567-26-000009 · 2026-01-01 to 2026-09-30/);
  assert.match(html, /Market cap \/ revenue, estimate: 9 months/);

  const reason = "The reported per-share dividend repeats the quarterly rate; it is not a full-year amount.";
  const dividends = { cik: "1", ticker: "DIV", name: "Dividend payer", currency: "USD",
    annual_ratios: { 2025: { dividends_per_share: 1.2 }, 2024: {} },
    dividend_sources: { per_share_withheld: { 2024: reason } } };
  const divHtml = renderToStaticMarkup(React.createElement(Detail, { row: dividends, onClose() {} }));
  const cell = divHtml.match(new RegExp(`<td[^>]*title="${reason.replace(/[.;]/g, "\$&")}"[^>]*>(.*?)</td>`));
  assert.ok(cell, "the withheld year explains why on hover");
  assert.match(cell[1], /withheld/);
  assert.match(divHtml, /The filing reports no dividends per share for this fiscal year\./, "other missing years keep the old text");
});
