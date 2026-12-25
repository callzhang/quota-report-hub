import test from "node:test";
import assert from "node:assert/strict";
import { authPoolStatusPayload, mergeLatestReport, sanitizeReport, statusPayload } from "../lib/reports.js";
import { refreshValidityFromReport } from "../lib/auth-status.js";

test("sanitizeReport normalizes the quota payload", () => {
  const sanitized = sanitizeReport({
    source: "codex",
    hostname: "mbp",
    reporter_name: "derek@mbp",
    reported_at: "2026-04-19T20:00:00Z",
    account_id: "acct-1",
    email: "a@example.com",
    plan_name: "Pro Lite",
    windows: {
      "5h": { remaining_percent: 42.0 },
      "1week": { remaining_percent: 77.0 }
    }
  });

  assert.equal(sanitized.email, "a@example.com");
  assert.equal(sanitized.windows["5h"].remaining_percent, 42.0);
  assert.equal(sanitized.windows["1week"].remaining_percent, 77.0);
});

test("sanitizeReport keeps unavailable windows null instead of forcing fake zeros", () => {
  const sanitized = sanitizeReport({
    source: "codex",
    hostname: "gpu4",
    reporter_name: "derek@gpu4",
    account_id: "acct-2",
    status: "error",
    error: "missing quota details",
    windows: {
      "5h": null,
      "1week": null,
    },
  });

  assert.equal(sanitized.windows["5h"], null);
  assert.equal(sanitized.windows["1week"], null);
});

test("sanitizeReport preserves claude usage summary payloads", () => {
  const sanitized = sanitizeReport({
    source: "claude",
    hostname: "mbp",
    reporter_name: "derek@mbp",
    account_id: "claude-oauth-123",
    plan_name: "Max",
    usage_summary: {
      auth_method: "oauth_token",
      rate_limit_tier: "default_claude_max_20x",
      stats: {
        total_sessions: 31,
      },
    },
  });

  assert.equal(sanitized.plan_name, "Max");
  assert.equal(sanitized.usage_summary.rate_limit_tier, "default_claude_max_20x");
  assert.equal(sanitized.usage_summary.stats.total_sessions, 31);
});

test("sanitizeReport drops expired claude client statusline windows", () => {
  const sanitized = sanitizeReport({
    source: "claude",
    hostname: "mbp",
    reporter_name: "derek@mbp",
    reported_at: "2026-05-30T09:32:47Z",
    account_id: "claude-leizhang0121@gmail.com",
    status: "ok",
    usage_summary: {
      quota_source: "statusline_snapshot",
      snapshot_reported_at: "2026-05-20T01:08:29Z",
    },
    report_origin: "client",
    windows: {
      "5h": { used_percent: 9, remaining_percent: 91, reset_at: "2026-05-18T11:40:00Z" },
      "1week": { used_percent: 32, remaining_percent: 68, reset_at: "2026-05-19T12:00:00Z" },
    },
  });

  assert.equal(sanitized.windows["5h"], null);
  assert.equal(sanitized.windows["1week"], null);
});

test("sanitizeReport normalizes explicit report origin", () => {
  const sanitized = sanitizeReport({
    source: "codex",
    account_id: "acct-1",
    report_origin: "CLIENT",
    windows: {
      "5h": { remaining_percent: 42, reset_at: "2026-04-22T15:00:00Z" },
      "1week": { remaining_percent: 80, reset_at: "2026-04-28T15:00:00Z" },
    },
  });

  assert.equal(sanitized.report_origin, "client");
});

test("statusPayload counts reports and sources", () => {
  const payload = statusPayload([
    { source: "codex", reported_at: "2026-04-19T20:00:00Z" },
    { source: "claude", reported_at: "2026-04-19T20:10:00Z" },
  ], "2026-04-19T20:30:00Z");

  assert.equal(payload.report_count, 2);
  assert.equal(payload.source_count, 2);
});

test("statusPayload keeps report status even after one hour while marking freshness", () => {
  const payload = statusPayload([
    { source: "codex", status: "ok", reported_at: "2026-04-19T18:00:00Z" },
    { source: "claude", status: "ok", reported_at: "2026-04-19T19:30:30Z" },
  ], "2026-04-19T20:30:31Z");

  assert.equal(payload.items[0].is_stale, true);
  assert.equal(payload.items[0].effective_status, "ok");
  assert.equal(payload.items[0].age_seconds, 9031);
  assert.equal(payload.items[1].is_stale, true);
  assert.equal(payload.items[1].effective_status, "ok");
});

test("statusPayload marks live claude 429 probes as rate_limited", () => {
  const payload = statusPayload([
    {
      source: "claude",
      status: "ok",
      reported_at: "2026-04-19T20:25:00Z",
      usage_summary: {
        rate_limit_probe: {
          status_code: 429,
          api_error: "Rate limited. Please try again later.",
        },
      },
    },
  ], "2026-04-19T20:30:00Z");

  assert.equal(payload.items[0].is_stale, false);
  assert.equal(payload.items[0].effective_status, "rate_limited");
});

test("statusPayload separates quota snapshot from refresh validity", () => {
  const payload = statusPayload([
    {
      source: "claude",
      status: "error",
      error: "refresh_token_rejected",
      account_id: "claude-a@example.com",
      reported_at: "2026-04-21T10:15:00Z",
      windows: { "5h": null, "1week": null },
    },
  ], "2026-04-21T10:30:00Z");

  assert.equal(payload.items[0].quota_snapshot_state.status, "unavailable");
  assert.equal(payload.items[0].quota_snapshot_state.label, "quota unavailable");
  assert.equal(payload.items[0].refresh_validity.status, "rejected");
  assert.equal(payload.items[0].refresh_validity.label, "refresh rejected");
});

test("statusPayload marks refresh validity confirmed after a real token refresh", () => {
  const payload = statusPayload([
    {
      source: "claude",
      status: "ok",
      account_id: "claude-a@example.com",
      reported_at: "2026-04-21T10:15:00Z",
      usage_summary: { token_refresh: { status: "refreshed" } },
      windows: {
        "5h": { remaining_percent: 90, reset_at: "2026-04-21T15:00:00Z" },
        "1week": { remaining_percent: 80, reset_at: "2026-04-28T10:00:00Z" },
      },
    },
  ], "2026-04-21T10:30:00Z");

  assert.equal(payload.items[0].quota_snapshot_state.status, "fresh");
  assert.equal(payload.items[0].refresh_validity.status, "confirmed");
  assert.equal(payload.items[0].refresh_validity.label, "refresh verified");
});

test("statusPayload attaches a derived account availability state", () => {
  const payload = statusPayload([
    {
      source: "codex",
      status: "ok",
      account_id: "codex-a@example.com",
      reported_at: "2026-04-21T10:15:00Z",
      windows: {
        "5h": null,
        "1week": { remaining_percent: 6, reset_at: "2026-04-28T10:00:00Z" },
      },
    },
  ], "2026-04-21T10:30:00Z");

  assert.deepEqual(payload.items[0].availability, {
    state: "available",
    currently_usable: true,
    reason: "meets_rotation_threshold",
    tone: "success",
    summary: "Current quota meets the rotation threshold.",
    current_quota: {
      window: "1week",
      remaining_percent: 6,
      reset_at: "2026-04-28T10:00:00Z",
      captured_at: "2026-04-21T10:15:00Z",
      windows: {
        "1week": {
          remaining_percent: 6,
          reset_at: "2026-04-28T10:00:00Z",
          captured_at: "2026-04-21T10:15:00Z",
        },
      },
    },
      historical_snapshot: null,
      next_transition_at: "2026-04-21T11:15:00.001Z",
  });
});

test("statusPayload keeps auth invalidation distinct from refresh token rejection", () => {
  const payload = statusPayload([
    {
      source: "codex",
      status: "error",
      error: "auth failed (401 unauthorized)",
      first_invalidated_at: "2026-04-21T10:00:00Z",
      account_id: "codex-a@example.com",
      reported_at: "2026-04-21T10:15:00Z",
      windows: {
        "5h": null,
        "1week": { remaining_percent: 99, reset_at: "2026-04-28T10:00:00Z" },
      },
    },
  ], "2026-04-21T10:30:00Z");

  assert.equal(payload.items[0].refresh_validity.status, "rejected");
  assert.equal(payload.items[0].availability.state, "unavailable");
  assert.equal(payload.items[0].availability.reason, "auth_invalidated");
});

test("statusPayload keeps codex rows without quota windows visible", () => {
  const payload = statusPayload([
    {
      source: "codex",
      status: "error",
      account_id: "keep-error",
      windows: { "5h": null, "1week": null },
      reported_at: "2026-04-19T20:00:00Z",
    },
    {
      source: "codex",
      status: "ok",
      account_id: "keep-me",
      windows: {
        "5h": { remaining_percent: 25, reset_at: "2026-04-20T05:00:00Z" },
        "1week": { remaining_percent: 60, reset_at: "2026-04-25T05:00:00Z" },
      },
      reported_at: "2026-04-19T20:01:00Z",
    },
  ], "2026-04-19T20:30:00Z");

  assert.equal(payload.report_count, 2);
  assert.equal(payload.items[0].account_id, "keep-error");
  assert.equal(payload.items[1].account_id, "keep-me");
});

test("mergeLatestReport keeps prior good windows when a newer report has n/a windows", () => {
  const previous = sanitizeReport({
    source: "codex",
    hostname: "gpu4",
    reporter_name: "derek@gpu4",
    reported_at: "2026-04-21T04:00:00Z",
    account_id: "acct-1",
    status: "ok",
    windows: {
      "5h": { used_percent: 25, remaining_percent: 75, reset_at: "2026-04-21T09:00:00Z" },
      "1week": { used_percent: 40, remaining_percent: 60, reset_at: "2026-04-27T09:00:00Z" },
    },
  });
  const incoming = sanitizeReport({
    source: "codex",
    hostname: "gpu4",
    reporter_name: "derek@gpu4",
    reported_at: "2026-04-21T04:15:00Z",
    account_id: "acct-1",
    status: "error",
    error: "missing quota details",
    windows: { "5h": null, "1week": null },
  });

  const merged = mergeLatestReport(previous, incoming);

  assert.equal(merged.reported_at, "2026-04-21T04:15:00Z");
  assert.equal(merged.error, "missing quota details");
  assert.equal(merged.windows_stale, true);
  assert.equal(merged.windows["5h"].remaining_percent, 75);
  assert.equal(merged.windows["1week"].remaining_percent, 60);
});

