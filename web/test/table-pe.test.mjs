// The Research table's P/E reads the export-settled `pe`; it never recomputes it.
import assert from "node:assert/strict";
import test from "node:test";
import { TINY_PE, tablePe } from "../src/screen.js";

test("a P/E stored as 0 is positive and below 0.01, never zero", () => {
  const pe = tablePe({ pe: 0 });
  assert.equal(pe, TINY_PE);
  assert.ok(pe > 0 && pe < 0.01);
});

test("other P/E values pass through and missing stays missing", () => {
  assert.equal(tablePe({ pe: 14.2 }), 14.2);
  assert.equal(tablePe({ pe: null }), null);
  assert.equal(tablePe({}), null);
});
