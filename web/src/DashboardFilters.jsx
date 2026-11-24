import MultiSelect from "./MultiSelect.jsx";
import RangeSlider from "./RangeSlider.jsx";
import { CAP_STOPS, PE_STOPS, fmtCapStop } from "./view.js";

export default function DashboardFilters({ view, onChange, facets, total, matched, trackedCount, activeFilters, onClear }) {
  const { peMin, peMax, capMin, capMax, trackedOnly } = view;
  const sectors_ = new Set(view.sectors), venues = new Set(view.venues), idxSel = new Set(view.indexes);
  const { sectors: sectorCounts, venues: exchanges, indexes: indexCounts } = facets;
  const change = (key, value) => {
    const next = typeof value === "function" ? value(view[key]) : value;
    onChange({ [key]: next instanceof Set ? [...next] : next });
  };
  return (
      <div className="filters graham-controls">
        <MultiSelect label="Sector" options={sectorCounts} selected={sectors_} onChange={(value) => change("sectors", value)} />
        <MultiSelect label="Exchange" options={exchanges} selected={venues} onChange={(value) => change("venues", value)} />
        <MultiSelect label="Index" options={indexCounts} selected={idxSel} onChange={(value) => change("indexes", value)} />
        <RangeSlider label="P/E" stops={PE_STOPS} min={peMin} max={peMax}
                     onMin={(value) => change("peMin", value)} onMax={(value) => change("peMax", value)}
                     format={String} title="Trailing P/E range. Companies with missing or non-positive earnings are excluded when a bound is set." />
        <RangeSlider label="Mkt cap" stops={CAP_STOPS} min={capMin} max={capMax}
                     onMin={(value) => change("capMin", value)} onMax={(value) => change("capMax", value)}
                     format={fmtCapStop} title="Market cap range in billions of US dollars. Non-USD quotes use the row's explicit USD rate; companies without one are excluded when a bound is set." />
        {trackedCount != null && <button className={`chip star ${trackedOnly ? "on" : ""}`}
                onClick={() => change("trackedOnly", (v) => !v)}>
          ★ Tracked <span className="count">{trackedCount}</span>
        </button>}
        {activeFilters && <button className="chip clear" onClick={onClear}>clear all</button>}
        <span className="showing">
          showing {matched.toLocaleString()} of {total.toLocaleString()}
        </span>
        <span className="sort-help">Shift-click headers to add sort</span>
      </div>

  );
}
