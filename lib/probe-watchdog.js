import { CODEX_QUOTA_ONLY_PHASE_AT } from "./quota-only-evidence.js";

// A worker reports after a full serial pass. With a 25-minute staleness threshold, a five-minute
// tick and a worst-case 12-account pass of 24 minutes, new evidence can arrive before the one-hour
// selection deadline. If GitHub cannot start a worker in time, selection remains fail-closed.
export const PROBE_SNAPSHOT_STALE_MS = 25 * 60 * 1000;
export const WATCHDOG_INTERVAL_MS = 5 * 60 * 1000;

export async function runProbeWatchdog({ now, enabled, snapshots, workflowActive, dispatch }) {
  const current = now();
  if (current.getTime() < Date.parse(CODEX_QUOTA_ONLY_PHASE_AT) || !await enabled()) {
    return { dispatched: false, reason: "disabled" };
  }
  const rows = await snapshots();
  const latest = rows[rows.length - 1];
  if (latest) {
    const timestamp = Date.parse(latest.captured_at || "");
    if (!Number.isFinite(timestamp) || timestamp > current.getTime()) {
      return { dispatched: false, reason: "snapshot_time_invalid" };
    }
    if (current.getTime() - timestamp < PROBE_SNAPSHOT_STALE_MS) {
      return { dispatched: false, reason: "recent_snapshot" };
    }
  }
  const state = await workflowActive();
  if (!state.ok) return { dispatched: false, reason: "workflow_state_unavailable" };
  if (state.active) return { dispatched: false, reason: "worker_active" };
  const result = await dispatch();
  if (!result.ok) return { dispatched: false, reason: "dispatch_failed", status: result.status };
  return { dispatched: true, reason: "stale_snapshot" };
}

export function createProbeWatchdog(deps) {
  let running = false;
  let lastDispatch = null;
  return {
    async tick() {
      if (running) return { dispatched: false, reason: "in_progress" };
      const current = deps.now().getTime();
      if (lastDispatch !== null && current - lastDispatch < PROBE_SNAPSHOT_STALE_MS) {
        return { dispatched: false, reason: "dispatch_cooldown" };
      }
      running = true;
      try {
        const result = await runProbeWatchdog(deps);
        if (result.dispatched) lastDispatch = current;
        return result;
      } finally {
        running = false;
      }
    },
  };
}

export function startProbeWatchdog(deps, logger = console) {
  const watchdog = createProbeWatchdog(deps);
  const tick = () => watchdog.tick().then((result) => {
    if (result.dispatched || ["workflow_state_unavailable", "dispatch_failed", "snapshot_time_invalid"].includes(result.reason)) {
      logger.info("quota probe watchdog", result);
    }
  }).catch((error) => logger.error("quota probe watchdog failed", { type: error?.name || "Error" }));
  const timer = setInterval(tick, WATCHDOG_INTERVAL_MS);
  timer.unref();
  void tick();
  return () => clearInterval(timer);
}