test("mergeLatestReport accepts newer non-null windows", () => {
  const previous = sanitizeReport({
    source: "codex",
    hostname: "gpu4",
    reporter_name: "derek@gpu4",
    reported_at: "2026-04-21T04:00:00Z",
    account_id: "acct-1",
    status: "ok",
    windows: {
      "5h": { used_percent: 25, remaining_percent: 75, reset_at: "2026-04-21T09:00:00Z" },
      "1week": { used_percent: 40, remaining_percent: 60, reset_at: "2026-04-27T09:00:00Z" },
    },
  });
  const incoming = sanitizeReport({
    source: "codex",
    hostname: "gpu4",
    reporter_name: "derek@gpu4",
    reported_at: "2026-04-28T10:00:00Z",
    account_id: "acct-1",
    status: "ok",
    windows: {
      "5h": { used_percent: 10, remaining_percent: 90, reset_at: "2026-04-28T15:00:00Z" },
      "1week": { used_percent: 35, remaining_percent: 65, reset_at: "2026-04-28T10:00:00Z" },
    },
  });

  const merged = mergeLatestReport(previous, incoming);

  assert.equal(merged.reported_at, "2026-04-28T10:00:00Z");
  assert.equal(merged.windows_stale, false);
  assert.equal(merged.windows["5h"].remaining_percent, 90);
  assert.equal(merged.windows["1week"].remaining_percent, 65);
});

test("mergeLatestReport keeps worker claude windows when a newer client statusline is expired", () => {
  const previous = sanitizeReport({
    source: "claude",
    hostname: "github-actions",
    reporter_name: "actions@runner",
    reported_at: "2026-05-30T09:19:11Z",
    account_id: "claude-leizhang0121@gmail.com",
    status: "ok",
    report_origin: "worker",
    windows: {
      "5h": { used_percent: 1, remaining_percent: 99, reset_at: "2026-05-30T11:10:00Z" },
      "1week": { used_percent: 7, remaining_percent: 93, reset_at: "2026-06-04T03:00:00Z" },
    },
  });
  const incoming = sanitizeReport({
    source: "claude",
    hostname: "mbp",
    reporter_name: "derek@mbp",
    reported_at: "2026-05-30T09:32:47Z",
    account_id: "claude-leizhang0121@gmail.com",
    status: "ok",
    report_origin: "client",
    usage_summary: {
      quota_source: "statusline_snapshot",
      snapshot_reported_at: "2026-05-20T01:08:29Z",
    },
    windows: {
      "5h": { used_percent: 9, remaining_percent: 91, reset_at: "2026-05-18T11:40:00Z" },
      "1week": { used_percent: 32, remaining_percent: 68, reset_at: "2026-05-19T12:00:00Z" },
    },
  });

  const merged = mergeLatestReport(previous, incoming);

  assert.equal(merged.reported_at, "2026-05-30T09:32:47Z");
  assert.equal(merged.windows_stale, true);
  assert.equal(merged.windows["5h"].remaining_percent, 99);
  assert.equal(merged.windows["1week"].remaining_percent, 93);
});

test("mergeLatestReport preserves known quota when a client jumps reset before the current window resets", () => {
  const previous = sanitizeReport({
    source: "codex",
    hostname: "gpu4",
    reporter_name: "derek@gpu4",
    reported_at: "2026-05-21T09:45:01Z",
    report_origin: "client",
    account_id: "leizhang0121@gmail.com",
    status: "ok",
    windows: {
      "5h": { used_percent: 10, remaining_percent: 90, reset_at: "2026-05-21T13:37:02Z" },
      "1week": { used_percent: 56, remaining_percent: 44, reset_at: "2026-05-26T21:23:39Z" },
    },
  });
  const incoming = sanitizeReport({
    source: "codex",
    hostname: "old-client",
    reporter_name: "old@old-client",
    reported_at: "2026-05-21T09:59:32Z",
    report_origin: "client",
    account_id: "leizhang0121@gmail.com",
    status: "ok",
    windows: {
      "5h": { used_percent: 0, remaining_percent: 100, reset_at: "2026-05-21T15:01:26Z" },
      "1week": { used_percent: 0, remaining_percent: 100, reset_at: "2026-05-28T10:01:26Z" },
    },
  });

  const merged = mergeLatestReport(previous, incoming);

  assert.equal(merged.reported_at, "2026-05-21T09:59:32Z");
  assert.equal(merged.hostname, "old-client");
  assert.equal(merged.windows_stale, true);
  assert.equal(merged.windows["5h"].remaining_percent, 90);
  assert.equal(merged.windows["5h"].reset_at, "2026-05-21T13:37:02Z");
  assert.equal(merged.windows["1week"].remaining_percent, 44);
  assert.equal(merged.windows["1week"].reset_at, "2026-05-26T21:23:39Z");
});

test("a stale worker row yields to a client immediately in everything but the anchor", () => {
  // This test used to assert that a complete client report replaced the stale worker row wholesale,
  // anchor included. That immediacy is what latched ceshi@stardust.ai for 37 hours: a client moving
  // an unexpired anchor is the exact shape of BOTH a real re-anchor and a misattributed reading, and
  // over 82,703 events the client-proposed moves were 1,409 outliers against 919 real ones. So the
  // staleness lifts and every non-anchor field updates at once; the weekly anchor waits for the next
  // report to confirm it (measured median 2.8 min, p90 15.6 min).
  const previous = sanitizeReport({
    source: "codex",
    hostname: "worker",
    reporter_name: "actions@runner",
    reported_at: "2026-06-10T01:26:11Z",
    report_origin: "worker",
    account_id: "derek@preseen.ai",
    status: "ok",
    windows_stale: true,
    windows: {
      "5h": { used_percent: 9, remaining_percent: 91, reset_at: "2026-06-10T04:33:37Z" },
      "1week": { used_percent: 100, remaining_percent: 0, reset_at: "2026-06-10T02:04:00Z" },
    },
  });
  const incoming = sanitizeReport({
    source: "codex",
    hostname: "MacBook-Air.local",
    reporter_name: "derek@MacBook-Air.local",
    reported_at: "2026-06-10T01:30:51Z",
    report_origin: "client",
    account_id: "derek@preseen.ai",
    status: "ok",
    windows: {
      "5h": { used_percent: 9, remaining_percent: 91, reset_at: "2026-06-10T04:33:37Z" },
      "1week": { used_percent: 94, remaining_percent: 6, reset_at: "2026-06-11T00:30:03Z" },
    },
  });

  const merged = mergeLatestReport(previous, incoming);

  assert.equal(merged.report_origin, "client");
  assert.equal(merged.windows_stale, false, "the stale carry-forward is lifted at once");
  // The 5h anchor did not move, so its numbers are taken immediately.
  assert.equal(merged.windows["5h"].remaining_percent, 91);
  // The weekly anchor moved while the stored window was still live: held, and remembered.
  assert.equal(merged.windows["1week"].reset_at, "2026-06-10T02:04:00Z");
  assert.equal(merged.usage_summary.anchor_candidate["1week"], "2026-06-11T00:30:03Z");

  // The next report carrying the same anchor settles it.
  const confirming = sanitizeReport({
    ...JSON.parse(JSON.stringify(incoming)),
    reported_at: "2026-06-10T01:45:00Z",
  });
  const settled = mergeLatestReport(merged, confirming);
  assert.equal(settled.windows["1week"].reset_at, "2026-06-11T00:30:03Z");
  assert.equal(settled.windows["1week"].remaining_percent, 6);
});

test("the guard is keyed on who reported, not on reset-time arithmetic — tonight's real sequences", () => {
  const report = (o) => sanitizeReport({
    source: "codex", account_id: o.acct, email: o.acct, status: "ok", plan_name: "Pro",
    hostname: o.host, report_origin: o.origin, reported_at: o.at,
    windows: { "5h": null, "1week": { used_percent: o.used, remaining_percent: 100 - o.used, reset_at: o.reset } },
  });

  // ceshi@stardust.ai, 2026-09-08: a worker-only account taking a codex "Full reset". The old rule
  // refused this and froze the row on a window measured two days earlier.
  const ceshiBefore = report({acct:"ceshi@stardust.ai",host:"github-actions",origin:"worker",at:"2026-09-08T01:18:05Z",used:67,reset:"2026-09-13T15:39:24Z"});
  const ceshiAfter = report({acct:"ceshi@stardust.ai",host:"github-actions",origin:"worker",at:"2026-09-08T01:40:43Z",used:2,reset:"2026-09-15T01:21:52Z"});
  assert.equal(
    mergeLatestReport(ceshiBefore, ceshiAfter).windows["1week"].reset_at,
    "2026-09-15T01:21:52Z",
    "a worker re-anchors immediately — it probes an isolated CODEX_HOME on a clean runner",
  );

  // The same event on solutions@stardust.ai was accepted from a client and refused from the worker
  // seventeen minutes earlier. Same numbers, opposite outcomes, purely from report_origin.
  const solutionsBefore = report({acct:"solutions@stardust.ai",host:"github-actions",origin:"worker",at:"2026-09-07T17:07:26Z",used:97,reset:"2026-09-14T13:10:01Z"});
  const solutionsWorker = report({acct:"solutions@stardust.ai",host:"github-actions",origin:"worker",at:"2026-09-08T01:40:19Z",used:0,reset:"2026-09-15T01:40:21Z"});
  assert.equal(mergeLatestReport(solutionsBefore, solutionsWorker).windows["1week"].reset_at, "2026-09-15T01:40:21Z");

  // shawn's machine filed another meter's numbers under this account and moved the anchor EARLIER.
  // The old rule only tested forward jumps, so it accepted this — and then used it as the baseline
  // that refused every later correct report.
  const ghBefore = report({acct:"guanghuanhou@gmail.com",host:"MacBook-Air-10.local",origin:"client",at:"2026-09-07T03:32:50Z",used:95,reset:"2026-09-13T16:45:12Z"});
  const ghOutlier = report({acct:"guanghuanhou@gmail.com",host:"shawndeMacBook-Air.local",origin:"client",at:"2026-09-07T03:36:04Z",used:1,reset:"2026-09-09T06:19:40Z"});
  assert.equal(
    mergeLatestReport(ghBefore, ghOutlier).windows["1week"].reset_at,
    "2026-09-13T16:45:12Z",
    "a lone client outlier moves the anchor in neither direction",
  );

  // Two independent clients agreeing is a real re-anchor, and applies on the second one.
  const profBefore = report({acct:"professional@stardust.ai",host:"macdeMacBook-Air.local",origin:"client",at:"2026-09-07T23:00:00Z",used:53,reset:"2026-09-13T06:20:34Z"});
  const profFirst = report({acct:"professional@stardust.ai",host:"xingbo.local",origin:"client",at:"2026-09-08T01:38:53Z",used:0,reset:"2026-09-15T01:26:20Z"});
  const profSecond = report({acct:"professional@stardust.ai",host:"macdeMacBook-Air.local",origin:"client",at:"2026-09-08T01:39:55Z",used:0,reset:"2026-09-15T01:26:20Z"});
  const held = mergeLatestReport(profBefore, profFirst);
  assert.equal(held.windows["1week"].reset_at, "2026-09-13T06:20:34Z");
  assert.equal(mergeLatestReport(held, profSecond).windows["1week"].reset_at, "2026-09-15T01:26:20Z");
});

