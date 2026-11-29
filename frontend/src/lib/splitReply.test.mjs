// Tests for splitReply: the pure function that separates a chat reply into
// the plain-text part and the optional OpenUI Lang visual part.
// Run with: node --test frontend/src/lib/splitReply.test.mjs
import test from "node:test";
import assert from "node:assert/strict";
import { splitReply } from "./splitReply.mjs";

test("no delimiter returns the content unchanged and no visual", () => {
  const content = "Fee is 2L.\n";
  assert.deepEqual(splitReply(content), { text: content, visual: null });
});

test("splits text and visual at the delimiter line", () => {
  const out = splitReply("Fee is 2L.\n---visual---\nroot = Card(...)\n");
  assert.deepEqual(out, { text: "Fee is 2L.", visual: "root = Card(...)" });
});

test("delimiter with nothing after it gives visual null", () => {
  assert.deepEqual(splitReply("Fee is 2L.\n---visual---"), { text: "Fee is 2L.", visual: null });
  assert.deepEqual(splitReply("Fee is 2L.\n---visual---\n  \n"), { text: "Fee is 2L.", visual: null });
});

test("partial delimiter at the end of a streaming reply is hidden", () => {
  assert.deepEqual(splitReply("Fee is 2L.\n---vis"), { text: "Fee is 2L.", visual: null });
  assert.deepEqual(splitReply("Fee is 2L.\n---visual--"), { text: "Fee is 2L.", visual: null });
});

test("lone trailing dashes on the last line are hidden", () => {
  for (const tail of ["-", "--", "---"]) {
    assert.deepEqual(splitReply(`Fee is 2L.\n${tail}`), { text: "Fee is 2L.", visual: null });
  }
});

test("normal lines that merely contain dashes are not altered", () => {
  const content = "Tuition - see below";
  assert.deepEqual(splitReply(content), { text: content, visual: null });
});

test("delimiter inside a sentence is not a delimiter", () => {
  const content = "Use ---visual--- to start a chart.";
  assert.deepEqual(splitReply(content), { text: content, visual: null });
});

test("a second delimiter stays inside visual", () => {
  const out = splitReply("A\n---visual---\nx = 1\n---visual---\ny = 2");
  assert.equal(out.text, "A");
  assert.equal(out.visual, "x = 1\n---visual---\ny = 2");
});
