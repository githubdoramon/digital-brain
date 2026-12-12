import assert from "node:assert/strict";
import test from "node:test";
import { streamSystemLogs } from "../src/lib/api.ts";
import { mergeLogs, watchStream } from "../src/app/system/log-stream.ts";

function entry(id, time, service = "orchestrator") {
  return { id, service, timestamp: `2026-01-01T10:00:${time}Z`, level: "info", message: "event" };
}

test("late snapshots merge with live events and restarted IDs survive replay", () => {
  const prior = entry(1, "01.000001");
  const live = entry(1, "01.000002");
  const gateway = entry(1, "01.000002", "robot_gateway");
  const merged = mergeLogs(mergeLogs([], [live], 3), [gateway, prior, live, prior], 3);
  assert.deepEqual(merged.map(row => row.timestamp), [prior.timestamp, live.timestamp, gateway.timestamp]);
  assert.equal(new Set(merged.map(row => row.rowKey)).size, 3);
  assert.equal(mergeLogs(merged, [prior], 3), merged);
  assert.deepEqual(mergeLogs(merged, [entry(2, "02")], 3).map(row => row.id), [1, 1, 2]);
});

test("heartbeats signal readiness once and a silent stream is aborted", async () => {
  const parent = new AbortController();
  let ready = 0;
  await assert.rejects(watchStream(parent.signal, async (signal, activity) => {
    assert.equal(ready, 0);
    activity();
    activity();
    await new Promise((_, reject) => signal.addEventListener("abort", () => reject(signal.reason)));
  }, () => ready++, 10), /stopped responding/);
  assert.equal(ready, 1);
  assert.equal(parent.signal.aborted, false);
});

test("pause cancels a connection without reporting it as live", async () => {
  const parent = new AbortController();
  await watchStream(parent.signal, async (signal, activity) => {
    parent.abort();
    assert.ok(signal.aborted);
    activity();
  }, () => assert.fail("stale connection"));
});

test("an idle service heartbeat counts as activity without creating an entry", async t => {
  const events = [];
  let activity = 0;
  t.mock.method(globalThis, "fetch", async () => new Response(": keep-alive\n\n"));
  await streamSystemLogs("all", e => events.push(e), assert.fail, undefined, "orchestrator", () => activity++);
  assert.equal(activity, 1);
  assert.deepEqual(events, []);
});