test("mergeLatestReport accepts newer zero client quota over stale positive quota", () => {
  const previous = sanitizeReport({
    source: "codex",
    hostname: "teammate-mac",
    reporter_name: "teammate@teammate-mac",
    reported_at: "2026-05-15T06:18:30Z",
    report_origin: "client",
    account_id: "pre-sales@stardust.ai",
    status: "ok",
    windows: {
      "5h": { used_percent: 77, remaining_percent: 23, reset_at: "2026-05-15T10:44:12Z" },
      "1week": { used_percent: 64, remaining_percent: 36, reset_at: "2026-05-20T02:46:31Z" },
    },
  });
  const incoming = sanitizeReport({
    source: "codex",
    hostname: "teammate-mac",
    reporter_name: "teammate@teammate-mac",
    reported_at: "2026-05-15T07:20:00Z",
    report_origin: "client",
    account_id: "pre-sales@stardust.ai",
    status: "ok",
    windows: {
      "5h": { used_percent: 100, remaining_percent: 0, reset_at: "2026-05-15T10:44:12Z" },
      "1week": { used_percent: 100, remaining_percent: 0, reset_at: "2026-05-20T02:46:31Z" },
    },
  });

  const merged = mergeLatestReport(previous, incoming);

  assert.equal(merged.reported_at, "2026-05-15T07:20:00Z");
  assert.equal(merged.windows_stale, false);
  assert.equal(merged.windows["5h"].remaining_percent, 0);
  assert.equal(merged.windows["1week"].remaining_percent, 0);
});

test("mergeLatestReport preserves old windows as stale on hard auth invalidation", () => {
  const previous = sanitizeReport({
    source: "codex",
    hostname: "gpu4",
    reporter_name: "derek@gpu4",
    reported_at: "2026-04-21T04:00:00Z",
    account_id: "acct-1",
    status: "ok",
    windows: {
      "5h": { used_percent: 25, remaining_percent: 75, reset_at: "2026-04-21T09:00:00Z" },
      "1week": { used_percent: 40, remaining_percent: 60, reset_at: "2026-04-27T09:00:00Z" },
    },
  });
  const incoming = sanitizeReport({
    source: "codex",
    hostname: "gpu4",
    reporter_name: "derek@gpu4",
    reported_at: "2026-04-21T04:15:00Z",
    account_id: "acct-1",
    status: "error",
    error: "auth invalidated (token_invalidated)",
    windows: { "5h": null, "1week": null },
  });

  const merged = mergeLatestReport(previous, incoming);

  assert.equal(merged.reported_at, "2026-04-21T04:15:00Z");
  assert.equal(merged.windows_stale, true);
  assert.equal(merged.windows["5h"].remaining_percent, 75);
  assert.equal(merged.windows["1week"].remaining_percent, 60);
  assert.equal(merged.error, "auth invalidated (token_invalidated)");
  assert.equal(merged.status, "error");

  const payload = statusPayload([merged], "2026-04-21T04:30:00Z");
  assert.equal(payload.items[0].availability.historical_snapshot.captured_at, "2026-04-21T04:00:00Z");
});

test("mergeLatestReport ignores invalidation from older auth refresh than current healthy report", () => {
  const previous = sanitizeReport({
    source: "codex",
    report_origin: "client",
    hostname: "stardust-GPU4",
    reporter_name: "derek@stardust-GPU4",
    reported_at: "2026-05-19T20:45:00Z",
    account_id: "derek@preseen.ai",
    auth_last_refresh: "2026-05-19T20:40:00Z",
    status: "ok",
    windows: {
      "5h": { used_percent: 10, remaining_percent: 90, reset_at: "2026-05-19T23:00:00Z" },
      "1week": { used_percent: 20, remaining_percent: 80, reset_at: "2026-05-23T23:00:00Z" },
    },
  });
  const incoming = sanitizeReport({
    source: "codex",
    report_origin: "client",
    hostname: "Dereks-MacBook-Air-13.local",
    reporter_name: "derek@Dereks-MacBook-Air-13.local",
    reported_at: "2026-05-19T20:49:00Z",
    account_id: "derek@preseen.ai",
    auth_last_refresh: "2026-05-19T08:23:42Z",
    status: "error",
    error: "auth invalidated (token_invalidated)",
    windows: { "5h": null, "1week": null },
  });

  const merged = mergeLatestReport(previous, incoming);

  assert.equal(merged.hostname, "stardust-GPU4");
  assert.equal(merged.reported_at, "2026-05-19T20:45:00Z");
  assert.equal(merged.status, "ok");
  assert.equal(merged.error, null);
  assert.equal(merged.windows["5h"].remaining_percent, 90);
  assert.equal(merged.windows["1week"].remaining_percent, 80);
});

test("mergeLatestReport accepts a central-refresh rejection even when the client's auth looks fresher", () => {
  // The worker reports the POOLED blob's auth_last_refresh. A client that keeps its own credential
  // fresh without re-uploading always looks newer, so the freshness guard discarded the one verdict
  // that actually presented the pooled refresh token to the provider — leaving a dead credential
  // marked ok and still served to borrowers. Observed on claude-qpt0311@uw.edu for a month.
  const previous = sanitizeReport({
    source: "claude",
    report_origin: "client",
    hostname: "someones-mac",
    reporter_name: "peitong.qi@someones-mac",
    reported_at: "2026-08-28T18:15:26Z",
    account_id: "claude-qpt0311@uw.edu",
    auth_last_refresh: "1787900000000",
    status: "ok",
    windows: {
      "5h": { used_percent: 10, remaining_percent: 90, reset_at: "2026-08-28T23:00:00Z" },
      "1week": { used_percent: 20, remaining_percent: 80, reset_at: "2026-09-02T23:00:00Z" },
    },
  });
  const incoming = sanitizeReport({
    source: "claude",
    report_origin: "worker",
    hostname: "worker",
    reporter_name: "worker",
    reported_at: "2026-08-28T18:20:00Z",
    account_id: "claude-qpt0311@uw.edu",
    auth_last_refresh: "1785000000000", // the month-old pooled blob — deliberately "older"
    status: "error",
    error: "refresh_token_rejected",
    windows: { "5h": null, "1week": null },
    usage_summary: { central_refresh: { attempted: true, ok: false, auth_rejected: true, status: 400 } },
  });

  const merged = mergeLatestReport(previous, incoming);

  assert.equal(merged.status, "error");
  assert.equal(merged.error, "refresh_token_rejected");
  // the client's quota is still carried forward, just marked stale
  assert.equal(merged.windows["5h"].remaining_percent, 90);
  assert.equal(merged.windows_stale, true);
});

// Uses claude's ms-epoch auth_last_refresh on purpose: Date.parse returns NaN for it, so before the
// numeric branch in reportAuthRefreshMs this guard could never fire for claude and this test failed.
test("mergeLatestReport still ignores a stale CLIENT invalidation with no central-refresh evidence (ms-epoch auth_last_refresh)", () => {
  const previous = sanitizeReport({
    source: "claude",
    report_origin: "client",
    reporter_name: "a",
    hostname: "a",
    reported_at: "2026-08-28T18:15:00Z",
    account_id: "claude-x@example.com",
    auth_last_refresh: "1787900000000",
    status: "ok",
    windows: {
      "5h": { used_percent: 10, remaining_percent: 90, reset_at: "2026-08-28T23:00:00Z" },
      "1week": { used_percent: 20, remaining_percent: 80, reset_at: "2026-09-02T23:00:00Z" },
    },
  });
  const incoming = sanitizeReport({
    source: "claude",
    report_origin: "client",
    reporter_name: "b",
    hostname: "b",
    reported_at: "2026-08-28T18:20:00Z",
    account_id: "claude-x@example.com",
    auth_last_refresh: "1785000000000",
    status: "error",
    error: "claude auth invalid (authentication_error)",
    windows: { "5h": null, "1week": null },
  });

  assert.equal(mergeLatestReport(previous, incoming).status, "ok");
});

