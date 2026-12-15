import test from "node:test";
import assert from "node:assert/strict";
import { runProbeWatchdog, createProbeWatchdog } from "../lib/probe-watchdog.js";

const now = new Date("2026-12-15T12:00:00Z");
function deps(overrides = {}) {
  return {
    now: () => now,
    enabled: async () => true,
    snapshots: async () => [{ captured_at: "2026-12-15T11:00:00Z" }],
    workflowActive: async () => ({ ok: true, active: false }),
    dispatch: async () => ({ ok: true }),
    ...overrides,
  };
}

test("a disabled phase never starts a worker", async () => {
  let calls = 0;
  const result = await runProbeWatchdog(deps({ enabled: async () => false, dispatch: async () => { calls++; } }));
  assert.equal(result.reason, "disabled");
  assert.equal(calls, 0);
});

test("fresh snapshots do not start another worker", async () => {
  let calls = 0;
  const result = await runProbeWatchdog(deps({ snapshots: async () => [{ captured_at: "2026-12-15T11:45:00Z" }], dispatch: async () => { calls++; } }));
  assert.equal(result.reason, "recent_snapshot");
  assert.equal(calls, 0);
});

test("an active or queued worker is never interrupted or replaced", async () => {
  let calls = 0;
  const result = await runProbeWatchdog(deps({ workflowActive: async () => ({ ok: true, active: true }), dispatch: async () => { calls++; } }));
  assert.equal(result.reason, "worker_active");
  assert.equal(calls, 0);
});

test("stale snapshots without an active worker dispatch one normal cycle", async () => {
  let calls = 0;
  const result = await runProbeWatchdog(deps({ dispatch: async () => { calls++; return { ok: true }; } }));
  assert.equal(result.dispatched, true);
  assert.equal(calls, 1);
});

test("unknown GitHub queue state fails closed", async () => {
  let calls = 0;
  const result = await runProbeWatchdog(deps({ workflowActive: async () => ({ ok: false }), dispatch: async () => { calls++; } }));
  assert.equal(result.reason, "workflow_state_unavailable");
  assert.equal(calls, 0);
});

test("a future or malformed snapshot never causes a dispatch loop", async () => {
  let calls = 0;
  for (const captured_at of ["2026-12-15T12:01:00Z", "invalid"]) {
    const result = await runProbeWatchdog(deps({
      snapshots: async () => [{ captured_at }],
      dispatch: async () => { calls++; return { ok: true }; },
    }));
    assert.equal(result.reason, "snapshot_time_invalid");
  }
  assert.equal(calls, 0);
});

test("an empty snapshot history starts a worker when the queue is empty", async () => {
  let calls = 0;
  const result = await runProbeWatchdog(deps({
    snapshots: async () => [],
    dispatch: async () => { calls++; return { ok: true }; },
  }));
  assert.equal(result.dispatched, true);
  assert.equal(calls, 1);
});

test("overlapping ticks and eventual consistency cannot queue duplicate work", async () => {
  let release;
  let calls = 0;
  const pending = new Promise((resolve) => { release = resolve; });
  const watchdog = createProbeWatchdog(deps({ dispatch: async () => { calls++; await pending; return { ok: true }; } }));
  const first = watchdog.tick();
  const overlapping = await watchdog.tick();
  assert.equal(overlapping.reason, "in_progress");
  release();
  await first;
  const repeated = await watchdog.tick();
  assert.equal(repeated.reason, "dispatch_cooldown");
  assert.equal(calls, 1);
});
