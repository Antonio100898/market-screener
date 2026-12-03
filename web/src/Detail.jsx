import { useEffect, useRef, useState } from "react";
import { fetchJson } from "./api.js";
import { currencySymbol } from "./format.js";
import { awardOverhang, totalCapitalisation, workingCapitalToDebt } from "./capital.js";
import { currentRatio as currentRatioOf, pe3, priceToBook as priceToBookOf, priceToSales,
  isEstimateBasis, reportedRate, trailingFigures, valuationPrice, valuationFx } from "./screen.js";
import { profileMeta } from "./profile.js";
import FigureHistory from "./FigureHistory.jsx";
import RevisionHistory from "./RevisionHistory.jsx";
import PriorAccountingHistory from "./PriorAccountingHistory.jsx";
import EpsCurve from "./EpsCurve.jsx";
import { ownerEarningsTrend, ownerMetricTrend } from "./ownerEarnings.js";
import { payloadWarnings } from "./warnings.js";
import { quoteStatus, quoteTitle } from "./quote.js";
import { companyIntrinsicValuePrefill, openIntrinsicValueCalculator } from "./intrinsicValue.js";
import { ASSUMED_ZERO_TITLE, assumedInYear, assumedNow, strictViewNotice } from "./assumedZero.js";
import { filingUrl as edgarUrl } from "./sourceLink.js";

/** A compact investment snapshot: current market and financial facts, the ratio
 * history and the cash bridge. Explanations sit in hover text, not on the page. */
