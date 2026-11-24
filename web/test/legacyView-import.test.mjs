import assert from "node:assert/strict";
import test from "node:test";
import { readSavedBrowserView } from "../src/view.js";
import { initialQueryView } from "../src/querySession.js";
import { createWorkspaceSession, WorkspaceError } from "../src/workspaceSession.js";
import { configuration, revision, deferred } from "./workspaceFixtures.mjs";

const storage = (raw) => ({ getItem(key) { assert.equal(key, "screener-view"); return raw; } });
function setup(raw, requestOverride) {
  const calls = [], views = [], columns = []; let reads = 0, current = revision(), key = 0;
  const request = async (path, options = {}) => {
    calls.push({ path, ...options });
    if (requestOverride) return requestOverride(path, options);
    if (options.method === "PUT") { const body = JSON.parse(options.body); current = revision(body.expected_revision + 1, body.configuration); }
    return structuredClone(current);
  };
  const session = createWorkspaceSession(() => {}, { request, newKey: () => `same-key-${++key}`,
    readBrowserView: () => { reads++; return readSavedBrowserView(storage(raw)); },
    onApply: (view) => views.push(view), onColumns: (value) => columns.push(value) });
  return { session, calls, views, columns, reads: () => reads };
}

test("saved Research view translates into the shared view; retired sort keys become market cap", () => {
  assert.deepEqual(readSavedBrowserView(storage("{}")), { view: { ...initialQueryView(), sort: [{ key: "mcap", dir: 1 }] }, excludedScroll: false });
  assert.deepEqual(readSavedBrowserView(storage('{"sort":{"key":"grade","dir":-1}}')).view.sort, [{ key: "mcap", dir: 1 }]);
  assert.deepEqual(readSavedBrowserView(storage('{"sort":[{"key":"ptbv","dir":-1},{"key":"ticker","dir":-1},{"key":"price","dir":1}]}')).view.sort,
    [{ key: "mcap", dir: 1 }, { key: "ticker", dir: -1 }, { key: "price", dir: 1 }]);
});

test("explicit import retains every translatable view field and columns, excludes scroll, never writes source or server", async () => {
  const raw = JSON.stringify({ q: "unseen company", sectors: ["Unseen sector"], venues: ["Unseen venue"], indexes: ["Unseen index"],
    peMin: null, peMax: 22.5, capMin: 2, capMax: null, sort: [{ key: "price", dir: -1 }, { key: "ticker", dir: 1 }], scroll: 700 });
  const env = setup(raw); await env.session.open();
  assert.equal(env.reads(), 0);
  const before = env.session.getState();
  assert.equal(env.session.importBrowserView(before.contextGeneration), true);
  const after = env.session.getState();
  assert.deepEqual(after.draft.view, { ...initialQueryView(), q: "unseen company", sectors: ["Unseen sector"], venues: ["Unseen venue"],
    indexes: ["Unseen index"], peMin: null, peMax: 22.5, capMin: 2, capMax: null, sort: [{ key: "price", dir: -1 }, { key: "ticker", dir: 1 }] });
  assert.deepEqual(after.draft.columns, before.draft.columns);
  assert.deepEqual(after.saved, before.saved); assert.equal(after.dirty, true); assert.match(after.browserImport.message, /Scroll position stays/);
  assert.equal(env.calls.length, 1); assert.equal(env.columns.length, 1); assert.equal(raw, JSON.stringify(JSON.parse(raw)));
  assert.equal(await env.session.save(), true);
  const mutation = env.calls.find((call) => call.method === "PUT"), body = JSON.parse(mutation.body);
  assert.equal(body.expected_revision, before.saved.edit_revision); assert.equal(body.request_key, "same-key-1");
  assert.deepEqual(body.configuration, after.draft); assert.equal(env.session.getState().saved.edit_revision, 2);
});

const rejected = [
  ["missing", null], ["corrupt", "{"], ["null record", "null"], ["array record", "[]"],
  ["oversized", " ".repeat(65537)], ["unknown", '{"token":"private"}'], ["calculator", '{"currentIncome":"9"}'],
  ["retired filter", '{"minMet":6}'], ["nonfinite", '{"capMin":1e400}'], ["wrong type", '{"sectors":"one"}'],
  ["negative", '{"peMax":-1}'], ["invalid sort key", '{"sort":{"key":"unknown","dir":1}}'],
  ["invalid sort direction", '{"sort":{"key":"ticker","dir":0}}'], ["empty sort", '{"sort":[]}'],
  ["invalid excluded scroll", '{"scroll":"invalid"}'], ["too long query", JSON.stringify({ q: "x".repeat(1001) })],
  ["duplicate selection", '{"sectors":["same","same"]}'],
];
for (const [name, raw] of rejected) test(`${name} saved view reports error without changing draft, saved state or source`, async () => {
  const env = setup(raw); await env.session.open(); const before = env.session.getState();
  assert.equal(env.session.importBrowserView(before.contextGeneration), false);
  const after = env.session.getState();
  assert.deepEqual(after.draft, before.draft); assert.deepEqual(after.saved, before.saved);
  assert.equal(after.browserImport.status, "error"); assert.equal(after.dirty, before.dirty); assert.equal(env.calls.length, 1);
});

