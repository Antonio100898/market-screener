import { QueryError, readQueryApi } from "./querySession.js";

// Published changes of one company's stored figures (P-09): which value changed in
// which release, the previous and new value, and the sources that release cited.

const record = (value) => value != null && typeof value === "object" && !Array.isArray(value);
const fail = () => { throw new QueryError("The revision service returned an unsupported response."); };

export async function readRevisions(securityId, signal, read = readQueryApi) {
  const body = await read(`companies/${securityId}/revisions`, signal);
  if (body.security_id !== securityId || !Array.isArray(body.revisions)) fail();
  for (const entry of body.revisions) {
    if (!record(entry) || !Number.isSafeInteger(entry.release_id) || typeof entry.cause_type !== "string"
      || !Array.isArray(entry.sources) || (entry.changes != null && !Array.isArray(entry.changes))) fail();
    for (const change of entry.changes ?? [])
      if (!record(change) || typeof change.path !== "string" || typeof change.status !== "string") fail();
  }
  const exits = body.exits ?? [];
  if (!Array.isArray(exits) || exits.some((exit) => !record(exit) || !Number.isSafeInteger(exit.release_id))) fail();
  // one timeline, newest release first; an exit is a release the company left
  return [...body.revisions.map((entry) => ({ ...entry, kind: "revision" })),
    ...exits.map((exit) => ({ ...exit, kind: "exit" }))].sort((a, b) => b.release_id - a.release_id);
}

/** A stored value as text. A value absent from one release is "absent", never zero. */
export function valueText(value) {
  if (value == null) return "absent";
  if (typeof value === "number") return value.toLocaleString("en-US", { maximumFractionDigits: 6 });
  if (typeof value === "string") return value;
  const text = JSON.stringify(value);
  return text.length > 120 ? `${text.slice(0, 117)}…` : text;
}

/** New minus previous, only when both are plain numbers. */
export function changeDelta({ old, new: next }) {
  if (typeof old !== "number" || typeof next !== "number") return null;
  const delta = next - old;
  return `${delta > 0 ? "+" : ""}${delta.toLocaleString("en-US", { maximumFractionDigits: 6 })}`;
}

const CAUSES = {
  INITIAL_RELEASE: "First publication in this database",
  NOT_RECORDED: "Reason not recorded",
  company_correction: "Company correction",
  source_change: "Source document changed",
  extraction_fix: "Extraction fix (our change, not a company correction)",
  calculation_change: "Calculation change (our change, not a company correction)",
};

/** Why the release changed this company. A calculation-engine change is our change, never a company restatement. */
export function causeText(entry) {
  const cause = CAUSES[entry.cause_type] ?? entry.cause_type.toLowerCase().replaceAll("_", " ");
  const engine = entry.previous_engine_revision != null && entry.previous_engine_revision !== entry.engine_revision
    ? ` · engine ${entry.previous_engine_revision} → ${entry.engine_revision}` : "";
  return `${cause}${engine}`;
}
