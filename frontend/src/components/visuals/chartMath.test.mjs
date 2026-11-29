// Tests for chartMath.mjs. Run: node --test frontend/src/components/visuals
import test from "node:test";
import assert from "node:assert/strict";
import { percents, pieSlices, barWidths, safeValue } from "./chartMath.mjs";

test("empty input gives no slices and no percents", () => {
  assert.deepEqual(pieSlices([]), []);
  assert.deepEqual(percents([]), []);
});

test("all zeros (and junk) never produce NaN", () => {
  assert.deepEqual(pieSlices([0, 0]), []);
  assert.deepEqual(percents([0, 0]), [0, 0]);
  assert.deepEqual(barWidths([0, 0]), [0, 0]);
  assert.equal(safeValue("abc"), 0);
  assert.equal(safeValue(-5), 0);
});

test("single slice is a full circle", () => {
  const s = pieSlices([5, 0]);
  assert.equal(s.length, 1);
  assert.equal(s[0].percent, 100);
  assert.match(s[0].path, /A 48 48 0 1 1/);
  assert.ok(!s[0].path.includes("NaN"));
});

test("percentages sum to 100 and paths are finite", () => {
  const vals = [1, 1, 1];
  assert.equal(percents(vals).reduce((a, b) => a + b, 0), 100);
  const s = pieSlices([33, 33, 34, 7]);
  assert.equal(s.reduce((a, b) => a + b.percent, 0), 100);
  s.forEach((x) => assert.ok(!x.path.includes("NaN")));
});

test("bar widths are relative to the max", () => {
  assert.deepEqual(barWidths([50, 100, 0]), [50, 100, 0]);
});