const CENTRAL_REJECTION = {
  source: "claude",
  report_origin: "worker",
  hostname: "worker",
  reporter_name: "worker",
  reported_at: "2026-08-28T18:20:00Z",
  account_id: "claude-qpt0311@uw.edu",
  auth_last_refresh: "1785000000000",
  status: "error",
  error: "refresh_token_rejected",
  windows: { "5h": null, "1week": null },
  usage_summary: { central_refresh: { attempted: true, ok: false, auth_rejected: true, status: 400 } },
};

const HEALTHY_CLIENT = {
  source: "claude",
  report_origin: "client",
  hostname: "someones-mac",
  reporter_name: "peitong.qi@someones-mac",
  reported_at: "2026-08-28T18:25:00Z",
  account_id: "claude-qpt0311@uw.edu",
  auth_last_refresh: "1787900000000",
  status: "ok",
  windows: {
    "5h": { used_percent: 10, remaining_percent: 90, reset_at: "2026-08-28T23:00:00Z" },
    "1week": { used_percent: 20, remaining_percent: 80, reset_at: "2026-09-02T23:00:00Z" },
  },
};

// The refresh-token verdict and the access-token status are separate facts. A central-refresh rejection
// is sticky as a VERDICT -- read back through refreshValidityFromReport -- but the row's status/error
// follow whatever the last use of the access token said. That is what lets an account whose RT is dead
// but whose access token still works show up as usable, on a deadline, instead of as a corpse.
test("a client's healthy probe moves the row's status but cannot clear the standing refresh verdict", () => {
  const merged = mergeLatestReport(sanitizeReport(CENTRAL_REJECTION), sanitizeReport(HEALTHY_CLIENT));

  assert.equal(merged.status, "ok", "the access token demonstrably worked");
  assert.equal(merged.error, null);
  assert.equal(merged.reported_at, "2026-08-28T18:25:00Z");
  assert.equal(merged.windows["5h"].remaining_percent, 90);
  // ...but the pooled refresh token is still dead, and the evidence says so
  assert.equal(merged.usage_summary.central_refresh.auth_rejected, true);
  assert.equal(refreshValidityFromReport(merged), "rejected");
});

test("the refresh verdict survives an unrelated report in between — the regression that put a month-dead credential back in rotation", () => {
  // The rule used to read the marker off `previous`, so it only held while consecutive reports
  // carried it. One report that neither rejects nor clears erased the evidence, and the next
  // client "ok" sailed through. claude-qpt0311@uw.edu came back clean on 2026-08-31 with a pooled
  // access token 782 hours expired, re-entering rotation and resetting its owner's clock.
  const neutral = sanitizeReport({
    ...HEALTHY_CLIENT,
    report_origin: "worker",
    reported_at: "2026-08-28T18:22:00Z",
    status: "error",
    error: "probe skipped",
    windows: { "5h": null, "1week": null },
    usage_summary: { skipped_cloud_probe: true },        // neither rejection nor clearance
  });

  const afterNeutral = mergeLatestReport(sanitizeReport(CENTRAL_REJECTION), neutral);
  assert.equal(afterNeutral.usage_summary.central_refresh.auth_rejected, true);
  assert.equal(refreshValidityFromReport(afterNeutral), "rejected");

  const afterClient = mergeLatestReport(sanitizeReport(afterNeutral), sanitizeReport(HEALTHY_CLIENT));
  assert.equal(afterClient.status, "ok");
  assert.equal(afterClient.usage_summary.central_refresh.auth_rejected, true);
  assert.equal(refreshValidityFromReport(afterClient), "rejected", "three reports on, the verdict still stands");
});

test("the sticky verdict still yields to real proof about the pooled blob", () => {
  let cur = sanitizeReport(CENTRAL_REJECTION);
  for (let i = 0; i < 3; i += 1) {
    cur = sanitizeReport(mergeLatestReport(cur, sanitizeReport({ ...HEALTHY_CLIENT, reported_at: `2026-08-28T18:3${i}:00Z` })));
  }
  assert.equal(refreshValidityFromReport(cur), "rejected");

  const upload = sanitizeReport({
    ...HEALTHY_CLIENT,
    usage_summary: { token_refresh: { status: "refreshed", source: "upload" } },
  });
  const lifted = mergeLatestReport(cur, upload);
  assert.equal(lifted.status, "ok");
  assert.equal(refreshValidityFromReport(lifted), "confirmed");
});

test("a verified upload clears a standing central-refresh rejection", () => {
  const upload = sanitizeReport({
    ...HEALTHY_CLIENT,
    usage_summary: { token_refresh: { status: "refreshed", source: "upload" } },
  });
  const merged = mergeLatestReport(sanitizeReport(CENTRAL_REJECTION), upload);
  assert.equal(merged.status, "ok");
  assert.equal(merged.error, null);
  assert.equal(refreshValidityFromReport(merged), "confirmed");
});

test("a successful central refresh clears a standing central-refresh rejection", () => {
  const recovered = sanitizeReport({
    ...HEALTHY_CLIENT,
    report_origin: "worker",
    usage_summary: { central_refresh: { attempted: true, ok: true } },
  });
  const merged = mergeLatestReport(sanitizeReport(CENTRAL_REJECTION), recovered);
  assert.equal(merged.status, "ok");
  assert.equal(refreshValidityFromReport(merged), "confirmed");
});

test("another error on top of a standing rejection is reported as itself, with the verdict intact", () => {
  // Two independent facts, two fields: the access-token probe failed for its own reason, and the
  // refresh token is still dead. Neither hides the other.
  const worse = sanitizeReport({
    ...HEALTHY_CLIENT,
    status: "error",
    error: "claude auth email unavailable",
    windows: { "5h": null, "1week": null },
  });
  const merged = mergeLatestReport(sanitizeReport(CENTRAL_REJECTION), worse);
  assert.equal(merged.status, "error");
  assert.equal(merged.error, "claude auth email unavailable");
  assert.equal(refreshValidityFromReport(merged), "rejected");
});

test("mergeLatestReport keeps good client codex quota when a newer worker soft-fails", () => {
  const previous = sanitizeReport({
    source: "codex",
    report_origin: "client",
    hostname: "gpu4",
    reporter_name: "derek@gpu4",
    reported_at: "2026-04-21T04:10:00Z",
    account_id: "acct-1",
    status: "ok",
    windows: {
      "5h": { used_percent: 20, remaining_percent: 80, reset_at: "2026-04-21T09:00:00Z" },
      "1week": { used_percent: 35, remaining_percent: 65, reset_at: "2026-04-27T09:00:00Z" },
    },
  });
  const incoming = sanitizeReport({
    source: "codex",
    report_origin: "worker",
    hostname: "github-actions",
    reporter_name: "actions@github-actions",
    reported_at: "2026-04-21T04:15:00Z",
    account_id: "acct-1",
    status: "error",
    error: "token_count event was present but missing quota details",
    windows: { "5h": null, "1week": null },
    usage_summary: { probe_source: "github_actions_worker" },
  });

  const merged = mergeLatestReport(previous, incoming);

  assert.equal(merged.report_origin, "client");
  assert.equal(merged.reported_at, "2026-04-21T04:10:00Z");
  assert.equal(merged.status, "ok");
  assert.equal(merged.error, null);
  assert.equal(merged.windows["5h"].remaining_percent, 80);
  assert.equal(merged.windows["1week"].remaining_percent, 65);
});

test("mergeLatestReport accepts partial worker quota after old client windows expire", () => {
  const previous = sanitizeReport({
    source: "codex",
    report_origin: "client",
    hostname: "MacBook-Air-10.local",
    reporter_name: "derek@MacBook-Air-10.local",
    reported_at: "2026-07-27T17:08:19Z",
    account_id: "leizhang0121@gmail.com",
    status: "ok",
    windows: {
      "5h": { used_percent: 100, remaining_percent: 0, reset_at: "2026-07-28T17:02:00Z" },
      "1week": { used_percent: 100, remaining_percent: 0, reset_at: "2026-07-28T17:02:00Z" },
    },
  });
  const incoming = sanitizeReport({
    source: "codex",
    report_origin: "worker",
    hostname: "github-actions",
    reporter_name: "actions@runner",
    reported_at: "2026-08-06T15:39:51Z",
    account_id: "leizhang0121@gmail.com",
    status: "ok",
    auth_last_refresh: "2026-08-06T13:20:08.771142Z",
    windows: {
      "5h": null,
      "1week": { used_percent: 44, remaining_percent: 56, reset_at: "2026-08-08T14:01:34Z" },
    },
  });

  const merged = mergeLatestReport(previous, incoming);

  assert.equal(merged.report_origin, "worker");
  assert.equal(merged.reported_at, "2026-08-06T15:39:51Z");
  assert.equal(merged.windows_stale, false);
  assert.equal(merged.windows["5h"].remaining_percent, 0);
  assert.equal(merged.windows["1week"].remaining_percent, 56);
  assert.equal(merged.windows["1week"].reset_at, "2026-08-08T14:01:34Z");
});

test("statusPayload hides codex legacy 5H while showing fresh weekly quota", () => {
  const payload = statusPayload([
    {
      source: "codex",
      status: "ok",
      error: null,
      windows_stale: true,
      account_id: "leizhang0121@gmail.com",
      reported_at: "2026-08-06T15:55:05Z",
      windows: {
        "5h": { used_percent: 100, remaining_percent: 0, reset_at: "2026-07-28T17:02:00Z" },
        "1week": { used_percent: 46, remaining_percent: 54, reset_at: "2026-08-08T14:01:34Z" },
      },
    },
  ], "2026-08-06T15:59:15Z");

  assert.equal(payload.items[0].windows_stale, true);
  assert.equal(payload.items[0].display_windows_stale, false);
  // the carried-forward 5h is shown as the expired evidence it is, not hidden
  assert.equal(payload.items[0].display_windows["5h"].remaining_percent, 0);
  assert.equal(payload.items[0].display_windows["5h"].reset_unavailable_reason, "quota_window_expired");
  assert.equal(payload.items[0].display_windows["1week"].remaining_percent, 54);
  assert.equal(payload.items[0].display_windows["1week"].reset_unavailable_reason, null);
});

