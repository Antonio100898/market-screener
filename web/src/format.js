// Formatting shared by the table and the detail panel.

/** A distance below a high, signed — except at the high itself, where "−0%" is silly. */
export function below(pct) {
  if (pct == null) return "—";
  const n = Math.round(pct);
  return n === 0 ? "0%" : `−${n}%`;
}

const SYMBOLS = { USD: "$", EUR: "€", GBP: "£", JPY: "¥" };

/** Prefix for an amount: the four familiar symbols, otherwise the ISO code, so a
 * CNY or CAD figure is never shown with a dollar sign. Missing means USD. */
export function currencySymbol(currency) {
  const code = currency ?? "USD";
  return SYMBOLS[code] ?? `${code} `;
}
