// SQL semantics oracle: execute the existing App callbacks and imported helpers.
// No financial derivation or source verification is established by this check.
import fs from "node:fs";
import crypto from "node:crypto";
import { indexValuation, pe3, returnQualityPercentiles, tablePe, toUsd, valuationPrice } from "../../web/src/screen.js";
import { epsEvidence } from "../../web/src/earningsEvidence.js";
import { compareRows } from "../../web/src/sort.js";
import { inRange } from "../../web/src/view.js";
import { payloadWarnings } from "../../web/src/warnings.js";

const [baselinePath, casesPath, appPath] = process.argv.slice(2);
const source = fs.readFileSync(appPath, "utf8");
function between(start, end) {
  if (source.split(start).length !== 2) throw new Error(`App callback marker changed: ${start}`);
  const tail = source.split(start)[1];
  if (!tail.includes(end)) throw new Error(`App callback end changed: ${end}`);
  return tail.split(end)[0];
}
const matcher = new Function(`const STOPWORDS =${between("const STOPWORDS =", "// These columns sort best-first")}; return matcher;`)();
const sortValue = new Function("tablePe", `function sortValue(r, key) {${between("function sortValue(r, key) {", "function Th(")}; return sortValue;`)(tablePe);
const dividendYield = new Function(`const dividendYield =${between("const dividendYield =", "\n")}; return dividendYield;`)();
const enrich = new Function("data", "returnQualityPercentiles", "valuationPrice", "toUsd", "epsEvidence", "pe3", "dividendYield", "payloadWarnings",
  between("  const rows = useMemo(() => {", "  }, [data]);"));
const data = JSON.parse(fs.readFileSync(baselinePath, "utf8"));
const rows = enrich(data, returnQualityPercentiles, valuationPrice, toUsd, epsEvidence, pe3, dividendYield, payloadWarnings);
const viewSource = between("  const view = useMemo(() => {", "  }, [rows, q,");
// The query state uses the API's names; market-cap bounds are billions of USD.
const view = new Function("rows", "state", "matcher", "inRange", "tablePe", "compareRows", "sortValue", `
  const {q="",pe_min:peMin=null,pe_max:peMax=null,cap_min:capMin=null,cap_max:capMax=null} = state;
  const sectors_=new Set(state.sectors??[]), venues=new Set(state.venues??[]), idxSel=new Set(state.indexes??[]);
  const sort=(state.sorts??[["ticker",1]]).map(([key,dir])=>({key,dir}));
  ${viewSource}`);
const facets = {};
for (const [key, callback] of [["sectors", "sectorCounts"], ["venues", "exchanges"], ["indexes", "indexCounts"]]) {
  const body = between(`  const ${callback} = useMemo(() => {`, "  }, [rows]);");
  facets[key] = new Function("rows", "INDEX_RANK", body)(rows, {DJIA:0,"S&P 500":1,"Nasdaq 100":2,"Nasdaq Comp":3});
}
const cases = JSON.parse(fs.readFileSync(casesPath, "utf8"));
const results = cases.map(({name, query}) => {
  const selected = view([...rows], query, matcher, inRange, tablePe, compareRows, sortValue);
  const match = matcher(query.q ?? "");
  return {name, tickers: selected.map((r) => r.ticker), counts: {matched: selected.length},
    matches_anywhere: match ? match(rows).length : 0};
});
process.stdout.write(JSON.stringify({rows:rows.length,engine:data.engine_version,
  app_sha256:crypto.createHash("sha256").update(source).digest("hex"),locale:Intl.DateTimeFormat().resolvedOptions().locale,
  facets,overview:indexValuation(rows,"S&P 500"),cases:results}));
