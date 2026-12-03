import assert from "node:assert/strict";
import test from "node:test";
import { createServer } from "vite";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { initialQueryView } from "../src/querySession.js";

test("shared presentation retains stored financial projections and full-cohort server labels", async (t) => {
  const vite = await createServer({ appType: "custom", server: { middlewareMode: true, hmr: false }, optimizeDeps: { noDiscovery: true, entries: [] } });
  t.after(() => vite.close());
  const { default: Table } = await vite.ssrLoadModule("/src/CompanyTable.jsx");
  const { default: Filters } = await vite.ssrLoadModule("/src/DashboardFilters.jsx");
  const { default: Reference } = await vite.ssrLoadModule("/src/MarketReference.jsx");
  const quality = { score: 31.6, roe: null, roic: null, ronta: null, fcfRevenue: null, capexOcf: null,
    debtToEquity: null, fcfRevenueYears: 0, capexOcfYears: 0, inputsPresent: 0, missingInputs: ["ROE"],
    assumptions: [], estimatedInputs: {}, assumedInputs: {}, cashFlowMissing: true };
  const row = { security_id: 123, cik: "0000001800", ticker: "ABT", name: "Stored release fixture", profile: "OPERATING",
    price: null, mcap: 1234567890, pe: 22.7, pe3: 37.4, dividendYield: 2.5, warnings: [], returnQuality: quality };
  const html = renderToStaticMarkup(createElement(Table, { rows: [row], sort: [{ key: "returns", dir: 1 }, { key: "pe", dir: -1 }], onSort() {}, onSelect() {} }));
  assert.ok(html.includes("31.6"));
  assert.ok(html.includes("22.7"));
  assert.ok(html.includes("37.4"));
  assert.ok(html.includes("2.5%"));
  assert.ok(html.includes("$1.23B"));
  assert.ok(html.includes("Missing OCF/FCF"));
  assert.ok(html.includes("sort-priority"));
  assert.ok(!html.includes("star-btn"));
  assert.ok(!html.includes("estimate-mark"));
  const estimated = renderToStaticMarkup(createElement(Table, { rows: [{ ...row, ttm_basis: "estimate: 9 months to 2026-09-30 scaled to 12" }],
    sort: [], onSort() {}, onSelect() {} }));
  assert.match(estimated, /22\.7<span class="estimate-mark" title="P\/E on estimate: 9 months to 2026-09-30 scaled to 12">est\.<\/span>/);
  const privateHtml = renderToStaticMarkup(createElement(Table, { rows: [row], sort: [], onSort() {}, onSelect() {},
    tracked: new Set([row.cik]), portfolioCiks: new Set([row.cik]), onToggleTracked() {} }));
  assert.ok(privateHtml.includes("istracked inportfolio"));
  assert.ok(privateHtml.includes("star-btn on"));
  assert.ok(privateHtml.includes("In portfolio"));
  const options = { sectors: [["Energy", 900]], venues: [], indexes: [] };
  const filters = renderToStaticMarkup(createElement(Filters, { view: initialQueryView(), onChange() {}, facets: options,
    total: 6676, matched: 426, activeFilters: false, onClear() {} }));
  assert.ok(filters.includes("showing 426 of 6,676"));
  assert.doesNotMatch(filters, /criteria|Graham lens|alignment|Applicability|NCAV/i);
  assert.ok(filters.includes("P/E minimum") && filters.includes("Mkt cap maximum"));
  assert.ok(!filters.includes("★ Tracked"));
  const legacyFilters = renderToStaticMarkup(createElement(Filters, { view: { ...initialQueryView(), trackedOnly: true },
    onChange() {}, facets: options, total: 6676, matched: 426, trackedCount: 4, activeFilters: true, onClear() {} }));
  assert.ok(legacyFilters.includes("★ Tracked"));
  assert.ok(legacyFilters.includes("clear all"));
  const reference = renderToStaticMarkup(createElement(Reference, { overview: { members: 500,
    pe: { median: 24.3, count: 426 }, pe3: { median: null, count: 0 } } }));
  assert.ok(reference.includes("500 index members")); assert.ok(reference.includes("24.3×"));
  assert.ok(reference.includes("426 companies")); assert.ok(reference.includes("<strong>—</strong>"));
});