test("unavailable browser storage fails explicitly", () => {
  assert.throws(() => readSavedBrowserView({ getItem() { throw new Error("disabled"); } }), /could not be read/);
});

test("idle, loading and denied import perform no legacy read or mutation", async () => {
  const pending = deferred(), env = setup('{}', () => pending.promise);
  assert.equal(env.session.importBrowserView(0), false);
  const open = env.session.open(); assert.equal(env.session.importBrowserView(env.session.getState().contextGeneration), false);
  pending.reject(new WorkspaceError("sign-in", 401)); await open;
  assert.equal(env.session.importBrowserView(env.session.getState().contextGeneration), false); assert.equal(env.reads(), 0);
});

for (const failure of [new WorkspaceError("uncertain", 0, null, true), new WorkspaceError("conflict", 409, 9)])
test(`${failure.status === 409 ? "conflict" : "uncertain"} state refuses import and keeps exact pending request`, async () => {
  const calls = []; let mutations = 0;
  const env = setup('{}', async (path, options) => { calls.push({ path, ...options });
    if (options.method === "PUT") { mutations++; throw failure; } return revision(); });
  await env.session.open(); env.session.patchView({ q: "existing draft" }); await env.session.save();
  const before = env.session.getState(); assert.equal(env.session.importBrowserView(before.contextGeneration), false);
  assert.deepEqual(env.session.getState(), before); assert.equal(env.reads(), 0);
  if (failure.status !== 409) { await env.session.retry(); assert.equal(mutations, 2); assert.equal(calls[1].body, calls[2].body); }
});

test("context reset refuses prior control even when same workspace/revision is admitted again", async () => {
  const env = setup('{"q":"browser"}'); await env.session.open(); const old = env.session.getState().contextGeneration;
  await env.session.open(); const before = env.session.getState();
  assert.equal(env.session.importBrowserView(old), false); assert.deepEqual(env.session.getState(), before); assert.equal(env.reads(), 0);
  assert.equal(env.session.importBrowserView(before.contextGeneration), true);
  env.session.close(); assert.equal(env.session.getState().browserImport, null);
});

test("a pending write and accepted-but-unchecked revision refuse import before any browser read", async () => {
  const pending = deferred(); let current = revision(), reads = 0;
  const env = setup('{}', async (_path, options) => {
    if (options.method === "PUT") { await pending.promise; current = revision(2, JSON.parse(options.body).configuration); return current; }
    if (++reads > 1) throw new WorkspaceError("unavailable", 503);
    return current;
  });
  await env.session.open(); env.session.patchView({ q: "draft" }); const save = env.session.save();
  const writing = env.session.getState(); assert.equal(env.session.importBrowserView(writing.contextGeneration), false);
  assert.deepEqual(env.session.getState(), writing); pending.resolve(); await save;
  const unchecked = env.session.getState(); assert.equal(unchecked.needsRefresh, true);
  assert.equal(env.session.importBrowserView(unchecked.contextGeneration), false);
  assert.deepEqual(env.session.getState(), unchecked); assert.equal(env.reads(), 0);
});

test("inaccessible storage preserves admitted draft and saved identity", async () => {
  const session = createWorkspaceSession(() => {}, { request: async () => revision(),
    readBrowserView: () => readSavedBrowserView({ getItem() { throw new Error("SecurityError"); } }) });
  await session.open(); const before = session.getState(); assert.equal(session.importBrowserView(before.contextGeneration), false);
  assert.deepEqual(session.getState().draft, before.draft); assert.deepEqual(session.getState().saved, before.saved);
  assert.match(session.getState().browserImport.message, /could not be read/);
});

test("import does not weaken history/ordinary source-qualified restore", async () => {
  let current = revision(3), captured;
  const original = configuration(); original.view.q = "historical";
  const env = setup('{"q":"browser"}', async (path, options) => {
    if (path.includes("revisions")) return { revisions: [revision(1, original)], next_before: null };
    if (options.method === "POST") { captured = JSON.parse(options.body); current = revision(4, original, 1); }
    return structuredClone(current);
  });
  await env.session.open(); env.session.importBrowserView(env.session.getState().contextGeneration);
  await env.session.history(); assert.equal(await env.session.restore(1), true);
  assert.deepEqual(captured, { expected_revision: 3, source_revision: 1, request_key: "same-key-1" });
  assert.equal(env.session.getState().saved.restored_from_revision, 1); assert.equal(env.session.getState().draft.view.q, "historical");
});