export default function Detail({ row: baseRow, onClose, tracked = false, onToggleTracked, onRecordTrade,
                                 loadAssumedRow, historyContext }) {
  const [assumedRow, setAssumedRow] = useState(null);
  const [companyRequest, setCompanyRequest] = useState("loading");
  const shownCompany = useRef(null);

  useEffect(() => {
    const esc = (event) => event.key === "Escape" && !event.defaultPrevented && onClose();
    window.addEventListener("keydown", esc);
    return () => window.removeEventListener("keydown", esc);
  }, [onClose]);

  // The company page always shows the flagged zero-assumption view; strict
  // filing values remain the fallback when that view cannot be loaded.
  useEffect(() => {
    let cancelled = false;
    const controller = new AbortController();
    // a minute's new prices reload the same company quietly; another company starts over
    const company = `${baseRow.cik}:${baseRow.ticker}`;
    if (shownCompany.current !== company) {
      shownCompany.current = company;
      setAssumedRow(null);
      setCompanyRequest("loading");
    }
    const pending = loadAssumedRow ? loadAssumedRow(baseRow, controller.signal) : fetchJson(
      `/company/${encodeURIComponent(baseRow.ticker)}/dashboard?assume_absent_zero=true`,
      { timeoutMs: 30_000 },
    );
    pending.then((next) => {
      if (!cancelled) { setAssumedRow(next); setCompanyRequest("loaded"); }
    }).catch(() => {
      if (!cancelled) setCompanyRequest("failed");
    });
    return () => { cancelled = true; controller.abort(); };
  }, [baseRow.cik, baseRow.ticker, loadAssumedRow]);

  const row = assumedRow ?? baseRow;
  const currency = row.reporting_currency ?? row.currency ?? "USD";
  const quoteCurrency = row.quote_currency ?? row.currency ?? "USD";
  const financialPrice = valuationPrice(row);
  const currencyBridge = valuationFx(row);

  const profile = profileMeta(row);
  const ca = row.current_assets;
  const cl = row.current_liabilities;
  const ltd = row.long_term_debt;
  const workingCapital = ca != null && cl != null ? ca - cl : null;
  const currentRatio = currentRatioOf(row);
  const marketCap = row.price != null && row.shares != null ? row.price * row.shares : null;
  const priceToBook = priceToBookOf(row);
  const pe3Value = pe3(row);
  const prof = row.profitability ?? {};
  const capitalisation = totalCapitalisation(row);
  const awards = awardOverhang(row);
  const wcToDebt = workingCapitalToDebt(row);
  const intrinsicPrefill = companyIntrinsicValuePrefill(row);
  const fxNote = currencyBridge
    ? `1 ${currencyBridge.base} = ${number(currencyBridge.rate)} ${currencyBridge.counter} as of ${String(currencyBridge.asof).slice(0, 10)}${currencyBridge.source ? ` (${currencyBridge.source})` : ""}`
    : undefined;

  return (
    <>
      <div className="scrim" onClick={onClose} />
      <aside className="detail clean-detail">
        <button className="close-btn" onClick={onClose} aria-label="Close company details">×</button>
        <header className="detail-head">
          <div>
            <h2>{row.ticker}</h2>
            <p className="sub">{row.name}</p>
          </div>
          <div className="detail-head-actions">
            <button type="button" className="intrinsic-detail-button"
                    disabled={!intrinsicPrefill.ready}
                    onClick={() => openIntrinsicValueCalculator(intrinsicPrefill)}
                    title={intrinsicPrefill.ready
                      ? `Open IV with FY${intrinsicPrefill.fiscalYear} FCF and current shares`
                      : intrinsicPrefill.currentIncome == null
                        ? "No annual free cash flow is available in the displayed cash bridge"
                        : "Current shares outstanding are unavailable"}>
              Calculate IV
            </button>
            {onRecordTrade && (
              <button className="trade-button" onClick={() => onRecordTrade(row)}>Record trade</button>
            )}
            {onToggleTracked && (
              <button className={`track-btn ${tracked ? "on" : ""}`} onClick={onToggleTracked}
                      aria-pressed={tracked}
                      title={tracked ? "Remove from tracked" : "Track this company"}>
                {tracked ? "★ Tracked" : "☆ Track"}
              </button>
            )}
            <span className={`profile-pill ${String(row.graham_profile ?? "REVIEW").toLowerCase()}`}>{profile.short}</span>
          </div>
        </header>

        <DataWarnings row={row} />
        <AssumptionNotice assumedRow={assumedRow} request={companyRequest} />
        {tracked && <LatestQuarterlyFiling filing={row.latest_quarterly_filing} request={companyRequest} />}
        <section className="snapshot-section" aria-label="Market and financial snapshot">
          <h3>Market &amp; financial snapshot</h3>
          <div className="snapshot-grid">
            <Metric label="Price" sub={quoteStatus(row)} value={moneyPrice(row.price, quoteCurrency)}
                    title={quoteTitle(row)} />
            <Metric label="TTM EPS" sub={row.ttm_basis ?? "trailing twelve months"}
                    value={moneyPrice(row.ttm_eps, currency)} estimate={isEstimateBasis(row.ttm_basis)} />
            {trailingFigures(row).map((figure) => <Metric key={figure.key} label={figure.label} sub={figure.basis ?? undefined}
                    title={sourceTitle(figure.source)} estimate={figure.estimate}
                    value={figure.kind === "rate" ? rateOrDash(figure.value) : money(figure.value, currency)} />)}
            <Metric label="52-week high" sub="weekly close" value={moneyPrice(row.price_stats?.high_52w, quoteCurrency)} />
            <Metric label="Current vs 3Y avg" sub={row.price_stats?.average_3y == null ? undefined : `3Y avg ${moneyPrice(row.price_stats.average_3y, quoteCurrency)}`} value={signedPercent(row.price_stats?.pct_vs_3y_average)} />
            <Metric label="Market cap" value={money(marketCap, quoteCurrency)} />
            {quoteCurrency !== currency && <Metric label="Price on statement basis"
                    sub={`${quoteCurrency} price converted to ${currency}${fxNote ? `: ${fxNote}` : ""}`}
                    value={moneyPrice(financialPrice, currency)} />}
            <Metric label="Working capital" sub="Current assets − current liabilities"
                    value={money(workingCapital, currency)} />
            {row.equity_evidence && <>
              <Metric label="Common equity (derived)" sub={row.equity_evidence.current?.source?.end}
                      title={equityTitle(row.equity_evidence, "current")}
                      value={money(row.equity_evidence.current?.value, currency)} />
              <Metric label="Parent equity (derived)" sub={row.equity_evidence.parent?.source?.end}
                      title={equityTitle(row.equity_evidence, "parent")}
                      value={money(row.equity_evidence.parent?.value, currency)} />
            </>}
            <Metric label="Total capitalisation" sub="Market value of the shares + debt"
                    value={money(capitalisation, currency)}
                    assumed={assumedNow(row, "total_capitalisation")} />
            <Metric label="Equity awards" sub={`${row.awards_basis ?? "Options and restricted stock"} / shares outstanding`}
                    value={rateOrDash(awards)} />
            <Metric label="Long-term debt" value={money(ltd, currency)}
                    assumed={assumedNow(row, "long_term_debt")} />
            <Metric label="Short-term debt" sub="Debt due within a year" value={money(row.short_term_debt, currency)}
                    assumed={assumedNow(row, "short_term_debt")} />
            <Metric label="Operating-lease liabilities" sub="Current + noncurrent operating-lease liabilities"
                    value={money(row.operating_lease_liability, currency)} />
            <Metric label="Lease-adjusted debt" sub="Reported debt + operating-lease liabilities"
                    value={money(row.lease_adjusted_debt, currency)}
                    assumed={assumedNow(row, "lease_adjusted_debt")} />
          </div>
        </section>

        <Ratios row={row} currentRatio={currentRatio} priceToBook={priceToBook}
                pe3Value={pe3Value} prof={prof} wcToDebt={wcToDebt} awards={awards} />

        <EpsCurve annualEps={row.annual_eps} ttmEps={row.ttm_eps} currency={currency} latestFy={row.latest_fy} />

        <OwnerEarnings oe={row.owner_earnings}
                       annualEps={row.annual_eps}
                       annualWeightedShares={row.annual_weighted_shares}
                       annualDividendsPaid={row.annual_dividends_paid}
                       currency={currency} />
        <ManagementHoldings cik={row.cik} holdings={row.management_holdings} />
        <PriorAccountingHistory history={row.prior_accounting_history}
                                formatMoney={money} formatEps={moneyPrice}
                                renderSource={(source) => <SourceCell cik={row.cik} source={source} />} />
        {historyContext && <RevisionHistory securityId={historyContext.security_id} release={historyContext.release_id} />}
        {historyContext && <FigureHistory key={`${historyContext?.security_id}:${historyContext?.release_id}:${assumedRow?.assumption_mode?.status ?? "STRICT"}`} context={historyContext} servedView={assumedRow == null || assumedRow.assumption_mode?.status === "UNAVAILABLE" ? "STRICT" : assumedRow.assumption_mode?.status === "APPLIED" ? "ASSUMED" : "UNKNOWN"} />}
      </aside>
    </>
  );
}

