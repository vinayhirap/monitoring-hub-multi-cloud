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
