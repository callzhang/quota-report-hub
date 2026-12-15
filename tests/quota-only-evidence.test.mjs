import test from "node:test";
import assert from "node:assert/strict";
import { mergeLatestReport } from "../lib/reports.js";
import { pickBestAuthPoolCandidate } from "../lib/auth-pool.js";
import { deriveAccountAvailability } from "../lib/account-availability.js";
process.env.TURSO_DATABASE_URL ||= "file::memory:";
process.env.TURSO_AUTH_TOKEN ||= "test-token";
const { ingestClientQuota } = await import("../lib/quota-ingest.js");

const window = { used_percent: 2, remaining_percent: 98, window_minutes: 10080, reset_at: "2026-12-20T00:00:00Z" };
const quota = { source: "codex", account_id: "test", status: "ok", error: null, reported_at: "2026-12-14T00:01:00Z", auth_last_refresh: "2026-12-13T23:00:00Z", report_origin: "client", windows: { "5h": null, "1week": window }, usage_summary: { probe_kind: "quota_only", meter: { limit_id: "codex" } } };
const prior = { ...quota, report_origin: "worker", reported_at: "2026-12-14T00:00:00Z", usage_summary: { probe_source: "github_actions_worker", inference_succeeded: true, inference_auth_digest: "tested-digest" } };
const entry = { source: "codex", account_id: "test", auth_last_refresh: quota.auth_last_refresh, digest: "tested-digest" };

test("quota-only report keeps workspace rejection while updating quota", () => {
  const merged = mergeLatestReport({ ...prior, status: "error", error: "workspace deactivated (402 deactivated_workspace)" }, quota);
  assert.equal(merged.status, "error");
  assert.equal(merged.error, "workspace deactivated (402 deactivated_workspace)");
  assert.equal(merged.windows["1week"].remaining_percent, 98);
});

test("quota-only reading without worker evidence is not lent", () => {
  const merged = mergeLatestReport(null, quota);
  const candidate = pickBestAuthPoolCandidate([merged], [entry], { source: "codex", now: "2026-12-14T00:02:00Z" });
  assert.equal(candidate, null);
});

test("quota-only reading cannot carry worker evidence to a different credential generation", () => {
  const merged = mergeLatestReport(prior, quota);
  const candidate = pickBestAuthPoolCandidate([merged], [{ ...entry, digest: "new-digest" }], { source: "codex", now: "2026-12-14T00:02:00Z" });
  assert.equal(candidate, null);
});

test("fresh worker evidence on the same generation remains eligible, but expires", () => {
  const merged = mergeLatestReport(prior, quota);
  assert.notEqual(pickBestAuthPoolCandidate([merged], [entry], { source: "codex", now: "2026-12-14T00:02:00Z" }), null);
  assert.equal(pickBestAuthPoolCandidate([merged], [entry], { source: "codex", now: "2026-12-14T01:01:00Z" }), null);
  assert.equal(pickBestAuthPoolCandidate([merged], [entry], { source: "codex", now: "2026-12-14T00:02:00Z", enable_quota_only: false }), null);
});

test("after enablement an unsuccessful worker inference is not lent on its own quota reading", () => {
  const failed = { ...prior, usage_summary: { inference_succeeded: false } };
  assert.equal(pickBestAuthPoolCandidate([failed], [entry], { source: "codex", now: "2026-12-14T00:02:00Z" }), null);
});

test("a worker quota snapshot is not evidence of inference when the turn did not succeed", () => {
  const noInference = { ...prior, usage_summary: { inference_succeeded: false } };
  const merged = mergeLatestReport(noInference, quota);
  assert.equal(pickBestAuthPoolCandidate([merged], [entry], { source: "codex", now: "2026-12-14T00:02:00Z" }), null);
});

test("dashboard does not advertise stale inference evidence as available", () => {
  const merged = mergeLatestReport(prior, quota);
  const item = { ...merged, digest: entry.digest, display_windows: merged.windows, effective_status: "ok" };
  assert.equal(deriveAccountAvailability(item, "2026-12-14T01:01:00Z").reason, "inference_unverified");
});

test("worker unavailability after a quota-only reading is not hidden by the quota window", () => {
  const merged = mergeLatestReport(mergeLatestReport(prior, quota), { ...prior, status: "error", error: "workspace deactivated (402 deactivated_workspace)", reported_at: "2026-12-14T00:03:00Z", windows: { "5h": null, "1week": null } });
  assert.equal(merged.status, "error");
  assert.equal(merged.error, "workspace deactivated (402 deactivated_workspace)");
});

test("quota-only ingest stays off until both the phase and live flag allow it", async () => {
  let written = 0;
  const deps = { source: "codex", quotaPayload: quota, reporterEmail: "test@example.com", tokenOwnerImpl: async () => null, upsertImpl: async () => { written++; } };
  for (const [when, enabled] of [["2026-12-15T05:29:59Z", true], ["2026-12-15T05:30:00Z", false]]) {
    const result = await ingestClientQuota({ ...deps, nowImpl: () => new Date(when), quotaOnlyEnabledImpl: async () => enabled });
    assert.equal(result.reason, "quota_only_not_enabled");
  }
  const accepted = await ingestClientQuota({ ...deps, nowImpl: () => new Date("2026-12-15T05:30:00Z"), quotaOnlyEnabledImpl: async () => true });
  assert.equal(accepted.ok, true);
  assert.equal(written, 1);
});