test("statusPayload keeps last invalidated quota window before reset and marks it stale", () => {
  const payload = statusPayload([
    {
      source: "codex",
      status: "error",
      error: "auth invalidated (token_invalidated)",
      windows_stale: true,
      account_id: "acct-1",
      reported_at: "2026-04-21T04:15:00Z",
      windows: {
        "5h": { used_percent: 25, remaining_percent: 75, reset_at: "2026-04-21T09:00:00Z" },
        "1week": { used_percent: 40, remaining_percent: 60, reset_at: "2026-04-27T09:00:00Z" },
      },
    },
  ], "2026-04-21T05:00:00Z");

  assert.equal(payload.items[0].display_windows["5h"].invalidated_stale, true);
  assert.equal(payload.items[0].display_windows_stale, true);
  assert.equal(payload.items[0].display_windows["1week"].invalidated_stale, true);
  assert.equal(payload.items[0].display_windows["1week"].inferred_ready, false);
});

test("statusPayload marks preserved invalidated windows gray even when windows_stale is false", () => {
  const payload = statusPayload([
    {
      source: "codex",
      status: "error",
      error: "auth invalidated (token_invalidated)",
      windows_stale: false,
      account_id: "acct-1",
      reported_at: "2026-04-21T05:15:00Z",
      windows: {
        "5h": { used_percent: 60, remaining_percent: 40, reset_at: "2026-04-21T09:00:00Z" },
        "1week": { used_percent: 20, remaining_percent: 80, reset_at: "2026-04-27T09:00:00Z" },
      },
    },
  ], "2026-04-21T06:00:00Z");

  assert.equal(payload.items[0].display_windows["5h"].invalidated_stale, true);
  assert.equal(payload.items[0].display_windows["1week"].invalidated_stale, true);
  assert.equal(payload.items[0].display_windows["1week"].inferred_ready, false);
});

test("statusPayload does not infer ready quota after reset for invalidated auth", () => {
  const payload = statusPayload([
    {
      source: "claude",
      status: "error",
      error: "auth invalidated (token_invalidated)",
      windows_stale: true,
      account_id: "acct-1",
      reported_at: "2026-04-21T10:15:00Z",
      windows: {
        "5h": { used_percent: 100, remaining_percent: 0, reset_at: "2026-04-21T10:00:00Z" },
        "1week": { used_percent: 40, remaining_percent: 60, reset_at: "2026-04-27T09:00:00Z" },
      },
    },
  ], "2026-04-21T10:30:00Z");

  assert.equal(payload.items[0].display_windows["5h"].remaining_percent, 0);
  assert.equal(payload.items[0].display_windows["5h"].used_percent, 100);
  assert.equal(payload.items[0].display_windows["5h"].inferred_ready, false);
  assert.equal(payload.items[0].display_windows["5h"].reset_unavailable_reason, "auth_invalidated");
});

test("statusPayload does not infer weekly ready quota after reset for invalidated auth", () => {
  const payload = statusPayload([
    {
      source: "codex",
      status: "error",
      error: "auth invalidated (token_invalidated)",
      windows_stale: true,
      account_id: "acct-1",
      reported_at: "2026-04-28T10:15:00Z",
      windows: {
        "5h": { used_percent: 20, remaining_percent: 80, reset_at: "2026-04-28T15:00:00Z" },
        "1week": { used_percent: 100, remaining_percent: 0, reset_at: "2026-04-28T10:00:00Z" },
      },
    },
  ], "2026-04-28T10:30:00Z");

  assert.equal(payload.items[0].display_windows["5h"].reset_unavailable_reason, "auth_invalidated");
  assert.equal(payload.items[0].display_windows["1week"].remaining_percent, 0);
  assert.equal(payload.items[0].display_windows["1week"].used_percent, 100);
  assert.equal(payload.items[0].display_windows["1week"].inferred_ready, false);
  assert.equal(payload.items[0].display_windows["1week"].reset_unavailable_reason, "auth_invalidated");
});

test("statusPayload classifies missing reset time on invalidated stale windows", () => {
  const payload = statusPayload([
    {
      source: "codex",
      status: "error",
      error: "auth invalidated (token_invalidated)",
      account_id: "acct-1",
      reported_at: "2026-04-21T10:15:00Z",
      windows: {
        "5h": { used_percent: 100, remaining_percent: 0, reset_at: null },
        "1week": { used_percent: 100, remaining_percent: 0, reset_at: null },
      },
    },
  ], "2026-04-21T10:30:00Z");

  assert.equal(payload.items[0].display_windows["5h"].reset_unavailable_reason, "auth_invalidated");
  assert.equal(payload.items[0].display_windows["1week"].reset_unavailable_reason, "auth_invalidated");
});

test("statusPayload classifies missing reset time as probe failure for non-invalidated windows", () => {
  const payload = statusPayload([
    {
      source: "claude",
      status: "ok",
      account_id: "acct-1",
      reported_at: "2026-04-21T10:15:00Z",
      windows: {
        "5h": { used_percent: 100, remaining_percent: 0, reset_at: null },
        "1week": { used_percent: 100, remaining_percent: 0, reset_at: null },
      },
    },
  ], "2026-04-21T10:30:00Z");

  assert.equal(payload.items[0].display_windows["5h"].reset_unavailable_reason, "probe_missing_reset");
  assert.equal(payload.items[0].display_windows["1week"].reset_unavailable_reason, "probe_missing_reset");
});

test("statusPayload treats an unconsumed window as full quota, not a missing reset", () => {
  const payload = statusPayload([
    {
      source: "claude",
      status: "ok",
      account_id: "acct-fresh",
      reported_at: "2026-04-21T10:15:00Z",
      windows: {
        // Nothing used yet, so the provider has not started the clock and reports no reset time.
        "5h": { used_percent: 0, remaining_percent: 100, reset_at: null },
        "1week": { used_percent: 0, remaining_percent: 100, reset_at: null },
      },
    },
  ], "2026-04-21T10:30:00Z");

  assert.equal(payload.items[0].display_windows["5h"].reset_unavailable_reason, null);
  assert.equal(payload.items[0].display_windows["1week"].reset_unavailable_reason, null);
});

test("statusPayload marks expired auth and hides stale error quota windows", () => {
  const payload = statusPayload([
    {
      source: "claude",
      status: "error",
      error: "claude probe reached ui but no statusline snapshot was produced",
      account_id: "claude-a@example.com",
      auth_expires_at: "2026-04-21T09:00:00Z",
      reported_at: "2026-04-21T10:15:00Z",
      windows: {
        "5h": { used_percent: 0, remaining_percent: 100, reset_at: "2026-04-21T10:00:00Z" },
        "1week": { used_percent: 0, remaining_percent: 100, reset_at: "2026-04-20T10:00:00Z" },
      },
    },
  ], "2026-04-21T10:30:00Z");

  assert.equal(payload.items[0].auth_expired, true);
  assert.equal(payload.items[0].auth_expires_in_seconds, -5400);
  assert.equal(payload.items[0].display_windows["5h"].reset_unavailable_reason, "auth_token_expired");
  assert.equal(payload.items[0].display_windows["1week"].reset_unavailable_reason, "auth_token_expired");
});

test("statusPayload does not expire quota when a successful probe is newer than auth expiry metadata", () => {
  const payload = statusPayload([
    {
      source: "codex",
      status: "ok",
      error: null,
      account_id: "codex-a@example.com",
      auth_expires_at: "2026-04-21T09:00:00Z",
      reported_at: "2026-04-21T10:15:00Z",
      windows: {
        "5h": null,
        "1week": { used_percent: 3, remaining_percent: 97, reset_at: "2026-04-28T10:00:00Z" },
      },
    },
  ], "2026-04-21T10:30:00Z");

  assert.equal(payload.items[0].auth_expired, false);
  assert.equal(payload.items[0].auth_expires_in_seconds, null);
  assert.equal(payload.items[0].auth_expiry_metadata_stale, true);
  assert.equal(payload.items[0].display_windows["1week"].reset_unavailable_reason, null);
  assert.equal(payload.items[0].display_windows["1week"].remaining_percent, 97);
});

test("statusPayload marks past reset windows unavailable for non-auth error probes", () => {
  const payload = statusPayload([
    {
      source: "claude",
      status: "error",
      error: "claude probe reached ui but no statusline snapshot was produced",
      account_id: "claude-a@example.com",
      auth_expires_at: "2026-04-21T12:00:00Z",
      reported_at: "2026-04-21T10:15:00Z",
      windows: {
        "5h": { used_percent: 0, remaining_percent: 100, reset_at: "2026-04-21T10:00:00Z" },
        "1week": { used_percent: 20, remaining_percent: 80, reset_at: "2026-04-28T10:00:00Z" },
      },
    },
  ], "2026-04-21T10:30:00Z");

  assert.equal(payload.items[0].auth_expired, false);
  assert.equal(payload.items[0].display_windows["5h"].reset_unavailable_reason, "stale_error_probe");
  assert.equal(payload.items[0].display_windows["1week"].reset_unavailable_reason, null);
});

test("statusPayload marks past reset windows expired for stale ok snapshots", () => {
  const payload = statusPayload([
    {
      source: "codex",
      status: "ok",
      error: null,
      windows_stale: true,
      account_id: "leizhang0121@gmail.com",
      reported_at: "2026-07-27T17:08:19Z",
      windows: {
        "5h": { used_percent: 100, remaining_percent: 0, reset_at: "2026-07-28T17:02:00Z" },
        "1week": { used_percent: 100, remaining_percent: 0, reset_at: "2026-07-28T17:02:00Z" },
      },
    },
  ], "2026-08-06T15:30:00Z");

  assert.equal(payload.items[0].display_windows["5h"].reset_unavailable_reason, "quota_window_expired");
  assert.equal(payload.items[0].display_windows["1week"].reset_unavailable_reason, "quota_window_expired");
});