function AssumptionNotice({ assumedRow, request }) {
  const text = strictViewNotice(assumedRow, request);
  return text && <p className="msg assumption-notice" role="status">{text}</p>;
}

function DataWarnings({ row }) {
  const warnings = payloadWarnings({ ...row, price_history_warning: null });
  if (!warnings.length) return null;
  return (
    <section className="data-warnings" aria-label="Data freshness warnings">
      {warnings.map((warning) => {
        const filingUrl = warning.accession && edgarUrl(row.cik, warning.accession);
        return (
          <p key={`${warning.kind}-${warning.accession ?? "history"}`}>
            <b>{warning.kind}</b>
            <span>{warning.text}</span>
            {filingUrl && (
              <a href={filingUrl} target="_blank" rel="noreferrer">
                Open filing{warning.filed ? ` filed ${warning.filed}` : ""}
              </a>
            )}
          </p>
        );
      })}
    </section>
  );
}

/** `filing` is undefined until the company request answers (the shared dashboard
 * does not carry it) and null only when the SEC index was checked and had none. */
function LatestQuarterlyFiling({ filing, request = "loaded" }) {
  return (
    <section className="criteria-section latest-filing-section" aria-label="Latest quarterly filing">
      <div className="criteria-title">
        <div>
          <h3>Latest quarterly filing</h3>
          <p>The newest interim report currently listed by the SEC. Read the company’s official update.</p>
        </div>
      </div>
      {filing ? (
        <div className="latest-filing-card">
          <div>
            <b>{filing.form}</b>
            <span> filed {filing.filed}</span>
            {filing.period && <small>Reporting period ended {filing.period}</small>}
          </div>
          {filing.url && (
            <a href={filing.url} target="_blank" rel="noreferrer">
              Read the SEC filing{filing.document ? ` (${filing.document})` : ""}
            </a>
          )}
        </div>
      ) : filing === null ? (
        <p className="criteria-note">No recent quarterly or interim filing was found in the SEC submissions index.</p>
      ) : request === "loading" ? (
        <p className="criteria-note">Loading the latest filing from the SEC submissions index…</p>
      ) : (
        <p className="criteria-note">Latest quarterly filing unavailable: the company data could not be loaded.</p>
      )}
    </section>
  );
}

/** Every ratio the panel shows, at today's price and at each of the last ten
 * fiscal year ends. Chapter 13 compares companies by laying the same handful of
 * ratios side by side, and a single current column says how a business looks today
 * while saying nothing about how it got there. Each past column is struck on its own
 * year: that year's report, and the price as it stood then, over trailing earnings
 * computed from what had been filed by then — no column mixes eras. */
