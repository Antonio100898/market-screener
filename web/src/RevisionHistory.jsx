import { useEffect, useState } from "react";
import { causeText, changeDelta, readRevisions, valueText } from "./revisionHistory.js";

const SHOWN = 25;

function Entry({ entry }) {
  const [all, setAll] = useState(false);
  const changes = entry.changes ?? [];
  return <li>
    <b>Release {entry.release_id}</b> · published {entry.published_at ?? "date unavailable"} · {causeText(entry)}
    {entry.changed_values != null && <> · {entry.changed_values.toLocaleString()} stored values changed</>}
    {changes.length > 0 && <table className="revision-changes"><thead><tr><th>Figure</th><th>Previous</th><th>New</th><th>Change</th></tr></thead>
      <tbody>{(all ? changes : changes.slice(0, SHOWN)).map((change) => <tr key={change.path}>
        <td><code>{change.path}</code></td><td>{valueText(change.old)}</td><td>{valueText(change.new)}</td>
        <td>{changeDelta(change) ?? change.status.toLowerCase()}</td></tr>)}</tbody></table>}
    {changes.length > SHOWN && <button className="linkish" onClick={() => setAll((value) => !value)}>
      {all ? "Show fewer" : `Show all ${changes.length.toLocaleString()} changes`}</button>}
    {entry.changes_truncated && <p className="criteria-note">More changes exist than this response lists.</p>}
    {entry.sources.length > 0 && <details><summary>{entry.sources.length} cited source revision{entry.sources.length === 1 ? "" : "s"}</summary>
      <ul>{entry.sources.map((source) => <li key={source.source_observation_id}>
        {source.item_kind} {source.source_key}{source.role ? ` (${source.role})` : ""}
        {source.source_url && <> · <a href={source.source_url} target="_blank" rel="noreferrer">source</a></>}
      </li>)}</ul></details>}
  </li>;
}

/** Each published change of this company's stored figures, newest first. */
export default function RevisionHistory({ securityId, release }) {
  const [state, setState] = useState({ phase: "loading" });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setState({ phase: "loading" });
    readRevisions(securityId, controller.signal)
      .then((revisions) => setState({ phase: "ready", revisions }))
      .catch((error) => { if (!controller.signal.aborted) setState({ phase: "error", error: error.message }); });
    return () => controller.abort();
  }, [securityId, release, attempt]);
  return <section className="criteria-section revision-history" aria-label="Published revisions">
    <h3>Published revisions</h3>
    <p className="criteria-note">Changes to this company's stored filing figures between published releases.
      Prices are not stored, so price moves are not listed. Earlier history before this database is not available.</p>
    {state.phase === "loading" && <p role="status">Loading revisions…</p>}
    {state.phase === "error" && <p role="alert">{state.error} <button className="linkish" onClick={() => setAttempt((n) => n + 1)}>Retry</button></p>}
    {state.phase === "ready" && (state.revisions.length
      ? <ol className="revision-list">{state.revisions.map((entry) => entry.kind === "exit"
        ? <li key={`exit:${entry.release_id}`}><b>Release {entry.release_id}</b> · published {entry.published_at ?? "date unavailable"}
          {" · "}Left this release: {entry.reason ?? "reason not recorded"}</li>
        : <Entry key={entry.release_id} entry={entry} />)}</ol>
      : <p>No published release contains this company yet.</p>)}
  </section>;
}
