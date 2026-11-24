import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

test("common book evidence uses backend values and names its reported components on hover", async (t) => {
  const oldWindow = globalThis.window;
  globalThis.window = { location: { href: "http://localhost/", search: "" }, setTimeout, clearTimeout };
  t.after(() => { if (oldWindow === undefined) delete globalThis.window; else globalThis.window = oldWindow; });
  const vite = await createServer({ appType: "custom", server: { middlewareMode: true, hmr: false },
    optimizeDeps: { noDiscovery: true, entries: [] } });
  t.after(() => vite.close());
  const { default: Detail } = await vite.ssrLoadModule("/src/Detail.jsx");
  const source = { form: "JP-AR", accn: "S100Z2YO", document: "S100Z2YO", end: "2026-06-30", unit: "JPY",
    tag: "jppfs_cor:ShareholdersEquity + jppfs_cor:ValuationAndTranslationAdjustments",
    components: [
      { form: "JP-AR", accn: "S100Z2YO", document: "S100Z2YO", end: "2026-06-30", tag: "jppfs_cor:ShareholdersEquity" },
      { form: "JP-AR", accn: "S100Z2YO", document: "S100Z2YO", end: "2026-06-30", tag: "jppfs_cor:ValuationAndTranslationAdjustments" },
    ] };
  const row = { cik: "E03475", ticker: "3028.T", name: "Alpen", reporting_currency: "JPY",
    equity_evidence: { current: { value: 126359000000, source }, parent: { value: 126359000000, source },
      annual: {}, unavailable: null },
    publication_inputs: { capture_mode: "regression_import", limitations: [
      "Uses saved filing data.", "Newer filings have not been fully checked.",
    ] } };
  const markup = renderToStaticMarkup(React.createElement(Detail, { row, onClose() {} }));
  assert.match(markup, /Common equity \(derived\)/);
  assert.match(markup, /Parent equity \(derived\)/);
  assert.match(markup, /Common equity \(derived\)<\/span><b[^>]*>¥126\.36B<\/b>/);
  assert.match(markup, /other comprehensive income/);
  assert.match(markup, /ordinary shareholders/);
  assert.match(markup, /2026-06-30/);
  assert.match(markup, /jppfs_cor:ShareholdersEquity/);
  assert.match(markup, /jppfs_cor:ValuationAndTranslationAdjustments/);
  assert.match(markup, /S100Z2YO/);
  assert.match(markup, /Saved-data preview/);
  assert.match(markup, /Newer filings have not been fully checked\./);
  const withheld = { ...row, equity_evidence: { current: null, parent: { value: 126359000000, source },
    annual: {}, unavailable: "The issued class table does not establish the common-shareholder basis." } };
  const missing = renderToStaticMarkup(React.createElement(Detail, { row: withheld, onClose() {} }));
  assert.match(missing, /Common equity is unavailable\./);
  assert.match(missing, /The issued class table does not establish/);
  assert.match(missing, /Parent equity is shown separately/);
  assert.match(missing, /Common equity \(derived\)<\/span><b[^>]*>—<\/b>/);
  assert.doesNotMatch(missing, /belongs to ordinary shareholders/);
});