test("authPoolStatusPayload only includes cloud auth pool entries", () => {
  const payload = authPoolStatusPayload(
    [
      {
        source: "codex",
        account_id: "acct-1",
        email: "a@example.com",
        plan_name: "Pro",
        digest: "digest-1",
        auth_last_refresh: "2026-04-22T09:00:00Z",
        uploader_email: "derek@stardust.ai",
        reporter_name: "derek@gpu4",
        hostname: "gpu4",
        uploaded_at: "2026-04-22T10:00:00Z",
      },
    ],
    [
      {
        source: "codex",
        account_id: "acct-1",
        hostname: "quota-host",
        reporter_name: "quota-reporter@quota-host",
        report_origin: "client",
        status: "ok",
        reported_at: "2026-04-22T10:30:00Z",
        windows: {
          "5h": { remaining_percent: 80, reset_at: "2026-04-22T15:00:00Z" },
          "1week": { remaining_percent: 60, reset_at: "2026-04-28T15:00:00Z" },
        },
      },
      {
        source: "claude",
        account_id: "claude-x",
        status: "ok",
        reported_at: "2026-04-22T10:40:00Z",
      },
    ],
    "2026-04-22T11:00:00Z"
  );

  assert.equal(payload.auth_pool_count, 1);
  assert.equal(payload.orphaned_count, 0);
  assert.equal(payload.report_count, 1);
  // First item is the entry-backed report
  const entryItem = payload.items.find((item) => item.account_id === "acct-1");
  assert.equal(entryItem.email, "a@example.com");
  assert.equal(entryItem.uploader_email, "derek@stardust.ai");
  assert.equal(entryItem.hostname, "gpu4");
  assert.equal(entryItem.reporter_name, "derek@gpu4");
  assert.equal(entryItem.report_origin, "client");
  assert.equal(entryItem.windows["5h"].remaining_percent, 80);
  assert.equal(entryItem.display_windows["5h"].remaining_percent, 80);
  assert.equal(entryItem.display_windows["1week"].remaining_percent, 60);
  assert.equal(entryItem.digest, "digest-1");
  // Orphaned reports do not represent stored auth entries and stay out of both active and archived tables.
  assert.equal(payload.archived_invalidated_count, 0);
  assert.equal(payload.archived_invalidated_items.length, 0);
});

test("authPoolStatusPayload exposes token, quota, and refresh state independently", () => {
  const payload = authPoolStatusPayload(
    [
      {
        source: "claude",
        account_id: "claude-a@example.com",
        email: "a@example.com",
        plan_name: "Max",
        digest: "digest-1",
        auth_last_refresh: "1776668828033",
        auth_expires_at: "2026-04-21T18:00:00Z",
        uploader_email: "derek@stardust.ai",
        reporter_name: "derek@mac",
        hostname: "mac",
        uploaded_at: "2026-04-21T09:00:00Z",
      },
    ],
    [
      sanitizeReport({
        source: "claude",
        account_id: "claude-a@example.com",
        status: "error",
        error: "refresh_token_rejected",
        reported_at: "2026-04-21T10:00:00Z",
        windows: { "5h": null, "1week": null },
      }),
    ],
    "2026-04-21T10:30:00Z"
  );

  // A rejected refresh token with no usable access token is unavailable, so the row is listed
  // under Invalidated Accounts rather than counted as an active pool entry.
  assert.equal(payload.items.length, 0);
  assert.equal(payload.archived_invalidated_items.length, 1);
  const invalidated = payload.archived_invalidated_items[0];
  assert.equal(invalidated.token_state.status, "uploaded");
  assert.equal(invalidated.token_state.uploaded_at, "2026-04-21T09:00:00Z");
  assert.equal(invalidated.quota_snapshot_state.status, "unavailable");
  assert.equal(invalidated.refresh_validity.status, "rejected");
  assert.equal(invalidated.availability.reason, "refresh_token_rejected");
});

test("authPoolStatusPayload carries only the safe refresh-token capability marker into availability", () => {
  const generatedAt = "2026-08-08T08:00:00Z";
  const baseEntry = {
    source: "codex", account_id: "acct", email: "member@stardust.ai", plan_name: "Plus",
    uploaded_at: "2026-08-08T07:00:00Z", auth_expires_at: "2026-08-08T07:30:00Z",
  };
  const baseReport = {
    source: "codex", account_id: "acct", reported_at: "2026-08-08T07:20:00Z", status: "ok",
    windows: { "5h": null, "1week": { remaining_percent: 80, reset_at: "2026-08-15T00:00:00Z" } },
  };
  const atOnly = authPoolStatusPayload([{ ...baseEntry, has_refresh_token: false }], [baseReport], generatedAt);
  const recoverable = authPoolStatusPayload([{ ...baseEntry, has_refresh_token: true }], [baseReport], generatedAt);

  // AT-only with the access token gone is unavailable -- and unavailable is listed, not active.
  assert.equal(atOnly.items.length, 0);
  assert.equal(atOnly.archived_invalidated_items[0].availability.state, "unavailable");
  assert.equal(recoverable.items[0].availability.state, "quota_unknown");
  assert.equal(recoverable.items[0].has_refresh_token, true);
  assert.equal("refresh_token" in recoverable.items[0], false);
});

test("authPoolStatusPayload hides legacy empty session when account has session entries", () => {
  const payload = authPoolStatusPayload(
    [
      {
        source: "claude",
        account_id: "claude-a@example.com",
        session_id: "session-a",
        email: "a@example.com",
        plan_name: "Max",
        digest: "digest-session",
        auth_last_refresh: "2026-06-01T10:00:00Z",
        uploader_email: "derek@stardust.ai",
        reporter_name: "derek@mac",
        hostname: "mac",
        uploaded_at: "2026-06-01T10:00:00Z",
      },
      {
        source: "claude",
        account_id: "claude-a@example.com",
        session_id: "",
        email: "a@example.com",
        plan_name: "Max",
        digest: "digest-legacy",
        auth_last_refresh: "2026-06-01T09:00:00Z",
        uploader_email: "derek@stardust.ai",
        reporter_name: "legacy@mac",
        hostname: "legacy",
        uploaded_at: "2026-06-01T09:00:00Z",
      },
    ],
    [
      {
        source: "claude",
        account_id: "claude-a@example.com",
        status: "ok",
        reported_at: "2026-06-01T10:05:00Z",
        windows: {
          "5h": { remaining_percent: 90, reset_at: "2026-06-01T15:00:00Z" },
          "1week": { remaining_percent: 80, reset_at: "2026-06-08T10:00:00Z" },
        },
      },
    ],
    "2026-06-01T10:10:00Z"
  );

  assert.equal(payload.auth_pool_count, 1);
  assert.equal(payload.items.length, 1);
  assert.equal(payload.items[0].session_id, "session-a");
  assert.equal(payload.items[0].digest, "digest-session");
});

test("authPoolStatusPayload shows the latest auth once when one account has multiple sessions", () => {
  const payload = authPoolStatusPayload(
    [
      {
        source: "codex",
        account_id: "derek@preseen.ai",
        session_id: "older-session",
        email: "derek@preseen.ai",
        plan_name: "Pro",
        digest: "older-digest",
        auth_last_refresh: "2026-06-03T22:34:17Z",
        uploader_email: "derek@stardust.ai",
        reporter_name: "stardust@gpu4",
        hostname: "gpu4",
        uploaded_at: "2026-06-05T04:15:19Z",
      },
      {
        source: "codex",
        account_id: "derek@preseen.ai",
        session_id: "latest-session",
        email: "derek@preseen.ai",
        plan_name: "Pro",
        digest: "latest-digest",
        auth_last_refresh: "2026-06-07T19:25:12Z",
        uploader_email: "derek@stardust.ai",
        reporter_name: "derek@mac",
        hostname: "mac",
        uploaded_at: "2026-06-07T19:28:40Z",
      },
    ],
    [
      {
        source: "codex",
        account_id: "derek@preseen.ai",
        status: "ok",
        reported_at: "2026-06-09T00:17:51Z",
        windows: {
          "5h": { remaining_percent: 80, reset_at: "2026-06-09T05:00:00Z" },
          "1week": { remaining_percent: 60, reset_at: "2026-06-15T05:00:00Z" },
        },
      },
    ],
    "2026-06-09T00:30:00Z"
  );

  assert.equal(payload.auth_pool_count, 1);
  assert.equal(payload.items.length, 1);
  assert.equal(payload.items[0].session_id, "latest-session");
  assert.equal(payload.items[0].digest, "latest-digest");
  assert.equal(payload.items[0].reporter_name, "derek@mac");
});

