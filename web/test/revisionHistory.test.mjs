import assert from "node:assert/strict";
import test from "node:test";
import { causeText, changeDelta, readRevisions, valueText } from "../src/revisionHistory.js";
import { strictViewNotice } from "../src/assumedZero.js";
import { lastRefresh, refreshNotice } from "../src/querySession.js";
import { ttmEstimate } from "../src/screen.js";

test("revisions list newest first and reject a response for another company", async () => {
  const body = { security_id: 4, revisions: [
    { release_id: 1, cause_type: "INITIAL_RELEASE", engine_revision: 80, sources: [] },
    { release_id: 3, cause_type: "NOT_RECORDED", engine_revision: 81, previous_engine_revision: 80, sources: [],
      changed_values: 1, changes: [{ path: "net_income", old: 100, new: 90, status: "CHANGED" }] },
  ] };
  let path;
  const revisions = await readRevisions(4, undefined, async (next) => { path = next; return body; });
  assert.equal(path, "companies/4/revisions");
  assert.deepEqual(revisions.map((entry) => entry.release_id), [3, 1]);
  const withExit = await readRevisions(4, undefined, async () => ({ ...body,
    exits: [{ release_id: 2, published_at: "2026-11-25T00:00:00Z", reason: "not in SEC's current ticker list" }] }));
  assert.deepEqual(withExit.map((entry) => [entry.release_id, entry.kind]), [[3, "revision"], [2, "exit"], [1, "revision"]]);
  await assert.rejects(readRevisions(4, undefined, async () => ({ ...body, exits: [{ reason: "x" }] })), /unsupported/);
  await assert.rejects(readRevisions(5, undefined, async () => body), /unsupported/);
  await assert.rejects(readRevisions(4, undefined, async () => ({ security_id: 4, revisions: [{ release_id: 2 }] })), /unsupported/);
});

test("a change shows previous, new and difference; absent is never zero", () => {
  assert.equal(changeDelta({ old: 100, new: 90 }), "-10");
  assert.equal(changeDelta({ old: 90, new: 95 }), "+5");
  assert.equal(changeDelta({ old: null, new: 95 }), null);
  assert.equal(valueText(null), "absent");
  assert.equal(valueText(0), "0");
  assert.equal(valueText(100000000), "100,000,000");
});

test("an engine change is labelled ours, not a company correction; unknown reasons say so", () => {
  assert.equal(causeText({ cause_type: "calculation_change", engine_revision: 199, previous_engine_revision: 198 }),
    "Calculation change (our change, not a company correction) · engine 198 → 199");
  assert.equal(causeText({ cause_type: "extraction_fix", engine_revision: 199, previous_engine_revision: 199 }),
    "Extraction fix (our change, not a company correction)");
  assert.equal(causeText({ cause_type: "company_correction", engine_revision: 199 }), "Company correction");
  assert.equal(causeText({ cause_type: "NOT_RECORDED", engine_revision: 1 }), "Reason not recorded");
  assert.equal(causeText({ cause_type: "NEW_KIND", engine_revision: 1 }), "new kind");
});

test("the strict view is announced when the release has no assumed view or it failed to load", () => {
  const note = "No validated assumed view exists for this release; strict filing values are shown.";
  assert.equal(strictViewNotice({ assumption_mode: { status: "UNAVAILABLE", note } }, "loaded"), `Strict view: ${note}`);
  assert.match(strictViewNotice(null, "failed"), /could not be loaded/);
  assert.equal(strictViewNotice({ assumption_mode: { status: "APPLIED" } }, "loaded"), null);
  assert.equal(strictViewNotice(null, "loading"), null);
});

test("only a scaled year-to-date basis is an estimate (P-21)", () => {
  assert.equal(ttmEstimate({ ttm_basis: "estimate: 9 months to 2026-09-30 scaled to 12" }), "estimate: 9 months to 2026-09-30 scaled to 12");
  assert.equal(ttmEstimate({ ttm_basis: "latest 12 months" }), null);
  assert.equal(ttmEstimate({}), null);
});

test("a blocked or failed daily refresh is announced with step, time and reason; warnings always show", () => {
  const failed = lastRefresh({ status: "blocked", failed_step: "gate", reason: "3 unexplained changes",
    started_at: "2026-12-02T03:00:00Z", finished_at: "2026-12-02T03:40:00Z", warnings: ["Japanese filings were not refreshed."] });
  assert.deepEqual(refreshNotice(failed), {
    failure: "Daily data refresh blocked at the gate step (2026-12-02T03:40:00Z): 3 unexplained changes. The current release stays live.",
    warnings: ["Japanese filings were not refreshed."] });
  assert.match(refreshNotice(lastRefresh({ status: "failed", failed_step: null, reason: null, started_at: "t0" })).failure,
    /^Daily data refresh failed \(t0\): no reason given\./);
  assert.deepEqual(refreshNotice(lastRefresh({ status: "published", warnings: ["w"] })), { failure: null, warnings: ["w"] });
  assert.deepEqual(refreshNotice(lastRefresh(null)), { failure: null, warnings: [] });
  assert.equal(lastRefresh({ status: 3 }), null, "an unreadable record never blocks the published data");
});
