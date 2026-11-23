// A two-handle slider over fixed stops. A handle at either end means "no bound"
// (null), so the full track keeps every company, including those without a value.
export default function RangeSlider({ label, stops, min, max, onMin, onMax, format, title }) {
  const last = stops.length - 1;
  const indexOf = (value, fallback) => {
    if (value == null) return fallback;
    let best = 0;
    stops.forEach((stop, i) => { if (Math.abs(stop - value) < Math.abs(stops[best] - value)) best = i; });
    return best;
  };
  const low = indexOf(min, 0);
  const high = indexOf(max, last);
  const setLow = (i) => onMin(Math.min(i, high) === 0 ? null : stops[Math.min(i, high)]);
  const setHigh = (i) => onMax(Math.max(i, low) === last ? null : stops[Math.max(i, low)]);
  const text = low === 0 && high === last ? "Any"
    : `${low === 0 ? format(stops[0]) : format(stops[low])} – ${high === last ? `${format(stops[last])}+` : format(stops[high])}`;
  // Both inputs span the whole track and the later one sits on top. When the
  // handles meet, the top one must be the one that can still move: the minimum in
  // the right half (it can only go left), the maximum in the left half.
  const minOnTop = low >= last / 2;
  return (
    <span className={`range ${low > 0 || high < last ? "on" : ""}`} title={title}>
      <span className="range-label">{label}</span>
      <span className="range-value">{text}</span>
      <span className="range-track">
        <span className="range-fill" style={{ left: `${(low / last) * 100}%`, right: `${100 - (high / last) * 100}%` }} />
        <input type="range" min={0} max={last} step={1} value={low} aria-label={`${label} minimum`}
               style={{ zIndex: minOnTop ? 2 : 1 }}
               onChange={(e) => setLow(Number(e.target.value))} />
        <input type="range" min={0} max={last} step={1} value={high} aria-label={`${label} maximum`}
               style={{ zIndex: minOnTop ? 1 : 2 }}
               onChange={(e) => setHigh(Number(e.target.value))} />
      </span>
    </span>
  );
}