test("authPoolStatusPayload lists every hard-invalidated auth immediately, however recently it died", () => {
  const payload = authPoolStatusPayload(
    [
      {
        source: "codex",
        account_id: "old-invalid",
        email: "old@example.com",
        plan_name: "Team",
        digest: "digest-1",
        auth_last_refresh: "2026-04-20T09:00:00Z",
        uploader_email: "derek@stardust.ai",
        reporter_name: "derek@gpu4",
        hostname: "gpu4",
        uploaded_at: "2026-04-20T10:00:00Z",
      },
      {
        source: "codex",
        account_id: "fresh-invalid",
        email: "fresh@example.com",
        plan_name: "Team",
        digest: "digest-2",
        auth_last_refresh: "2026-04-22T09:00:00Z",
        uploader_email: "derek@stardust.ai",
        reporter_name: "derek@gpu4",
        hostname: "gpu4",
        uploaded_at: "2026-04-22T10:00:00Z",
      },
    ],
    [
      sanitizeReport({
        source: "codex",
        hostname: "gpu4",
        reporter_name: "derek@gpu4",
        reported_at: "2026-04-20T12:00:00Z",
        account_id: "old-invalid",
        status: "error",
        error: "auth invalidated (token_invalidated)",
        windows: { "5h": null, "1week": null },
      }),
      sanitizeReport({
        source: "codex",
        hostname: "gpu4",
        reporter_name: "derek@gpu4",
        reported_at: "2026-04-22T12:00:02Z",
        account_id: "fresh-invalid",
        status: "error",
        error: "auth invalidated (token_invalidated)",
        windows: { "5h": null, "1week": null },
      }),
    ],
    "2026-04-24T12:00:01Z",
    [
      {
        source: "codex",
        account_id: "old-invalid",
        first_invalidated_at: "2026-04-20T12:00:00Z",
        last_notified_at: "2026-04-22T12:00:00Z",
        last_error: "auth invalidated (token_invalidated)",
      },
      {
        source: "codex",
        account_id: "fresh-invalid",
        first_invalidated_at: "2026-04-23T12:00:02Z",
        last_notified_at: null,
        last_error: "auth invalidated (token_invalidated)",
      },
    ]
  );

  // Both are unavailable -- one for four days, one for a day -- and both are listed. There is no
  // grace period: an account nobody can use is not an active pool entry at any age.
  assert.equal(payload.auth_pool_count, 0);
  assert.equal(payload.report_count, 0);
  assert.equal(payload.items.length, 0);
  assert.equal(payload.archived_invalidated_count, 2);
  const listed = payload.archived_invalidated_items
    .map((item) => [item.account_id, item.first_invalidated_at])
    .sort();
  assert.deepEqual(listed, [
    ["fresh-invalid", "2026-04-23T12:00:02Z"],
    ["old-invalid", "2026-04-20T12:00:00Z"],
  ]);
});

test("authPoolStatusPayload archives old invalidations even when latest probe is fresh", () => {
  const payload = authPoolStatusPayload(
    [
      {
        source: "codex",
        account_id: "old-invalid-fresh-probe",
        email: "old@example.com",
        plan_name: "Team",
        digest: "digest-1",
        auth_last_refresh: "2026-04-20T09:00:00Z",
        uploader_email: "derek@stardust.ai",
        reporter_name: "derek@gpu4",
        hostname: "gpu4",
        uploaded_at: "2026-04-20T10:00:00Z",
      },
    ],
    [
      sanitizeReport({
        source: "codex",
        hostname: "github-actions",
        reporter_name: "actions@github-actions",
        reported_at: "2026-04-24T11:55:00Z",
        account_id: "old-invalid-fresh-probe",
        status: "error",
        error: "auth invalidated (token_invalidated)",
        windows: { "5h": null, "1week": null },
      }),
    ],
    "2026-04-24T12:00:01Z",
    [
      {
        source: "codex",
        account_id: "old-invalid-fresh-probe",
        first_invalidated_at: "2026-04-20T12:00:00Z",
        last_notified_at: null,
        last_error: "auth invalidated (token_invalidated)",
      },
    ]
  );

  assert.equal(payload.items.length, 0);
  assert.equal(payload.archived_invalidated_items.length, 1);
  assert.equal(payload.archived_invalidated_items[0].account_id, "old-invalid-fresh-probe");
  assert.equal(payload.archived_invalidated_items[0].uploader_email, "derek@stardust.ai");
  assert.equal(payload.archived_invalidated_items[0].reporter_name, "derek@gpu4");
  assert.equal(payload.archived_invalidated_items[0].hostname, "gpu4");
});

test("authPoolStatusPayload archives old invalidated state even when latest report is still ok", () => {
  const payload = authPoolStatusPayload(
    [
      {
        source: "claude",
        account_id: "claude-old-invalid",
        email: "old@example.com",
        plan_name: "Max",
        digest: "digest-1",
        auth_last_refresh: "1779967209619",
        uploader_email: "derek@stardust.ai",
        reporter_name: "derek@gpu4",
        hostname: "gpu4",
        uploaded_at: "2026-04-20T10:00:00Z",
      },
    ],
    [
      sanitizeReport({
        source: "claude",
        hostname: "derek@gpu4",
        reporter_name: "derek@gpu4",
        reported_at: "2026-04-20T11:00:00Z",
        account_id: "claude-old-invalid",
        email: "old@example.com",
        plan_name: "Max",
        status: "ok",
        windows: {
          "5h": { remaining_percent: 90, reset_at: "2026-04-20T16:00:00Z" },
          "1week": { remaining_percent: 80, reset_at: "2026-04-27T11:00:00Z" },
        },
      }),
    ],
    "2026-04-24T12:00:01Z",
    [
      {
        source: "claude",
        account_id: "claude-old-invalid",
        first_invalidated_at: "2026-04-20T12:00:00Z",
        last_notified_at: null,
        last_error: "claude auth invalid (authentication_error)",
      },
    ]
  );

  assert.equal(payload.items.length, 0);
  assert.equal(payload.archived_invalidated_items.length, 1);
  assert.equal(payload.archived_invalidated_items[0].source, "claude");
  assert.equal(payload.archived_invalidated_items[0].account_id, "claude-old-invalid");
  assert.equal(payload.archived_invalidated_items[0].first_invalidated_at, "2026-04-20T12:00:00Z");
});

test("sanitizeReport normalizes exhausted_until and defaults it to null", () => {
  const withField = sanitizeReport({
    source: "codex",
    account_id: "acct-1",
    reported_at: "2026-09-03T21:45:21Z",
    status: "ok",
    exhausted_until: "2026-09-07T05:26:08Z",
    windows: { "5h": null, "1week": null },
  });
  assert.equal(withField.exhausted_until, "2026-09-07T05:26:08.000Z");

  const without = sanitizeReport({
    source: "codex",
    account_id: "acct-1",
    reported_at: "2026-09-03T21:45:21Z",
    status: "ok",
    windows: { "5h": null, "1week": null },
  });
  assert.equal(without.exhausted_until, null);

  const garbage = sanitizeReport({
    source: "codex",
    account_id: "acct-1",
    reported_at: "2026-09-03T21:45:21Z",
    status: "ok",
    exhausted_until: "not-a-time",
    windows: { "5h": null, "1week": null },
  });
  assert.equal(garbage.exhausted_until, null);

  const numeric = sanitizeReport({
    source: "codex",
    account_id: "acct-1",
    reported_at: "2026-09-03T21:45:21Z",
    status: "ok",
    exhausted_until: 3600,
    windows: { "5h": null, "1week": null },
  });
  assert.equal(numeric.exhausted_until, null);

  const numericString = sanitizeReport({
    source: "codex",
    account_id: "acct-1",
    reported_at: "2026-09-03T21:45:21Z",
    status: "ok",
    exhausted_until: "3600",
    windows: { "5h": null, "1week": null },
  });
  assert.equal(numericString.exhausted_until, null);

  const wrapped = sanitizeReport({
    source: "codex",
    account_id: "acct-1",
    reported_at: "2026-09-03T21:45:21Z",
    status: "ok",
    exhausted_until: ["2026-09-07T05:26:08Z"],
    windows: { "5h": null, "1week": null },
  });
  assert.equal(wrapped.exhausted_until, null);
});

test("mergeLatestReport lets a fresh report clear a previous exhausted_until", () => {
  // exhausted_until is per-report evidence: a later report that does not carry it means the
  // exhaustion is over (or was never re-observed). It must never be carried forward the way
  // windows are — sanitizeReport always emits the key, so the merge spread overwrites it.
  const previous = sanitizeReport({
    source: "codex",
    account_id: "acct-1",
    reported_at: "2026-09-03T10:00:00Z",
    status: "ok",
    exhausted_until: "2026-09-07T05:26:08Z",
    windows: { "5h": null, "1week": null },
  });
  const incoming = sanitizeReport({
    source: "codex",
    account_id: "acct-1",
    reported_at: "2026-09-03T11:00:00Z",
    status: "ok",
    windows: {
      "5h": null,
      "1week": { used_percent: 4, remaining_percent: 96, reset_at: "2026-09-07T05:26:08Z" },
    },
  });
  const merged = mergeLatestReport(previous, incoming);
  assert.equal(merged.exhausted_until, null);
  assert.equal(merged.windows["1week"].remaining_percent, 96);
});

// An invalidated auth is meant to age out of sight: visible while it is still news, Archived for a
// fortnight, then gone. The retirement has to remove it from BOTH lists -- dropping it only from
// Archived would return it to the active list, which is the opposite of retiring it.
test("authPoolStatusPayload retires invalidated auths from the dashboard after two weeks", () => {
  const generatedAt = "2026-05-01T00:00:00Z";
  const entry = (accountId) => ({
    source: "codex",
    account_id: accountId,
    email: `${accountId}@example.com`,
    plan_name: "Team",
    digest: `digest-${accountId}`,
    auth_last_refresh: "2026-04-01T09:00:00Z",
    uploader_email: "derek@stardust.ai",
    reporter_name: "derek@gpu4",
    hostname: "gpu4",
    uploaded_at: "2026-04-01T10:00:00Z",
  });
  const report = (accountId) => ({
    source: "codex",
    account_id: accountId,
    status: "error",
    error: "refresh_token_rejected",
    reported_at: generatedAt,
    windows: { "5h": null, "1week": null },
  });

  const payload = authPoolStatusPayload(
    [entry("just-invalidated"), entry("archived"), entry("long-dead")],
    [report("just-invalidated"), report("archived"), report("long-dead")],
    generatedAt,
    [
      // 1 hour: freshly dead, and listed from the moment it died.
      { source: "codex", account_id: "just-invalidated", first_invalidated_at: "2026-04-30T23:00:00Z" },
      // 5 days: still listed -- inside the fortnight the dashboard keeps.
      { source: "codex", account_id: "archived", first_invalidated_at: "2026-04-26T00:00:00Z" },
      // 15 days: past two weeks, retired from the dashboard entirely.
      { source: "codex", account_id: "long-dead", first_invalidated_at: "2026-04-16T00:00:00Z" },
    ]
  );

  const activeIds = payload.items.map((item) => item.account_id);
  const archivedIds = payload.archived_invalidated_items.map((item) => item.account_id);

  // Dead an hour and dead five days are both simply dead: listed, not active. Only the fortnight
  // cutoff still moves a row, and it moves it off the dashboard entirely.
  assert.deepEqual(activeIds, []);
  assert.deepEqual([...archivedIds].sort(), ["archived", "just-invalidated"]);
  assert.equal(payload.archived_invalidated_count, 2);
  assert.equal(payload.auth_pool_count, 0);
  assert.ok(
    !activeIds.includes("long-dead"),
    "an auth retired from the invalidated list must not reappear in the active list"
  );
});

