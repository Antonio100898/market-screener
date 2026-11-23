// Formatting of the price-history figures: "−0% below the high" reads badly.
import assert from "node:assert/strict";
import test from "node:test";
import { below } from "../src/format.js";

test("a price at its own high is 0% below it, not minus zero", () => {
  assert.equal(below(0), "0%");
  assert.equal(below(0.4), "0%");
  assert.equal(below(20.4), "−20%");
  assert.equal(below(null), "—");
});

test("only the four familiar currencies get a symbol; others show their code", async () => {
  const { currencySymbol } = await import("../src/format.js");
  assert.equal(currencySymbol(undefined), "$");
  assert.equal(currencySymbol("USD"), "$");
  assert.equal(currencySymbol("EUR"), "€");
  assert.equal(currencySymbol("GBP"), "£");
  assert.equal(currencySymbol("JPY"), "¥");
  assert.equal(currencySymbol("CNY"), "CNY ");
  assert.equal(currencySymbol("CAD"), "CAD ");
});
