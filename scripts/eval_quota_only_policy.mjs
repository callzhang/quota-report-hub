// Run the same synthetic cases from each checkout: node /path/to/this/script.mjs
import { pathToFileURL } from "node:url";
import { resolve } from "node:path";

const { mergeLatestReport } = await import(pathToFileURL(resolve("lib/reports.js")));
const { pickBestAuthPoolCandidate } = await import(pathToFileURL(resolve("lib/auth-pool.js")));
const window = { used_percent: 2, remaining_percent: 98, window_minutes: 10080, reset_at: "2026-12-20T00:00:00Z" };
const quota = { source: "codex", account_id: "test", status: "ok", error: null, reported_at: "2026-12-14T00:01:00Z", auth_last_refresh: "2026-12-13T23:00:00Z", report_origin: "client", windows: { "5h": null, "1week": window }, usage_summary: { probe_kind: "quota_only", meter: { limit_id: "codex" } } };
const worker = { ...quota, report_origin: "worker", reported_at: "2026-12-14T00:00:00Z", usage_summary: { probe_source: "github_actions_worker", inference_succeeded: true, inference_auth_digest: "tested-digest" } };
const entry = { source: "codex", account_id: "test", auth_last_refresh: quota.auth_last_refresh, digest: "tested-digest" };
const rejected = { ...worker, status: "error", error: "workspace deactivated (402 deactivated_workspace)" };
const cases = [
  ["worker_rejected_then_quota", rejected, quota, entry, "2026-12-14T00:02:00Z"],
  ["quota_without_worker", null, quota, entry, "2026-12-14T00:02:00Z"],
  ["fresh_worker_same_generation", worker, quota, entry, "2026-12-14T00:02:00Z"],
  ["worker_without_completed_inference", { ...worker, usage_summary: { inference_succeeded: false } }, quota, entry, "2026-12-14T00:02:00Z"],
  ["worker_failed_inference_only", null, { ...worker, usage_summary: { inference_succeeded: false } }, entry, "2026-12-14T00:02:00Z"],
  ["worker_other_generation", worker, quota, { ...entry, digest: "new-digest" }, "2026-12-14T00:02:00Z"],
  ["expired_worker_fresh_quota", worker, { ...quota, reported_at: "2026-12-14T01:00:00Z" }, entry, "2026-12-14T01:01:00Z"],
  ["legacy_client", null, { ...quota, usage_summary: { meter: { limit_id: "codex" } } }, entry, "2026-12-14T00:02:00Z"],
];
for (const [name, before, incoming, candidateEntry, now] of cases) {
  const report = mergeLatestReport(before, incoming);
  const result = pickBestAuthPoolCandidate([report], [candidateEntry], { source: "codex", now });
  console.log(`${name}: ${result ? "eligible" : "withheld"}`);
}