function Ratios({ row, currentRatio, priceToBook, pe3Value, prof, wcToDebt, awards }) {
  const currency = row.currency ?? "USD";
  const history = row.annual_ratios ?? {};
  const ownerReturns = row.operating_returns ?? {};
  const estimateReturns = row.operating_returns_estimate?.status === "CONSERVATIVE_LOWER_BOUND"
    ? row.operating_returns_estimate : {};
  const estimateFor = (key) => ownerReturns[key] == null
    && Number.isFinite(estimateReturns[key]) ? estimateReturns[key] : null;
  const returnCaveats = ownerReturns.operating_return_caveats ?? [];
  const nopatMissing = returnCaveats.find((text) => /NOPAT.*withheld|NOPAT and .*withheld/i.test(text))
    ?? "NOPAT needs same-period operating income and at least one aligned filing-reported effective tax rate from the fiscal year or its prior two years.";
  const capitalInputMissing = returnCaveats.find((text) =>
    /non-interest-bearing current liabilities and invested capital|cash-excluded invested capital|beginning-and-ending cash-excluded capital/i.test(text));
  const roicMissing = ownerReturns.nopat == null ? nopatMissing
    : capitalInputMissing
      ?? "NOPAT ROIC needs exact beginning and ending cash-excluded invested capital.";
  const cashReturnMissing = ownerReturns.nopat == null ? nopatMissing
    : returnCaveats.find((text) => /non-interest-bearing current liabilities and invested capital/i.test(text))
      ?? "This return needs exact beginning and ending capital including cash.";
  const rontaMissing = ownerReturns.nopat == null ? nopatMissing
    : returnCaveats.find((text) => /RONTA/i.test(text)) ?? capitalInputMissing
      ?? "RONTA needs exact beginning and ending net tangible operating assets.";
  const leaseNeutralRontaMissing = ownerReturns.nopat == null ? nopatMissing
    : returnCaveats.find((text) => /lease-neutral RONTA.*withheld/i.test(text))
      ?? "Lease-neutral RONTA needs exact beginning and ending ROU assets and current lease liabilities after lease recognition.";
  // Ten consecutive fiscal-year slots, newest first. Young or sparse filers keep
  // visible gaps instead of silently reaching farther back or shrinking the table.
  const observedYears = Object.keys(history).map(Number).filter(Number.isFinite);
  const fallbackYear = row.balance_sheet_date
    ? Number(row.balance_sheet_date.slice(0, 4)) : null;
  const latestYear = observedYears.length ? Math.max(...observedYears) : fallbackYear;
  const years = latestYear == null
    ? [] : Array.from({ length: 10 }, (_, index) => latestYear - index);
  const hasLeaseNeutral = ownerReturns.lease_neutral_ronta != null
    || estimateFor("lease_neutral_ronta") != null
    || ownerReturns.lease_neutral_ronta_undefined
    || years.some((year) => history[year]?.lease_neutral_ronta != null
      || history[year]?.lease_neutral_ronta_undefined);
  const nopat = "NOPAT = operating income × (1 − tax rate); the tax rate is the median reported effective rate of the last 3 years";
  const lines = [
    { label: "P/E", sub: `Price / ${row.ttm_basis ?? "trailing 12-month"} diluted EPS`, now: row.pe, key: "pe", fmt: multiple,
      estimate: row.pe != null && isEstimateBasis(row.ttm_basis) },
    { label: "P/E 3-year", sub: "Price / average diluted EPS of the last 3 fiscal years", now: pe3Value, key: "pe3", fmt: multiple },
    { label: "P/B", sub: "Price / book value per share", now: priceToBook, key: "pb", fmt: multiple },
    { label: "P/TBV", sub: "Price / tangible book value per share (book value − goodwill − intangibles)", now: row.ptbv, key: "ptbv", fmt: multiple },
    { label: "P/S", sub: row.ttm_revenue != null && (row.ttm_revenue_basis ?? row.ttm_basis)
        ? `Market cap / revenue, ${row.ttm_revenue_basis ?? row.ttm_basis}`
        : "Market cap / trailing 12-month revenue, or the latest fiscal year's when no trailing figure (yearly: price / revenue per share)", now: priceToSales(row), key: "ps", fmt: multiple,
      estimate: row.ttm_revenue != null && isEstimateBasis(row.ttm_revenue_basis ?? row.ttm_basis) },
    { label: "Current ratio", sub: "Current assets / current liabilities", now: currentRatio, key: "current_ratio", fmt: multiple },
    { label: "Debt / equity", sub: "Interest-bearing debt (short + long term) / common equity",
      now: row.debt_to_equity, key: "debt_to_equity", fmt: multiple },
    { label: "Working capital / debt", sub: "(Current assets − current liabilities) / interest-bearing debt", now: wcToDebt,
      key: "working_capital_to_debt",
      fmt: (v) => (typeof v === "string" ? v : multiple(v)) },
    { label: "Dividends / share", sub: "Dividends per share paid in the fiscal year, as reported",
      now: row.dividend_yield_year == null ? null
        : (row.annual_dividends_per_share?.[row.dividend_yield_year]
          ?? row.annual_dividends_per_share?.[String(row.dividend_yield_year)] ?? null),
      key: "dividends_per_share", fmt: (value) => moneyPrice(value, currency),
      missing: "The filing reports no dividends per share for this fiscal year.",
      withheld: row.dividend_sources?.per_share_withheld ?? {} },
    { label: "Equity awards", sub: `${row.awards_basis ?? "Options and restricted stock"} / shares outstanding`,
      now: awards, key: "award_pct", fmt: rateOrDash },
    { label: "Revenue", sub: "Fiscal-year revenue as reported", now: prof.revenue,
      key: "revenue", fmt: (value) => money(value, currency) },
    { label: "Gross margin", sub: "Gross profit / revenue", now: prof.gross,
      key: "gross_margin", fmt: rateOrDash,
      missing: "No same-period, filing-reported gross profit and revenue pair is available." },
    { label: "Net margin", sub: "Net income / revenue", now: prof.net, key: "net_margin", fmt: rateOrDash },
    { label: "Operating margin", sub: "Operating income / revenue", now: prof.operating,
      key: "operating_margin", fmt: reportedRate,
      missing: "No same-period, filing-reported operating income and revenue pair is available." },
    { label: "Return on equity (ROE)", sub: "Net income / average common equity (start and end of year)", now: prof.on_equity,
      key: "return_on_equity", fmt: rateOrDash },
    { label: "NOPAT ROIC",
      sub: `NOPAT / average invested capital excluding cash. ${nopat}`,
      now: ownerReturns.nopat_roic, key: "nopat_roic", fmt: rateOrDash, missing: roicMissing,
      estimated: estimateFor("nopat_roic"),
      undefined: ownerReturns.nopat_roic_undefined,
      operatingReturn: true },
    { label: "NOPAT return including cash", sub: `NOPAT / average invested capital including cash. ${nopat}`,
      now: ownerReturns.nopat_return_including_cash, key: "nopat_return_including_cash", fmt: rateOrDash,
      missing: cashReturnMissing, undefined: ownerReturns.nopat_return_including_cash_undefined,
      operatingReturn: true },
    { label: "RONTA", sub: `NOPAT / average net tangible operating assets (operating assets − goodwill − intangibles − non-interest-bearing liabilities). ${nopat}`,
      now: ownerReturns.ronta, key: "ronta", fmt: rateOrDash, missing: rontaMissing,
      estimated: estimateFor("ronta"),
      undefined: ownerReturns.ronta_undefined,
      operatingReturn: true },
    ...(hasLeaseNeutral ? [{
      label: "Lease-neutral RONTA",
      sub: "RONTA with operating-lease right-of-use assets removed from the asset base",
      now: ownerReturns.lease_neutral_ronta, key: "lease_neutral_ronta", fmt: rateOrDash,
      estimated: estimateFor("lease_neutral_ronta"),
      missing: leaseNeutralRontaMissing,
      undefined: ownerReturns.lease_neutral_ronta_undefined,
      operatingReturn: true,
    }] : []),
  ];
  if (!years.length && lines.every((line) => line.now == null)) return null;
  return (
    <section className="annual-history ratios-section">
      <div className="criteria-title">
        <div>
          <h3>Ratios</h3>
        </div>
      </div>
      <div className="annual-history-scroll">
        <table className="annual-history-table ratios">
          <thead>
            <tr>
              <th>Ratio</th>
              <th className="num current">Current</th>
              {years.map((y) => (
                <th key={y} className="num" title={history[y]?.end ? `fiscal year ended ${history[y].end}` : undefined}>
                  FY{y}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {lines.map((line) => (
              <tr key={line.label + (line.sub ?? "")}>
                <td title={line.sub}><b>{line.label}</b></td>
                <td className="num current"
                    title={line.undefined
                      ?? (line.estimated != null
                        ? [...(estimateReturns.operating_return_caveats ?? []), estimateReturns.note]
                          .filter(Boolean).join(" ")
                        : line.now == null ? line.missing : undefined)}>
                  {line.undefined
                    ? "N/M"
                    : line.estimated != null
                      ? <><span className="estimated-return">≥ {line.fmt(line.estimated)}</span>
                        {assumedNow(row, line.key, { estimated: true }) && <AssumedZero />}</>
                      : <>{line.fmt(line.now)}
                        {line.now != null && assumedNow(row, line.key) && <AssumedZero />}
                        {line.estimate && <EstimateMark basis={line.sub} />}</>}
                </td>
                {years.map((y) => (
                  <td key={y} className="num"
                    title={line.key && history[y]?.[`${line.key}_undefined`]
                      ? history[y][`${line.key}_undefined`]
                      : line.key && history[y]?.[line.key] == null
                        ? line.withheld?.[String(y)] ?? (line.operatingReturn
                          ? (history[y]?.operating_return_caveats?.join(" ") ?? line.missing)
                          : line.missing)
                        : undefined}>
                    {line.key
                      ? (history[y]?.[`${line.key}_undefined`] ? "N/M"
                        : history[y]?.[line.key] == null && line.withheld?.[String(y)] ? <span className="dim">withheld</span>
                        : <>{line.fmt(history[y]?.[line.key])}
                        {history[y]?.[line.key] != null && assumedInYear(row, y, line.key)
                          && <AssumedZero />}</>)
                      : <span className="dim">{"—"}</span>}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

/** A labelled figure; its explanation shows on hover only. */
function Metric({ label, sub, value, emphasis = false, title, assumed = false, estimate = false }) {
  const hover = [sub, title].filter(Boolean).join(" · ") || undefined;
  return <div className="metric" title={hover}><span>{label}</span>
    <b className={emphasis ? "ok" : ""}>{value}{assumed && value !== "—" && <AssumedZero />}
      {estimate && value !== "—" && <EstimateMark basis={sub} />}</b>
    {estimate && sub && <small className="estimate-basis">{sub}</small>}</div>;
}

/** A new listing's figure scaled from year-to-date reports, not a reported full year (P-21). */
function EstimateMark({ basis }) {
  return <span className="estimate-mark" title={basis ? `Estimate: ${basis.replace(/^estimate:\s*/, "")}` : "Estimate"}>est.</span>;
}

/** The mark beside a figure that rests on a zero the filing never reported. */
function AssumedZero() {
  return <span className="assumed-zero" title={ASSUMED_ZERO_TITLE}>*</span>;
}

/** Owner-earnings summary and the yearly cash bridge from net income to free cash flow. */
function OwnerEarnings({ oe, annualEps, annualWeightedShares, annualDividendsPaid, currency = "USD" }) {
  if (!oe) return null;
  const rate = (value) => (value == null ? "—" : `${number(value)}%`);
  const trend = ownerEarningsTrend(oe);
  const fcfTrend = ownerMetricTrend(
    oe,
    "free_cash_flow_per_share",
    "free_cash_flow",
  );
  const latest = trend?.rows.find((row) => row.fiscalYear === oe.fiscal_year);
  const years = trend?.rows ?? [];
  const bridgePoint = (cell, key) => {
    const point = cell?.cash_flow_bridge?.[key];
    if (Array.isArray(point)) {
      const [value, tag, form, accn, end, unit, document] = point;
      return { value, source: { tag, form, accn, end, unit, document } };
    }
    if (typeof point === "number") return { value: point, source: null };
    return point ?? null; // engine <=117 object compatibility
  };
  const hasBridgePoint = (key) => years.some(({ cell }) => bridgePoint(cell, key)?.value != null);
  const bridgeRows = [
    {
      key: "eps",
      label: "Diluted EPS",
      value: (_, fiscalYear) => annualEps?.[fiscalYear] ?? annualEps?.[String(fiscalYear)],
      format: (value) => moneyPrice(value, currency),
    },
    {
      key: "shares",
      label: "Diluted weighted shares",
      value: (cell, fiscalYear) => (
        annualWeightedShares?.[fiscalYear]
        ?? annualWeightedShares?.[String(fiscalYear)]
        ?? cell?.diluted_shares
      ),
      format: shareCount,
    },
    {
      key: "net_income",
      label: "Net income available to common",
    },
    {
      key: "depreciation_and_amortisation",
      label: "+ Depreciation & amortisation",
    },
    {
      key: "stock_compensation",
      label: "+ Stock compensation",
    },
    {
      key: "other_operating_cash_flow_adjustments",
      label: "+/− Other OCF adjustments",
    },
    {
      key: "working_capital_cash_effect",
      label: "+/− Working-capital cash effect",
    },
    {
      key: "operating_cash_flow",
      label: "= Operating cash flow",
    },
    {
      key: "total_capital_expenditure",
      label: "− Total CapEx",
      transform: (value) => -Math.abs(value),
    },
    ...(hasBridgePoint("maintenance_capital_expenditure") ? [{
      key: "maintenance_capital_expenditure",
      label: "  Maintenance CapEx",
      transform: (value) => -Math.abs(value),
    }] : []),
    ...(hasBridgePoint("growth_capital_expenditure") ? [{
      key: "growth_capital_expenditure",
      label: "  Growth CapEx",
      transform: (value) => -Math.abs(value),
    }] : []),
    {
      key: "free_cash_flow",
      label: "= Free cash flow",
    },
    ...(hasBridgePoint("share_repurchases") ? [{
      key: "share_repurchases",
      label: "− Share repurchases (buybacks)",
      transform: (value) => -Math.abs(value),
    }] : []),
    ...(Object.keys(annualDividendsPaid ?? {}).length ? [{
      key: "dividends_paid",
      label: "− Dividends paid",
      value: (_, fiscalYear) => annualDividendsPaid?.[fiscalYear] ?? annualDividendsPaid?.[String(fiscalYear)],
      transform: (value) => -Math.abs(value),
    }] : []),
  ];
  return (
    <section className="criteria-section">
      <div className="criteria-title">
        <div><h3>Owner earnings &amp; cash-generation evidence</h3></div>
      </div>
      {trend && (
        <div className="snapshot-grid owner-earnings-summary">
          <Metric label={`FY${oe.fiscal_year} reported earnings / share`}
                  value={moneyPrice(latest?.perShare, currency)} />
          <Metric label="Earnings/share 10-slot CAGR"
                  value={rate(trend.cagr)} />
          <Metric label="Earnings/share 5-slot CAGR"
                  value={rate(trend.cagr5)} />
          <Metric label="Earnings/share 3-slot CAGR" value={rate(trend.cagr3)} />
          <Metric label="FCF/share 10-slot CAGR"
                  value={rate(fcfTrend.cagr)} />
          <Metric label="FCF/share 5-slot CAGR"
                  value={rate(fcfTrend.cagr5)} />
          <Metric label="Total earnings CAGR" value={rate(trend.totalCagr)} />
          <Metric label="Diluted-share CAGR" value={rate(trend.shareCountCagr)} />
          <Metric label="10-year median / share" value={moneyPrice(trend.median10, currency)} />
          <Metric label="Latest vs 10-year median" value={signedPercent(trend.latestVsMedian10)} />
          <Metric label="History" value={`${trend.yearsPresent}/${trend.yearsExpected} years · ${trend.yearsProfitable} positive`} />
        </div>
      )}
      {!!years.length && <div className="annual-history-scroll owner-earnings-history">
        <table className="annual-history-table owner-cash-bridge">
          <thead><tr><th>Measurement</th>{years.map(({ fiscalYear }) => (
            <th key={fiscalYear} className="num">FY{fiscalYear}</th>
          ))}</tr></thead>
          <tbody>{bridgeRows.map((row) => (
            <tr key={row.key}>
              <td><b>{row.label}</b></td>
              {years.map(({ fiscalYear, cell }) => {
                const point = bridgePoint(cell, row.key);
                const rawValue = row.value ? row.value(cell, fiscalYear) : point?.value;
                const value = rawValue == null ? null : (row.transform?.(rawValue) ?? rawValue);
                return <td key={fiscalYear} className={`num ${value < 0 ? "negative" : ""}`}
                  title={point?.source
                    ? `${point.source.tag} · ${point.source.form} · ${point.source.end ?? "—"}` : undefined}>
                  <b>{row.format ? row.format(value) : money(value, currency)}</b>
                </td>;
              })}
            </tr>
          ))}</tbody>
        </table>
      </div>}
    </section>
  );
}

/** Who in management holds the shares today, each figure dated by its filing (P-18). */
function ManagementHoldings({ cik, holdings }) {
  if (!holdings) return (
    <section className="criteria-section management-holdings">
      <div className="criteria-title"><div><h3>Management holdings</h3><p>Unknown</p></div></div>
    </section>
  );
  const total = holdings.total_shares;
  const rows = (people) => people.map((p, i) => {
    const url = edgarUrl(cik, p.accn);
    const filing = `${p.form ?? "Filing"} · ${p.filed ?? "—"}`;
    return (
      <tr key={i}>
        <td><b>{p.name}</b><small>{p.title ?? "—"}</small></td>
        <td className="num">{p.shares == null ? "unknown" : number(p.shares)}
          {p.indirect_shares > 0 && <small>{number(p.indirect_shares)} indirect</small>}</td>
        <td>{url ? <a href={url} target="_blank" rel="noreferrer">{filing}</a> : filing}
          <small className="accn">{p.accn ?? "no holding reported"}</small></td>
      </tr>
    );
  });
  return (
    <section className="criteria-section management-holdings">
      <div className="criteria-title"><div><h3>Management holdings</h3>
        <p>Total: {total == null ? "unknown" : `${holdings.unknown_holdings ? "at least " : ""}${number(total)} shares`}
          {holdings.percent_of_outstanding != null && ` (${number(holdings.percent_of_outstanding)}% of shares outstanding)`}
          {holdings.unknown_holdings > 0 && `; ${holdings.unknown_holdings} holding(s) unknown`}</p></div></div>
      <table className="criteria-clean">
        <thead><tr><th>Person</th><th>Shares</th><th>Filing</th></tr></thead>
        <tbody>{rows(holdings.people)}</tbody>
      </table>
      {holdings.possibly_former?.length > 0 && <>
        <p className="criteria-note">Possibly former</p>
        <table className="criteria-clean"><tbody>{rows(holdings.possibly_former)}</tbody></table>
      </>}
    </section>
  );
}

/** A filing reference: form and date, linked to the filing when the source names one. */
function SourceCell({ cik, source }) {
  const url = edgarUrl(cik, source.accn);
  const label = `${source.form} · ${source.end ?? "—"}`;
  return (
    <>
      {url ? <a href={url} target="_blank" rel="noreferrer" title={`Open filing ${source.accn}`}>{label}</a>
           : label}
      <small className="accn">{source.document ?? source.accn}</small>
    </>
  );
}

/** Hover text naming the filing facts a figure comes from. */
function sourceTitle(source) {
  if (!source) return undefined;
  return (source.components?.length ? source.components : [source])
    .map((part) => `${part.tag ?? part.concept ?? "source"} · ${part.form ?? ""} ${part.accn ?? ""} · ${part.start ? `${part.start} to ` : ""}${part.end ?? "—"}`)
    .join(" · ");
}

/** Hover text for a derived equity figure: its basis and every reported line it adds up. */
function equityTitle(evidence, key) {
  const source = evidence[key]?.source;
  const basis = evidence.current?.value != null
    ? "Parent equity includes other comprehensive income and belongs to ordinary shareholders."
    : key === "current"
      ? `Common equity is unavailable. ${evidence.unavailable ?? "The retained filing does not establish the common-shareholder basis."} Parent equity is shown separately when available.`
      : null;
  const lines = source ? (source.components?.length ? source.components : [source])
    .map((part) => `${part.tag} · ${part.form} ${part.accn ?? ""} · ${part.end ?? "—"}`) : [];
  return [basis, ...lines].filter(Boolean).join(" · ");
}

function number(value) {
  return value == null ? "—" : Number(value).toLocaleString(undefined, { maximumFractionDigits: 2 });
}
function multiple(value) { return value == null ? "—" : `${number(value)}×`; }
function signedPercent(value) { return value == null ? "—" : `${value >= 0 ? "+" : ""}${number(value)}%`; }
function money(value, currency = "USD") {
  if (value == null) return "—";
  // the minus sign belongs in front of the amount, not between the currency and
  // the digits: Walmart's working capital rendered as "$-26.2B"
  const sign = value < 0 ? "−" : "";
  const symbol = currencySymbol(currency);
  const absolute = Math.abs(value);
  for (const [divisor, suffix] of [[1e12, "T"], [1e9, "B"], [1e6, "M"], [1e3, "K"]])
    if (absolute >= divisor) {
      const scaled = absolute / divisor;
      const precision = suffix === "B" ? 2 : (scaled < 10 ? 1 : 0);
      return `${sign}${symbol}${scaled.toFixed(precision)}${suffix}`;
    }
  return `${sign}${symbol}${number(absolute)}`;
}
function rateOrDash(value) {
  return value == null ? "—" : `${Number(value).toFixed(1)}%`;
}
function moneyPrice(value, currency = "USD") {
  if (value == null) return "—";
  const sign = value < 0 ? "−" : "";
  const symbol = currencySymbol(currency);
  const absolute = Math.abs(value);
  if (absolute < 1) return `${sign}${symbol}${absolute.toFixed(3)}`;
  return `${sign}${symbol}${absolute.toFixed(2)}`;
}
function shareCount(value) {
  if (!(value > 0)) return "—";
  for (const [divisor, suffix] of [[1e9, "B"], [1e6, "M"], [1e3, "K"]])
    if (value >= divisor) {
      const scaled = value / divisor;
      return `${suffix === "B" ? scaled.toFixed(2) : number(scaled)}${suffix}`;
    }
  return number(value);
}