// An account is invalidated when BOTH tokens are gone. A refresh token the pool can no longer use
// is a warning with a deadline -- the access token's expiry -- and the row stays in the active
// list, marked, until that deadline passes. It moves the moment it does.
test("authPoolStatusPayload keeps a dead-refresh-token account active while its access token lives, and lists it the moment the token expires", () => {
  const entry = {
    source: "claude",
    account_id: "claude-rt-dead@example.com",
    email: "rt-dead@example.com",
    plan_name: "Max",
    digest: "digest-rt",
    auth_last_refresh: "1790708346219",
    auth_expires_at: "2026-09-29T18:59:06.219Z",
    uploader_email: "owner@stardust.ai",
    reporter_name: "owner@mbp",
    hostname: "mbp",
    uploaded_at: "2026-08-30T19:11:37.346Z",
  };
  // the worker probed the access token (fine) and presented the refresh token (refused)
  const report = {
    source: "claude",
    account_id: entry.account_id,
    status: "ok",
    error: null,
    reported_at: "2026-09-10T00:00:00Z",
    report_origin: "worker",
    usage_summary: { central_refresh: { attempted: true, ok: false, auth_rejected: true, status: 400 } },
    windows: { "5h": { remaining_percent: 88, reset_at: "2026-09-10T03:00:00Z" }, "1week": { remaining_percent: 70, reset_at: "2026-09-14T00:00:00Z" } },
  };
  const invalidated = [{ source: "claude", account_id: entry.account_id, first_invalidated_at: "2026-09-01T00:00:00Z" }];

  // ten days after the RT died, the access token is still good for three more weeks
  const live = authPoolStatusPayload([entry], [report], "2026-09-10T01:00:00Z", invalidated);
  assert.equal(live.items.length, 1, "usable accounts are not archived");
  assert.equal(live.archived_invalidated_items.length, 0);
  assert.equal(live.items[0].effective_status, "ok");
  assert.equal(live.items[0].refresh_validity.status, "rejected");
  assert.equal(live.items[0].refresh_validity.deadline, "2026-09-29T18:59:06.219Z", "the warning names when the account really dies");
  assert.equal(live.items[0].windows["5h"].remaining_percent, 88, "live quota is shown as live");

  // one hour after the access token expired: dead on both tokens, so listed straight away
  const justDead = authPoolStatusPayload([entry], [report], "2026-09-29T20:00:00Z", invalidated);
  assert.equal(justDead.items.length, 0);
  assert.equal(justDead.archived_invalidated_items.length, 1);

  // and still listed days later -- the fortnight clock runs from the expiry, not from the refresh
  // token's death a month before
  const later = authPoolStatusPayload([entry], [report], "2026-10-02T20:00:00Z", invalidated);
  assert.equal(later.items.length, 0);
  assert.equal(later.archived_invalidated_items.length, 1);

  // a fortnight past the expiry it retires from the dashboard altogether
  const retired = authPoolStatusPayload([entry], [report], "2026-10-16T20:00:00Z", invalidated);
  assert.equal(retired.items.length, 0);
  assert.equal(retired.archived_invalidated_items.length, 0);
});

test("statusPayload shows a codex Plus account's live 5h window", () => {
  // Measured 2026-09-10: mingkaixu115@gmail.com (Plus) reported 5h=2% while the dashboard, which
  // nulled every codex 5h window, listed it as available on its 71% weekly window alone.
  const payload = statusPayload([
    {
      source: "codex",
      status: "ok",
      account_id: "mingkaixu115@gmail.com",
      plan_name: "Plus",
      reported_at: "2026-09-10T01:30:05Z",
      windows: {
        "5h": { used_percent: 98, remaining_percent: 2, reset_at: "2026-09-10T03:45:20Z", captured_at: "2026-09-10T01:30:05Z" },
        "1week": { used_percent: 29, remaining_percent: 71, reset_at: "2026-09-15T04:15:21Z", captured_at: "2026-09-10T01:30:05Z" },
      },
    },
  ], "2026-09-10T01:35:00Z");

  assert.equal(payload.items[0].display_windows["5h"].remaining_percent, 2);
  assert.equal(payload.items[0].display_windows["5h"].reset_unavailable_reason, null);
  assert.equal(payload.items[0].display_windows["1week"].remaining_percent, 71);
});

test("statusPayload drops a window that has outlived its own length", () => {
  // leizhang0121@gmail.com on 2026-09-10: a fabricated 5h stamped with the WEEKLY reset (09-12), so
  // nothing about its own reset_at says it is over. The cell must not show a live-looking 0% for a
  // window nobody has measured in four days -- nor the reset-expired wording, which promises a
  // fresh reading that a Pro account will never report. It reads n/a, like every other Pro row.
  const payload = statusPayload([
    {
      source: "codex",
      status: "ok",
      account_id: "leizhang0121@gmail.com",
      plan_name: "Pro",
      reported_at: "2026-09-10T20:21:18Z",
      windows: {
        "5h": { used_percent: 100, remaining_percent: 0, reset_at: "2026-09-12T16:38:00Z", captured_at: "2026-09-06T03:13:23Z" },
        "1week": { used_percent: 2, remaining_percent: 98, reset_at: "2026-09-15T02:53:28Z", captured_at: "2026-09-10T20:21:18Z" },
      },
    },
  ], "2026-09-10T20:25:00Z");

  assert.equal(payload.items[0].display_windows["5h"], null);
  assert.equal(payload.items[0].display_windows["1week"].reset_unavailable_reason, null);
  assert.equal(payload.items[0].availability.state, "available");
});

// 2026-09-17, claude-leizhang0121@gmail.com: the hub was refused refreshing the pooled RT on 09-16
// 18:00; a fresh login replaced the credential at 07:42 with a working RT. The verdict stayed on the
// ACCOUNT, so the owner kept being told to re-login and the row read "rejected" for a token nobody
// held any more. A claude upload is verified by probing, not refreshing, so the codex clearing path
// (token_refresh.status "refreshed") never ran for it.
test("an upload that replaces the rejected refresh token ends that token's verdict", async () => {
  const { uploadSupersedesRefreshVerdict } = await import("../lib/auth-status.js");

  assert.equal(
    uploadSupersedesRefreshVerdict({ accessTokenLive: true, deduplicated: false, incomingHasRealRefreshToken: true, previousRefreshFingerprint: "old", incomingRefreshFingerprint: "new" }),
    true,
  );
  // The same refresh token again -- a re-upload with fresher metadata -- is not proof: that RT is the
  // one the hub was refused on. Clearing here would reopen the ten-day flip-flop on claude-qpt0311.
  assert.equal(
    uploadSupersedesRefreshVerdict({ accessTokenLive: true, deduplicated: false, incomingHasRealRefreshToken: true, previousRefreshFingerprint: "same", incomingRefreshFingerprint: "same" }),
    false,
  );
  assert.equal(uploadSupersedesRefreshVerdict({ accessTokenLive: true, deduplicated: true, incomingHasRealRefreshToken: true, previousRefreshFingerprint: "old", incomingRefreshFingerprint: "new" }), false, "an upload the pool kept out changed nothing");
  assert.equal(uploadSupersedesRefreshVerdict({ accessTokenLive: false, deduplicated: false, incomingHasRealRefreshToken: true, previousRefreshFingerprint: "old", incomingRefreshFingerprint: "new" }), false, "no live token, no evidence");
  assert.equal(uploadSupersedesRefreshVerdict({ accessTokenLive: true, deduplicated: false, incomingHasRealRefreshToken: true, previousRefreshFingerprint: "old", incomingRefreshFingerprint: null }), false, "an upload with no real RT cannot vouch for one");
  assert.equal(
    uploadSupersedesRefreshVerdict({ accessTokenLive: true, deduplicated: false, incomingHasRealRefreshToken: false, previousRefreshFingerprint: "real", incomingRefreshFingerprint: "placeholder" }),
    false,
    "a borrower's AT-only upload is merged, not refused -- its placeholder is not a new refresh token",
  );

  const newGeneration = sanitizeReport({
    ...HEALTHY_CLIENT,
    usage_summary: { token_refresh: { status: "new_generation", source: "upload" } },
  });
  const merged = mergeLatestReport(sanitizeReport(CENTRAL_REJECTION), newGeneration);
  assert.equal(refreshValidityFromReport(merged), "unverified", "lifted, but not claimed as confirmed: nobody refreshed it");
});

// Claude stopped returning a 5h window for one account; a 19-day-old one kept being carried, and
// flagged the freshly reported weekly figure as stale with it.
test("mergeLatestReport does not call a row stale over a carried window that has outlived itself", () => {
  const report = (reportedAt, windows) =>
    sanitizeReport({
      source: "claude",
      hostname: "gpu4",
      reporter_name: "derek@gpu4",
      reported_at: reportedAt,
      account_id: "claude-a@example.com",
      status: "ok",
      report_origin: "client",
      windows,
    });
  const weekly = { used_percent: 8, remaining_percent: 92, reset_at: "2026-12-29T12:00:00Z" };
  const previous = report("2026-12-06T01:19:01Z", {
    "5h": { used_percent: 1, remaining_percent: 99, reset_at: "2026-12-06T06:00:00Z" },
    "1week": weekly,
  });

  const withinWindow = mergeLatestReport(previous, report("2026-12-06T02:00:00Z", { "1week": weekly }));
  assert.equal(withinWindow.windows_stale, true);

  const outlived = mergeLatestReport(withinWindow, report("2026-12-25T05:45:04Z", { "1week": weekly }));
  assert.equal(outlived.windows_stale, false);
});
