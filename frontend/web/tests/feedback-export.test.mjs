import assert from "node:assert/strict";
import test from "node:test";
import { feedbackFile } from "../src/app/proactive/feedback/export.ts";

const filters = { view: "notes", source: "proactive", exchanges: false };

test("download follows the filtered cursor past hidden pages and keeps complete text", async () => {
  const pages = [
    { items: [{ id: 21, note: "Before" }], next: 21 },
    { items: [], next: 11 },
    { items: [{ id: 7, note: "á".repeat(8000) }], next: null },
  ];
  const expected = pages.flatMap((page) => page.items);
  const cursors = [];
  const { file, count } = await feedbackFile(filters, async ({ before, ...options }) => {
    assert.deepEqual(options, filters);
    cursors.push(before);
    return pages.shift();
  }, () => {});
  assert.deepEqual(cursors, [null, 21, 11]);
  assert.equal(count, 2);
  assert.equal(file.type, "application/json");
  const parsed = JSON.parse(await file.text());
  assert.deepEqual(parsed.filters, filters);
  assert.deepEqual(parsed.items, expected);
});

test("incomplete or looping pages never return a partial file", async () => {
  for (const fail of [true, false]) {
    await assert.rejects(feedbackFile(filters, async ({ before }) => {
      if (before && fail) throw new Error("offline");
      return { items: [{ id: 1 }], next: 1 };
    }, () => {}));
  }
});
