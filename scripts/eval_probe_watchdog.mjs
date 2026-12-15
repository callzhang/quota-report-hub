// Fixed simulation of the observed p90 scheduled-start gap. This models successful eight-minute
// worker passes and instantaneous GitHub queueing; it does not claim those conditions always hold.
import { createProbeWatchdog } from "../lib/probe-watchdog.js";

async function simulate(withWatchdog) {
  const start = Date.parse("2026-12-15T12:00:00Z");
  let minute = 0;
  let snapshot = start;
  let evidence = start;
  let completion = null;
  let dispatches = 0;
  let unavailableMinutes = 0;
  const now = () => new Date(start + minute * 60000);
  const watchdog = createProbeWatchdog({
    now,
    enabled: async () => true,
    snapshots: async () => [{ captured_at: new Date(snapshot).toISOString() }],
    workflowActive: async () => ({ ok: true, active: completion !== null }),
    dispatch: async () => {
      dispatches++;
      completion = now().getTime() + 8 * 60000;
      return { ok: true };
    },
  });
  for (minute = 0; minute < 14 * 60; minute++) {
    if (completion !== null && now().getTime() >= completion) {
      snapshot = completion;
      evidence = completion;
      completion = null;
    }
    if (withWatchdog && minute % 5 === 0) await watchdog.tick();
    if (now().getTime() - evidence >= 60 * 60000) unavailableMinutes++;
  }
  return { unavailable_minutes: unavailableMinutes, workflow_dispatches: dispatches };
}

console.log(JSON.stringify({
  case: "14h_without_scheduled_start_8min_successful_worker",
  without_watchdog: await simulate(false),
  with_watchdog: await simulate(true),
}));