test("the company detail panel keeps figures and explains them on hover", async (t) => {
  const previousWindow = globalThis.window;
  const previousLocalStorage = globalThis.localStorage;
  globalThis.window = {
    location: { href: "http://localhost/", search: "" },
    setTimeout,
    clearTimeout,
  };
  globalThis.localStorage = {
    getItem() { return null; },
    setItem() {},
  };
  t.after(() => {
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
    if (previousLocalStorage === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = previousLocalStorage;
  });

  const vite = await createServer({
    appType: "custom",
    server: { middlewareMode: true },
  });
  t.after(() => vite.close());

  const { default: Detail } = await vite.ssrLoadModule("/src/Detail.jsx");
  const row = {
    ticker: "TEST",
    name: "Detail render fixture",
    cik: "1",
    price: 10,
    shares: 100,
    bvps: 8,
    tbvps: 7,
    ncavps: 6,
    asset_quality: { common_equity: 800, net_cash: 200 },
    profitability: { on_book: 12, on_equity: 11 },
    operating_returns: { normalized_tax_rate: 20, nopat: 75, nopat_roic: 15 },
    pe: 12.5,
    ptbv: 1.43,
    annual_ratios: { 2025: {} },
    assumption_mode: { status: "APPLIED", applied: [] },
    latest_quarterly_filing: {
      form: "10-Q", filed: "2026-08-01", period: "2026-06-30",
      document: "test-10q.htm",
      url: "https://www.sec.gov/Archives/edgar/data/1/000000000126000003/0000000001-26-000003-index.htm",
    },
    owner_earnings: {
      fiscal_year: 2025,
      annual_per_share: {
        2025: { reported_earnings_assumption_per_share: 3 },
      },
    },
  };

  const markup = renderToStaticMarkup(
    React.createElement(Detail, { row, tracked: true, onClose() {} }),
  );

  assert.match(markup, /class="detail clean-detail"/);
  assert.match(markup, />Ratios</);
  assert.match(markup, />TEST</);
  assert.match(markup, />Latest quarterly filing</);
  assert.match(markup, /10-Q/);
  assert.match(markup, /Read the SEC filing/);
  for (const removed of [/Filing-silence assumptions/, />Use strict filing values</,
    /Enterprising criteria/, /Defensive criteria/, /Business-model routing/, /Data provenance/,
    />NCAV \/ share</, />Fixed-charge coverage</, /criterion 7/, /What the multiples do not say/])
    assert.doesNotMatch(markup, removed);
  assert.match(markup, /title="Price \/ book value per share"><b>P\/B<\/b>/);
  // P/E and P/TBV are the export-settled plain fields, shown as they are stored
  assert.match(markup, /<b>P\/E<\/b><\/td><td class="num current"[^>]*>12\.5×</);
  assert.match(markup, /<b>P\/TBV<\/b><\/td><td class="num current"[^>]*>1\.43×</);
  assert.match(markup, /title="Current assets − current liabilities"><span>Working capital<\/span>/);
  assert.doesNotMatch(markup, /Return on net tangible assets/);
  assert.doesNotMatch(markup, />Asset protection</);
  assert.doesNotMatch(markup, />P\/NCAV</);
  assert.doesNotMatch(markup, />Return on book value</);
  assert.doesNotMatch(markup, /<b>NOPAT<\/b>/);
  assert.doesNotMatch(markup, />Normalized tax rate</);
  assert.doesNotMatch(markup, />Worst YoY decline</);
  assert.doesNotMatch(markup, />Maximum peak-to-trough decline</);
  assert.doesNotMatch(markup, />Variability</);
  assert.doesNotMatch(markup, /average → FY2025/);
});

test("foreign canonical rows render their reporting currency and workbook source", async (t) => {
  const previousWindow = globalThis.window;
  globalThis.window = { location: { href: "http://localhost/", search: "" } };
  t.after(() => {
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
  });
  const vite = await createServer({ appType: "custom", server: { middlewareMode: true } });
  t.after(() => vite.close());
  const { default: Detail } = await vite.ssrLoadModule("/src/Detail.jsx");
  const row = {
    ticker: "ADS.DE", name: "adidas AG", cik: "IFRS-ADIDAS-AG", currency: "EUR",
    pe: null, ptbv: null,
    total_assets: 20_262_000_000, current_assets: 11_977_000_000, shares: 178_550_000,
    current_liabilities: 9_094_000_000, long_term_debt: 1_996_000_000,
    annual_eps: { 2023: -0.42, 2024: 4.21, 2025: 7.51 },
    owner_earnings: {
      fiscal_year: 2025,
      annual_per_share: {
        2025: {
          reported_earnings_assumption: 1_000_000_000,
          cash_flow_bridge: {
            operating_cash_flow: 11_470_000_000,
            free_cash_flow: 9_000_000_000,
            share_repurchases: [1_250_000_000, "ifrs-full:PaymentsToAcquireOrRedeemEntitysShares",
              "IFRS-AR", "adidas-ar25-deadbeef", "2025-12-31", "EUR"],
          },
        },
      },
    },
    sources: { total_assets: {
      tag: "adidas-workbook:Total assets", form: "IFRS-AR",
      accn: "adidas-ar25-deadbeef", end: "2025-12-31",
      document: "cons-financial-statements-adidas-ar25.xlsx",
    } },
  };
  const markup = renderToStaticMarkup(React.createElement(Detail, { row, onClose() {} }));
  assert.match(markup, /€2\.88B/);
  assert.match(markup, /€11\.47B/);
  assert.match(markup, /Share repurchases \(buybacks\)/);
  assert.match(markup, /−€1\.25B/);
  assert.doesNotMatch(markup, /not deducted when calculating FCF/);
  assert.match(markup, /€7\.51/);
  assert.match(markup, />Calculate IV</);
  assert.match(markup, /Open IV with FY2025 FCF and current shares/);
  assert.match(markup, /ifrs-full:PaymentsToAcquireOrRedeemEntitysShares · IFRS-AR · 2025-12-31/);
  assert.doesNotMatch(markup, /sec\.gov\/Archives\/edgar\/data\/NaN/);
});

test("Japanese filing evidence links to the official EDINET document", async (t) => {
  const previousWindow = globalThis.window;
  globalThis.window = { location: { href: "http://localhost/", search: "" } };
  t.after(() => {
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
  });
  const vite = await createServer({ appType: "custom", server: { middlewareMode: true } });
  t.after(() => vite.close());
  const { default: Detail } = await vite.ssrLoadModule("/src/Detail.jsx");
  const row = {
    ticker: "6752.T", name: "Panasonic Holdings Corporation", cik: "E01772",
    currency: "JPY", data_source: "edinet_xbrl",
    pe: null, ptbv: null,
    management_holdings: {
      source: "EDINET", total_shares: 1000, unknown_holdings: 0,
      people: [{ name: "KUSUMI YUKI", title: "President", shares: 1000, indirect_shares: 0,
        form: "JP-AR", filed: "2026-06-20", accn: "S100YETA" }],
    },
  };
  const markup = renderToStaticMarkup(React.createElement(Detail, { row, onClose() {} }));
  assert.match(markup, /disclosure2dl\.edinet-fsa\.go\.jp\/searchdocument\/pdf\/S100YETA\.pdf/);
  assert.doesNotMatch(markup, /sec\.gov\/Archives\/edgar\/data\/NaN/);
});

test("cash bridge titles come from the positional source of each point", async (t) => {
  const previousWindow = globalThis.window;
  globalThis.window = { location: { href: "http://localhost/", search: "" } };
  t.after(() => {
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
  });
  const vite = await createServer({ appType: "custom", server: { middlewareMode: true } });
  t.after(() => vite.close());
  const { default: Detail } = await vite.ssrLoadModule("/src/Detail.jsx");
  const context = {
    start: "2025-07-01", filed: "2026-09-24", canonical_tag: "PaymentsToAcquirePropertyPlantAndEquipment",
    concept: "PaymentsToAcquirePropertyPlantAndEquipment (cash outflow magnitude; source signed negative)",
  };
  const row = {
    ticker: "1381.T", name: "Cash bridge source fixture", cik: "E00009", currency: "JPY",
    owner_earnings: {
      fiscal_year: 2026,
      annual_per_share: {
        2026: {
          reported_earnings_assumption: 2925000000,
          cash_flow_bridge: {
            total_capital_expenditure: [1521000000, "jppfs_cor:PurchaseOfPropertyPlantAndEquipmentInvCF",
              "JP-AR", "S100Z3O7", "2026-06-30", "JPY", "S100Z3O7", context],
            operating_cash_flow: [4885000000, "legacy-five-tag", "JP-AR", "legacy-five-accession", "2026-06-30"],
            depreciation_and_amortisation: [1815000000, "legacy-seven-tag", "JP-AR",
              "legacy-seven-accession", "2026-06-30", "JPY", "legacy-seven-document"],
          },
        },
      },
    },
  };
  const markup = renderToStaticMarkup(React.createElement(Detail, { row, onClose() {} }));
  assert.match(markup, /title="jppfs_cor:PurchaseOfPropertyPlantAndEquipmentInvCF · JP-AR · 2026-06-30"/);
  assert.match(markup, /title="legacy-five-tag · JP-AR · 2026-06-30"/);
  assert.match(markup, /title="legacy-seven-tag · JP-AR · 2026-06-30"/);
  assert.match(markup, /−¥1\.52B/);
  assert.match(markup, /¥4\.88B/);
});

test("the ratios history displays lease-neutral RONTA and explains it on hover", async (t) => {
  const previousWindow = globalThis.window;
  globalThis.window = { location: { href: "http://localhost/", search: "" } };
  t.after(() => {
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
  });
  const vite = await createServer({ appType: "custom", server: { middlewareMode: true } });
  t.after(() => vite.close());
  const { default: Detail } = await vite.ssrLoadModule("/src/Detail.jsx");
  const row = {
    ticker: "ACN", name: "Accenture plc", cik: "0001467373",
    pe: null, ptbv: null,
    annual_ratios: {
      2025: { ronta: 86.94, lease_neutral_ronta: 125.20 },
    },
    operating_returns: { ronta: 86.94, lease_neutral_ronta: 125.20 },
  };
  const markup = renderToStaticMarkup(React.createElement(Detail, { row, onClose() {} }));
  assert.match(markup, />Lease-neutral RONTA</);
  assert.match(markup, /125\.2%/);
  assert.match(markup, /title="RONTA with operating-lease right-of-use assets removed from the asset base"/);
});

test("the ratios panel labels conservative lower bounds separately from exact returns", async (t) => {
  const previousWindow = globalThis.window;
  globalThis.window = { location: { href: "http://localhost/", search: "" } };
  t.after(() => {
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
  });
  const vite = await createServer({ appType: "custom", server: { middlewareMode: true } });
  t.after(() => vite.close());
  const { default: Detail } = await vite.ssrLoadModule("/src/Detail.jsx");
  const row = {
    ticker: "LOW", name: "Lower bound fixture", cik: "0000000001",
    pe: null, ptbv: null,
    annual_ratios: { 2025: {} },
    operating_returns: { nopat: 75, nopat_roic: null, ronta: null },
    operating_returns_estimate: {
      status: "CONSERVATIVE_LOWER_BOUND",
      nopat_roic: 20,
      ronta: 30,
      operating_return_assumptions: ["intangibles", "noncurrent_investments"],
      note: "Discovery-only lower bound.",
    },
  };

  const markup = renderToStaticMarkup(React.createElement(Detail, { row, onClose() {} }));
  assert.match(markup, /≥ 20\.0%/);
  assert.match(markup, /≥ 30\.0%/);
  assert.match(markup, /title="Discovery-only lower bound\."/);
});

async function renderDetail(t, row, props = {}) {
  const previousWindow = globalThis.window;
  globalThis.window = { location: { href: "http://localhost/", search: "" }, setTimeout, clearTimeout };
  t.after(() => {
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
  });
  const vite = await createServer({ appType: "custom", server: { middlewareMode: true } });
  t.after(() => vite.close());
  const { default: Detail } = await vite.ssrLoadModule("/src/Detail.jsx");
  return renderToStaticMarkup(React.createElement(Detail, { row, onClose() {}, ...props }));
}

test("missing figures stay missing in the assumption view, never $0 or 0.0%", async (t) => {
  const markup = await renderDetail(t, {
    ticker: "MISS", name: "Missing", cik: "1", pe: null, ptbv: null,
    annual_ratios: { 2025: {} }, assumption_mode: { status: "APPLIED", applied: [] },
  });
  const current = (label) => markup.match(new RegExp(`<b>${label}</b></td><td class="num current"[^>]*>([^<]*)<`))?.[1];
  assert.equal(current("Revenue"), "—");
  assert.equal(current("Equity awards"), "—");
  assert.equal(current("Gross margin"), "—");
});

test("a reporting currency without a symbol shows its ISO code, not a dollar sign", async (t) => {
  const markup = await renderDetail(t, {
    ticker: "GDS", name: "Foreign", cik: "1", pe: null, ptbv: null, price: 13.47, shares: 100,
    currency: "CNY", reporting_currency: "CNY", quote_currency: "USD",
    price_reporting_currency: 89.76, ttm_eps: 4.4, current_assets: 1e9, current_liabilities: 5e8,
  });
  assert.match(markup, /CNY 4\.40/, "TTM EPS is in the reporting currency");
  assert.match(markup, /\$13\.47/, "the USD quote keeps its dollar sign");
  assert.match(markup, /CNY 500M/, "working capital is in the reporting currency");
});

test("the latest quarterly filing is 'loading' until the company data answers", async (t) => {
  const base = { ticker: "Q", name: "Quarterly", cik: "1", pe: null, ptbv: null };
  const loading = await renderDetail(t, base, { tracked: true });
  assert.match(loading, /Loading the latest filing/);
  assert.doesNotMatch(loading, /No recent quarterly/);
  const none = await renderDetail(t, { ...base, latest_quarterly_filing: null }, { tracked: true });
  assert.match(none, /No recent quarterly or interim filing was found/);
});

test("the EPS curve breaks at a missing fiscal year instead of bridging it", async (t) => {
  const markup = await renderDetail(t, {
    ticker: "GAP", name: "Gap", cik: "1", pe: null, ptbv: null,
    annual_eps: { 2018: 1, 2019: 2, 2020: -3, 2022: 2.5, 2023: 3 },
  });
  const curve = markup.slice(markup.indexOf("eps-curve-svg"));
  assert.equal((curve.match(/<polyline /g) ?? []).length, 2, "one line per run of consecutive years");
});

test("only figures resting on an assumed zero carry the '*' mark", async (t) => {
  const star = '<span class="assumed-zero" title="Assumed 0, not reported">*</span>';
  const row = {
    ticker: "ZERO", name: "Assumed", cik: "1", pe: null, ptbv: null,
    price: 10, shares: 100, current_assets: 50, current_liabilities: 20,
    long_term_debt: 25, short_term_debt: 0, debt: 25, lease_adjusted_debt: 30,
    debt_to_equity: 0.5, operating_lease_liability: 5,
    annual_ratios: { 2025: { revenue: 0 }, 2024: { revenue: 10 } },
    assumed_zero: { fields: ["short_term_debt"], ratios: { 2025: ["revenue"] } },
  };
  const markup = await renderDetail(t, row);
  const revenue = markup.slice(markup.indexOf("<b>Revenue</b>"));
  const revenueRow = revenue.slice(0, revenue.indexOf("</tr>"));

  // the silent short-term bucket and every figure built on debt
  assert.ok(markup.includes(`<span>Short-term debt</span><b class="">$0${star}</b>`));
  assert.ok(markup.includes(`<span>Lease-adjusted debt</span><b class="">$30${star}</b>`));
  assert.ok(markup.includes(`<span>Total capitalisation</span><b class="">$1.0K${star}</b>`));
  assert.match(markup, /<b>Debt \/ equity<\/b><\/td><td class="num current"[^>]*>0\.5×<span class="assumed-zero"/);
  // a filed figure never carries the mark, even beside an assumed one
  assert.ok(markup.includes('<span>Long-term debt</span><b class="">$25</b>'));
  assert.ok(markup.includes('<span>Operating-lease liabilities</span><b class="">$5</b>'));
  // the zero-filled history year is marked, the reported one is not
  assert.ok(revenueRow.includes(`$0${star}</td>`));
  assert.ok(revenueRow.includes(">$10</td>"));

  const strict = await renderDetail(t, { ...row, assumed_zero: undefined });
  assert.ok(!strict.includes("assumed-zero"));
});

test("dividends show as reported per fiscal year beside the other yearly figures", async (t) => {
  const previousWindow = globalThis.window;
  globalThis.window = { location: { href: "http://localhost/", search: "" } };
  t.after(() => {
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
  });
  const vite = await createServer({ appType: "custom", server: { middlewareMode: true } });
  t.after(() => vite.close());
  const { default: Detail } = await vite.ssrLoadModule("/src/Detail.jsx");
  const row = {
    ticker: "DIV", name: "Dividend fixture", cik: "2", price: 40, shares: 100,
    annual_ratios: { 2024: { dividends_per_share: 1.8 }, 2025: { dividends_per_share: 2 } },
    annual_dividends_per_share: { 2024: 1.8, 2025: 2 },
    annual_dividends_paid: { 2025: 200_000_000 },
    dividend_yield_year: 2025,
    owner_earnings: {
      fiscal_year: 2025,
      annual_per_share: { 2025: { reported_earnings_assumption: 1_000_000_000,
        cash_flow_bridge: { free_cash_flow: 900_000_000 } } },
    },
  };
  const markup = renderToStaticMarkup(React.createElement(Detail, { row, onClose() {} }));
  assert.match(markup,
    /title="Dividends per share paid in the fiscal year, as reported"><b>Dividends \/ share<\/b><\/td><td class="num current"[^>]*>\$2\.00</);
  assert.match(markup, />\$1\.80</);
  assert.match(markup, /− Dividends paid/);
  assert.match(markup, /−\$200(\.0)?M/);
});
