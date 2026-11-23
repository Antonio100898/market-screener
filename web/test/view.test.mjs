// Persistence of the working view. Run with: node --test web/test/
import assert from "node:assert/strict";
import test, { beforeEach } from "node:test";

const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
};
globalThis.requestAnimationFrame = (fn) => fn();
globalThis.cancelAnimationFrame = () => {};
globalThis.history = { scrollRestoration: "auto" };   // as a browser provides it

const {
  hasActiveFilters, inRange, loadView, saveView, takeOverScrollRestoration, unfilteredView,
} = await import("../src/view.js");

beforeEach(() => store.clear());

test("a first visit shows the full universe", () => {
  const v = loadView();
  assert.deepEqual(v.sort, { key: "fit", dir: 1 });
  for (const bound of ["peMin", "peMax", "capMin", "capMax"]) assert.equal(v[bound], null, bound);
  assert.equal(v.scroll, 0);
  assert.equal(hasActiveFilters(v), false);
});

test("filters, ranges and sort survive a reload", () => {
  saveView({
    q: "steel", sectors: ["Energy"], venues: ["NYSE"], indexes: ["S&P 500"],
    peMin: 5, peMax: 15, capMin: 2, sort: { key: "eps10", dir: 1 },
  });
  const v = loadView();
  assert.equal(v.q, "steel");
  assert.deepEqual(v.sectors, ["Energy"]);
  assert.deepEqual(v.venues, ["NYSE"]);
  assert.deepEqual(v.indexes, ["S&P 500"]);
  assert.equal(v.peMin, 5);
  assert.equal(v.peMax, 15);
  assert.equal(v.capMin, 2);
  assert.equal(v.capMax, null, "settings that were not touched keep their value");
  assert.deepEqual(v.sort, { key: "eps10", dir: 1 });
});

test("saving the scroll position leaves the filters alone", () => {
  saveView({ q: "steel", peMax: 12 });
  saveView({ scroll: 1420 });
  const v = loadView();
  assert.equal(v.scroll, 1420);
  assert.equal(v.q, "steel");
  assert.equal(v.peMax, 12);
});

test("a multi-column sort survives a reload in priority order", () => {
  const sort = [{ key: "fit", dir: 1 }, { key: "pe", dir: 1 }];
  saveView({ sort });
  assert.deepEqual(loadView().sort, sort);
});

test("corrupt storage falls back to the unfiltered defaults", () => {
  store.set("screener-view", "{ not json");
  const v = loadView();
  assert.equal(v.peMax, null);
  assert.deepEqual(v.sort, { key: "fit", dir: 1 });
});

test("browser scroll restoration is taken over", () => {
  takeOverScrollRestoration();
  assert.equal(history.scrollRestoration, "manual");
});

test("clear-all values disable every table filter", () => {
  const cleared = unfilteredView();
  assert.equal(hasActiveFilters(cleared), false);
  for (const patch of [
    { sectors: ["Energy"] }, { venues: ["NYSE"] }, { indexes: ["S&P 500"] },
    { peMin: 0 }, { peMax: 15 }, { capMin: 2 }, { capMax: 10 },
  ]) assert.equal(hasActiveFilters({ ...cleared, ...patch }), true, JSON.stringify(patch));
});

test("a range keeps values inside its bounds and never treats missing as zero", () => {
  assert.equal(inRange(null, null, null), true, "no bounds keeps everything");
  assert.equal(inRange(null, 0, null), false, "a missing value is outside any bounded range");
  assert.equal(inRange(0, 0, 10), true);
  assert.equal(inRange(10, 0, 10), true, "bounds are inclusive");
  assert.equal(inRange(10.01, null, 10), false);
  assert.equal(inRange(4.99, 5, null), false);
});

test("two saves before the frame both persist", () => {
  const immediate = globalThis.requestAnimationFrame;
  const frames = [];
  globalThis.requestAnimationFrame = (fn) => frames.push(fn);
  try {
    saveView({ peMax: 10 });       // a filter change...
    saveView({ scroll: 0 });       // ...and the scroll event it causes, same frame
    assert.equal(store.size, 0, "nothing is written before the frame");
    assert.equal(frames.length, 1, "one write per frame");
    frames.shift()();
  } finally {
    globalThis.requestAnimationFrame = immediate;
  }
  const v = loadView();
  assert.equal(v.peMax, 10, "the earlier patch is not dropped");
  assert.equal(v.scroll, 0);
});
