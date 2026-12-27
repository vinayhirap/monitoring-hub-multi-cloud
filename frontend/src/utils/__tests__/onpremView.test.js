import test from "node:test";
import assert from "node:assert/strict";
import { targetState, formatBps } from "../onpremView.js";

test("an old successful reading reads as stale, never up", () => {
  const now = Date.parse("2026-12-26T10:00:00Z");
  const t = { enabled: 1, last_ok: 1, last_checked_at: "2026-12-26T09:59:00Z" };
  assert.equal(targetState(t, now), "up");
  assert.equal(targetState({ ...t, last_checked_at: "2026-12-26T09:00:00Z" }, now), "stale");
  assert.equal(targetState({ ...t, last_ok: 0 }, now), "down");
  assert.equal(targetState({ enabled: 1 }, now), "waiting");
  assert.equal(targetState({ ...t, enabled: 0 }, now), "off");
});

test("traffic is shown in readable units", () => {
  assert.equal(formatBps(950), "950 bps");
  assert.equal(formatBps(12_500_000), "12.5 Mbps");
  assert.equal(formatBps(undefined), "-");
});

test("map links monitored devices and lists unmonitored neighbours once", async () => {
  const { buildMap } = await import("../onpremView.js");
  const t = (id, name, extra = {}) => ({ id, name, address: `10.0.0.${id}`, aws_account_id: 1, neighbors: [], ...extra });
  const [tree, ...rest] = buildMap([
    t(1, "core", { neighbors: [{ name: "edge.site.local", address: "" }, { name: "ap-1", address: "10.0.0.9" }] }),
    t(2, "edge", { neighbors: [{ name: "core", address: "10.0.0.1" }, { name: "ap-1", address: "10.0.0.9" }] }),
    t(3, "printer", { parent_id: 2 }),
    t(4, "alone"),
  ]);
  assert.equal(rest.length, 0);
  const names = []; const walk = n => { names.push(n.name); n.children.forEach(walk); };
  walk(tree);
  assert.deepEqual(names.sort(), ["ap-1", "core", "edge", "printer"]);
});
