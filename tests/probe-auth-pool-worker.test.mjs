import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";

async function loadWorkerModule() {
  const previousUrl = process.env.TURSO_DATABASE_URL;
  const previousToken = process.env.TURSO_AUTH_TOKEN;
  process.env.TURSO_DATABASE_URL = process.env.TURSO_DATABASE_URL || "file:quota-report-hub-test.db";
  process.env.TURSO_AUTH_TOKEN = process.env.TURSO_AUTH_TOKEN || "test-token";
  process.env.AUTH_POOL_ENCRYPTION_KEY = process.env.AUTH_POOL_ENCRYPTION_KEY || "0".repeat(64);
  try {
    return await import(`../scripts/probe_auth_pool_worker.mjs?ts=${Date.now()}`);
  } finally {
    if (previousUrl === undefined) {
      delete process.env.TURSO_DATABASE_URL;
    } else {
      process.env.TURSO_DATABASE_URL = previousUrl;
    }
    if (previousToken === undefined) {
      delete process.env.TURSO_AUTH_TOKEN;
    } else {
      process.env.TURSO_AUTH_TOKEN = previousToken;
    }
  }
}

test("processAuthPoolEntry writes refreshed codex auth back to the pool", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const quotaReports = [];
  const authWrites = [];

  const result = await processAuthPoolEntry(
    {
      source: "codex",
      account_id: "acct-1",
      uploader_email: "derek@stardust.ai",
    },
    {
      decryptAuthJsonImpl: () => '{"tokens":{"account_id":"acct-1"}}',
      probeCodexAuthJsonImpl: () => ({
        source: "codex",
        account_id: "acct-1",
        status: "ok",
        error: null,
        windows: { "5h": { remaining_percent: 80 }, "1week": { remaining_percent: 70 } },
        refresh_capture: {
          delta: {
            same_account: true,
            account_changed: false,
            refresh_changed: true,
            digest_changed: true,
            refreshed: true,
          },
          refreshed_auth_json: '{"tokens":{"account_id":"acct-1"},"last_refresh":"2026-04-27T08:30:13Z"}',
        },
      }),
      upsertAuthPoolQuotaImpl: async (report) => {
        quotaReports.push(report);
      },
      upsertAuthPoolEntryImpl: async (entry) => {
        authWrites.push(entry);
        return { deduplicated: false, account_id: "acct-1" };
      },
      authPoolQuotaLatestForEntryImpl: async () => null,
    }
  );

  assert.equal(quotaReports.length, 1);
  assert.equal(quotaReports[0].refresh_capture.refreshed_auth_json, undefined);
  assert.equal(authWrites.length, 1);
  assert.equal(authWrites[0].uploader_email, "derek@stardust.ai");
  assert.equal(result.refreshed_auth_written, true);
});

test("refresh write-back preserves the original uploader machine (codex refresh_capture + claude central refresh)", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();

  // codex passive refresh_capture write-back
  const codexWrites = [];
  await processAuthPoolEntry(
    { source: "codex", account_id: "acct-1", uploader_email: "derek@stardust.ai", reporter_name: "derek@MacBook", hostname: "MacBook.local" },
    {
      decryptAuthJsonImpl: () => '{"tokens":{"account_id":"acct-1"}}',
      probeCodexAuthJsonImpl: () => ({
        source: "codex", account_id: "acct-1", status: "ok", error: null,
        windows: { "5h": { remaining_percent: 80 }, "1week": { remaining_percent: 70 } },
        refresh_capture: { delta: { refreshed: true }, refreshed_auth_json: '{"tokens":{"account_id":"acct-1"}}' },
      }),
      upsertAuthPoolQuotaImpl: async () => {},
      upsertAuthPoolEntryImpl: async (e) => { codexWrites.push(e); return { deduplicated: false }; },
      authPoolQuotaLatestForEntryImpl: async () => null,
    }
  );
  assert.equal(codexWrites[0].reporter_name, "derek@MacBook");
  assert.equal(codexWrites[0].hostname, "MacBook.local");

  // claude central-refresh write-back (disabled_refresh_token, near-expiry)
  const claudeWrites = [];
  const now = new Date("2026-06-12T00:00:00Z");
  const expiringBlob = JSON.stringify({
    credentials: { claudeAiOauth: { accessToken: "OLD", refreshToken: "REAL_RT", expiresAt: now.getTime() + 5 * 60 * 1000 } },
  });
  await processAuthPoolEntry(
    { source: "claude", account_id: "acct-claude", uploader_email: "derek@stardust.ai", reporter_name: "derek@MacBook", hostname: "MacBook.local" },
    {
      atOnlyMode: true,
      nowImpl: () => now,
      decryptAuthJsonImpl: () => expiringBlob,
      refreshClaudeTokenImpl: async () => ({ ok: true, access_token: "NEW", refresh_token: "NEW_RT", expires_in: 28800 }),
      probeClaudeAuthJsonImpl: () => ({ source: "claude", account_id: "acct-claude", status: "ok", error: null, windows: { "5h": null, "1week": null } }),
      upsertAuthPoolQuotaImpl: async () => {},
      upsertAuthPoolEntryImpl: async (e) => { claudeWrites.push(e); return { deduplicated: false }; },
      authPoolQuotaLatestForEntryImpl: async () => null,
    }
  );
  assert.equal(claudeWrites[0].reporter_name, "derek@MacBook");
  assert.equal(claudeWrites[0].hostname, "MacBook.local");
});

test("processAuthPoolEntry centrally refreshes a near-expiry claude auth in disabled_refresh_token", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const authWrites = [];
  const now = new Date("2026-06-12T00:00:00Z");
  // expiresAt only 5 minutes out -> inside the 30-minute refresh window.
  const expiringBlob = JSON.stringify({
    credentials: { claudeAiOauth: { accessToken: "OLD_AT", refreshToken: "REAL_RT", expiresAt: now.getTime() + 5 * 60 * 1000 } },
  });

  const result = await processAuthPoolEntry(
    { source: "claude", account_id: "acct-claude", uploader_email: "derek@stardust.ai" },
    {
      atOnlyMode: true,
      nowImpl: () => now,
      decryptAuthJsonImpl: () => expiringBlob,
      refreshClaudeTokenImpl: async (rt) => {
        assert.equal(rt, "REAL_RT");
        return { ok: true, access_token: "NEW_AT", refresh_token: "NEW_RT", expires_in: 28800 };
      },
      probeClaudeAuthJsonImpl: (authJsonText) => {
        // the probe must see the freshly refreshed access token, not the stale one
        const oauth = JSON.parse(authJsonText).credentials.claudeAiOauth;
        assert.equal(oauth.accessToken, "NEW_AT");
        return { source: "claude", account_id: "acct-claude", status: "ok", error: null, windows: { "5h": null, "1week": null } };
      },
      upsertAuthPoolQuotaImpl: async () => {},
      upsertAuthPoolEntryImpl: async (entry) => {
        authWrites.push(entry);
        return { deduplicated: false };
      },
      authPoolQuotaLatestForEntryImpl: async () => null,
    }
  );

  assert.equal(result.central_refresh.ok, true);
  assert.equal(authWrites.length, 1);
  const persisted = JSON.parse(authWrites[0].auth_json).credentials.claudeAiOauth;
  assert.equal(persisted.accessToken, "NEW_AT");
  assert.equal(persisted.refreshToken, "NEW_RT");
});

test("processAuthPoolEntry force-refreshes an unverified auth even when its access token is fresh", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const now = new Date("2026-06-12T00:00:00Z");
  const authWrites = [];
  const farFutureBlob = JSON.stringify({
    credentials: { claudeAiOauth: { accessToken: "OLD_AT", refreshToken: "REAL_RT", expiresAt: now.getTime() + 10 * 24 * 60 * 60 * 1000 } },
  });
  const result = await processAuthPoolEntry(
    { source: "claude", account_id: "acct-claude", uploader_email: "derek@stardust.ai" },
    {
      forceRefreshUnverified: true,
      nowImpl: () => now,
      decryptAuthJsonImpl: () => farFutureBlob,
      authPoolQuotaLatestForEntryImpl: async () => ({ source: "claude", status: "ok", usage_summary: {}, windows: { "5h": null, "1week": null } }),
      refreshClaudeTokenImpl: async () => ({ ok: true, access_token: "NEW_AT", refresh_token: "NEW_RT", expires_in: 28800 }),
      probeClaudeAuthJsonImpl: () => ({ source: "claude", account_id: "acct-claude", status: "ok", windows: { "5h": null, "1week": null } }),
      upsertAuthPoolQuotaImpl: async () => {},
      upsertAuthPoolEntryImpl: async (entry) => { authWrites.push(entry); return { deduplicated: false }; },
    },
  );
  assert.equal(result.central_refresh.ok, true);
  assert.equal(authWrites.length, 1);
  assert.equal(JSON.parse(authWrites[0].auth_json).credentials.claudeAiOauth.refreshToken, "NEW_RT");
});

test("processAuthPoolEntry force-refreshes claude after auth-invalid probe even when expiry is far away", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const authWrites = [];
  const quotaReports = [];
  const now = new Date("2026-06-12T00:00:00Z");
  const farFutureBlob = JSON.stringify({
    credentials: { claudeAiOauth: { accessToken: "STALE_AT", refreshToken: "REAL_RT", expiresAt: now.getTime() + 10 * 24 * 60 * 60 * 1000 } },
  });
  let probeCount = 0;

  const result = await processAuthPoolEntry(
    { source: "claude", account_id: "acct-claude", uploader_email: "derek@stardust.ai" },
    {
      atOnlyMode: true,
      nowImpl: () => now,
      decryptAuthJsonImpl: () => farFutureBlob,
      refreshClaudeTokenImpl: async (rt) => {
        assert.equal(rt, "REAL_RT");
        return { ok: true, access_token: "NEW_AT", refresh_token: "NEW_RT", expires_in: 28800 };
      },
      probeClaudeAuthJsonImpl: (authJsonText) => {
        probeCount++;
        const oauth = JSON.parse(authJsonText).credentials.claudeAiOauth;
        if (probeCount === 1) {
          assert.equal(oauth.accessToken, "STALE_AT");
          return { source: "claude", account_id: "acct-claude", status: "error", error: "claude auth invalid (authentication_error)", windows: { "5h": null, "1week": null } };
        }
        assert.equal(oauth.accessToken, "NEW_AT");
        return { source: "claude", account_id: "acct-claude", status: "ok", error: null, windows: { "5h": { remaining_percent: 100 }, "1week": { remaining_percent: 100 } } };
      },
      upsertAuthPoolQuotaImpl: async (report) => {
        quotaReports.push(report);
      },
      upsertAuthPoolEntryImpl: async (entry) => {
        authWrites.push(entry);
        return { deduplicated: false };
      },
      authPoolQuotaLatestForEntryImpl: async () => null,
    }
  );

  assert.equal(probeCount, 2);
  assert.equal(result.status, "ok");
  assert.equal(result.central_refresh.ok, true);
  assert.equal(result.central_refresh.forced, true);
  assert.equal(authWrites.length, 1);
  assert.equal(quotaReports.length, 1);
  const persisted = JSON.parse(authWrites[0].auth_json).credentials.claudeAiOauth;
  assert.equal(persisted.accessToken, "NEW_AT");
  assert.equal(persisted.refreshToken, "NEW_RT");
});

// A rejected refresh is the refresh token's verdict, not the access token's. Both cases below carry the
// rejection as evidence on the stored report; what they say about the account is decided by probing the
// access token -- dead in the first case, alive in the second.
test("a rejected fallback refresh keeps the probe's own verdict and attaches the rejection as evidence", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const { refreshValidityFromReport } = await import("../lib/auth-status.js");
  const quotaReports = [];
  const now = new Date("2026-06-12T00:00:00Z");
  const farFutureBlob = JSON.stringify({
    credentials: { claudeAiOauth: { accessToken: "STALE_AT", refreshToken: "DEAD_RT", expiresAt: now.getTime() + 10 * 24 * 60 * 60 * 1000 } },
  });

  const result = await processAuthPoolEntry(
    { source: "claude", account_id: "acct-claude", uploader_email: "derek@stardust.ai" },
    {
      atOnlyMode: true,
      nowImpl: () => now,
      decryptAuthJsonImpl: () => farFutureBlob,
      refreshClaudeTokenImpl: async (rt) => {
        assert.equal(rt, "DEAD_RT");
        return { ok: false, auth_rejected: true, status: 400, error: "refresh http 400" };
      },
      probeClaudeAuthJsonImpl: () => ({ source: "claude", account_id: "acct-claude", status: "error", error: "claude auth invalid (authentication_error)", windows: { "5h": null, "1week": null } }),
      upsertAuthPoolQuotaImpl: async (report) => { quotaReports.push(report); },
      upsertAuthPoolEntryImpl: async () => { throw new Error("must not write rejected auth"); },
      authPoolQuotaLatestForEntryImpl: async () => null,
    }
  );

  // both tokens dead: the access token was refused when used, the refresh token when presented
  assert.equal(result.status, "error");
  assert.equal(result.error, "claude auth invalid (authentication_error)");
  assert.equal(result.central_refresh.auth_rejected, true);
  assert.equal(result.central_refresh.status, 400);
  assert.equal(quotaReports.length, 1);
  assert.equal(quotaReports[0].error, "claude auth invalid (authentication_error)");
  assert.equal(quotaReports[0].usage_summary.central_refresh.auth_rejected, true);
  assert.equal(refreshValidityFromReport(quotaReports[0]), "rejected");
});

// A refresh that succeeds but mints another token the provider refuses for inference fixes nothing,
// and each one revokes the access tokens borrowers already hold. Retrying it every cycle would turn a
// grant that cannot infer into a borrower-wide revocation loop that only ends when a refresh is refused.
test("a refresh that mints another inference-less token is not repeated on the next cycle", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const { refreshValidityFromReport } = await import("../lib/auth-status.js");
  const now = new Date("2026-09-17T09:00:00Z");
  const blob = (at, expiresAt) => JSON.stringify({
    account_id: "acct-claude",
    auth_last_refresh: String(expiresAt),
    credentials: { claudeAiOauth: { accessToken: at, refreshToken: "RT", expiresAt, scopes: ["user:inference", "user:profile"] } },
  });
  const firstExpiry = now.getTime() + 20 * 24 * 60 * 60 * 1000;
  const refreshedExpiry = now.getTime() + 30 * 24 * 60 * 60 * 1000;
  let stored = blob("AT_NO_INFERENCE", firstExpiry);
  let refreshes = 0;
  const quotaReports = [];
  const deps = (previousReport) => ({
    atOnlyMode: true,
    nowImpl: () => now,
    decryptAuthJsonImpl: () => stored,
    recordTokenFingerprintImpl: async () => {},
    refreshClaudeTokenImpl: async () => {
      refreshes += 1;
      return { ok: true, access_token: "AT_STILL_NO_INFERENCE", refresh_token: "RT2", expires_in: 30 * 24 * 60 * 60 };
    },
    upsertAuthPoolEntryImpl: async ({ auth_json }) => { stored = auth_json; return { deduplicated: false }; },
    probeClaudeAuthJsonImpl: async () => { throw new Error("claude access token lacks inference scope"); },
    upsertAuthPoolQuotaImpl: async (report) => { quotaReports.push(report); },
    authPoolQuotaLatestForEntryImpl: async () => previousReport,
  });

  const first = await processAuthPoolEntry({ source: "claude", account_id: "acct-claude", auth_last_refresh: String(firstExpiry) }, deps(null));
  assert.equal(refreshes, 1, "the first refusal gets one refresh -- the grant may still be able to infer");
  assert.equal(first.central_refresh.minted_without_inference, true);
  assert.equal(first.central_refresh.auth_rejected, true, "a refresh that yields nothing usable is recorded as refused, so the verdict is sticky");
  const firstReport = quotaReports.at(-1);
  assert.equal(firstReport.error, "claude access token lacks inference scope");
  assert.equal(refreshValidityFromReport(firstReport), "rejected", "the owner has to be told: only a re-login fixes a grant that cannot infer");

  const storedExpiry = JSON.parse(stored).auth_last_refresh;
  await processAuthPoolEntry({ source: "claude", account_id: "acct-claude", auth_last_refresh: storedExpiry }, deps(firstReport));
  assert.equal(refreshes, 1, "the same credential is not refreshed again");

  // A new upload is a different credential and earns its own one attempt.
  await processAuthPoolEntry({ source: "claude", account_id: "acct-claude", auth_last_refresh: "999" }, deps(firstReport));
  assert.equal(refreshes, 2);
});

test("a rejected central refresh still probes the access token and reports it alive when it is", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const { refreshValidityFromReport } = await import("../lib/auth-status.js");
  const quotaReports = [];
  let probeCalled = false;
  const now = new Date("2026-06-12T00:00:00Z");
  const expiringBlob = JSON.stringify({
    credentials: { claudeAiOauth: { accessToken: "OLD_AT", refreshToken: "DEAD_RT", expiresAt: now.getTime() + 5 * 60 * 1000 } },
  });

  const result = await processAuthPoolEntry(
    { source: "claude", account_id: "acct-claude", uploader_email: "derek@stardust.ai" },
    {
      atOnlyMode: true,
      nowImpl: () => now,
      decryptAuthJsonImpl: () => expiringBlob,
      refreshClaudeTokenImpl: async (rt) => {
        assert.equal(rt, "DEAD_RT");
        return { ok: false, auth_rejected: true, status: 400, error: "refresh http 400" };
      },
      probeClaudeAuthJsonImpl: () => {
        probeCalled = true;
        return { source: "claude", account_id: "acct-claude", status: "ok", error: null, windows: { "5h": { remaining_percent: 91, reset_at: "2026-06-12T03:00:00Z" }, "1week": null } };
      },
      upsertAuthPoolQuotaImpl: async (report) => { quotaReports.push(report); },
      upsertAuthPoolEntryImpl: async () => { throw new Error("must not write rejected auth"); },
      authPoolQuotaLatestForEntryImpl: async () => null,
    }
  );

  assert.equal(probeCalled, true, "the access token is probed even though the refresh token was refused");
  assert.equal(result.status, "ok");
  assert.equal(result.error, null);
  assert.equal(result.central_refresh.auth_rejected, true);
  assert.equal(quotaReports.length, 1);
  const [stored] = quotaReports;
  assert.equal(stored.status, "ok", "the row's status is what happened when the access token was used");
  assert.equal(stored.windows["5h"].remaining_percent, 91);
  assert.equal(stored.usage_summary.central_refresh.auth_rejected, true);
  assert.equal(refreshValidityFromReport(stored), "rejected", "the refresh-token verdict is carried as evidence");
});

test("processAuthPoolEntry leaves a claude auth untouched when disabled_refresh_token is off", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  let refreshCalled = false;
  const now = new Date("2026-06-12T00:00:00Z");
  const expiringBlob = JSON.stringify({
    credentials: { claudeAiOauth: { accessToken: "OLD_AT", refreshToken: "REAL_RT", expiresAt: now.getTime() + 5 * 60 * 1000 } },
  });

  const result = await processAuthPoolEntry(
    { source: "claude", account_id: "acct-claude", uploader_email: "derek@stardust.ai" },
    {
      atOnlyMode: false,
      nowImpl: () => now,
      decryptAuthJsonImpl: () => expiringBlob,
      refreshClaudeTokenImpl: async () => {
        refreshCalled = true;
        return { ok: true, access_token: "NEW_AT", refresh_token: "NEW_RT", expires_in: 28800 };
      },
      probeClaudeAuthJsonImpl: () => ({ source: "claude", account_id: "acct-claude", status: "ok", error: null, windows: { "5h": null, "1week": null } }),
      upsertAuthPoolQuotaImpl: async () => {},
      upsertAuthPoolEntryImpl: async () => ({ deduplicated: false }),
      authPoolQuotaLatestForEntryImpl: async () => null,
    }
  );

  assert.equal(refreshCalled, false);
  assert.equal(result.central_refresh, null);
});

test("processAuthPoolEntry does not write back when codex probe did not refresh auth", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const authWrites = [];

  const result = await processAuthPoolEntry(
    {
      source: "codex",
      account_id: "acct-1",
      uploader_email: "derek@stardust.ai",
    },
    {
      decryptAuthJsonImpl: () => '{"tokens":{"account_id":"acct-1"}}',
      probeCodexAuthJsonImpl: () => ({
        source: "codex",
        account_id: "acct-1",
        status: "ok",
        error: null,
        windows: { "5h": { remaining_percent: 80 }, "1week": { remaining_percent: 70 } },
        refresh_capture: {
          delta: {
            same_account: false,
            account_changed: true,
            refresh_changed: true,
            digest_changed: true,
            refreshed: false,
          },
        },
      }),
      upsertAuthPoolQuotaImpl: async () => {},
      upsertAuthPoolEntryImpl: async (entry) => {
        authWrites.push(entry);
        return { deduplicated: false };
      },
      authPoolQuotaLatestForEntryImpl: async () => null,
    }
  );

  assert.equal(authWrites.length, 0);
  assert.equal(result.refreshed_auth_written, false);
});

test("processAuthPoolEntry skips cloud probe after fresh client quota report for same auth", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  let decryptCalled = false;
  let quotaWritten = false;

  const result = await processAuthPoolEntry(
    {
      source: "codex",
      account_id: "acct-client-fresh",
      auth_last_refresh: "2026-06-09T10:32:06Z",
    },
    {
      decryptAuthJsonImpl: () => {
        decryptCalled = true;
        return '{"tokens":{"account_id":"acct-client-fresh"}}';
      },
      upsertAuthPoolQuotaImpl: async () => {
        quotaWritten = true;
      },
      authPoolQuotaLatestForEntryImpl: async () => ({
        source: "codex",
        account_id: "acct-client-fresh",
        auth_last_refresh: "2026-06-09T10:32:06Z",
        reported_at: "2026-06-09T23:30:00Z",
        report_origin: "client",
        status: "ok",
        windows: { "5h": { remaining_percent: 80 }, "1week": { remaining_percent: 70 } },
      }),
      nowImpl: () => new Date("2026-06-09T23:45:00Z"),
    }
  );

  assert.equal(decryptCalled, false);
  assert.equal(quotaWritten, false);
  assert.equal(result.skipped_cloud_probe, true);
  assert.equal(result.skip_reason, "fresh_client_quota_report");
});

test("quota-only client reports do not suppress an overdue inference probe", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  let probed = false;
  const entry = { source: "codex", account_id: "test", auth_last_refresh: "2026-12-13T23:00:00Z", digest: "digest", uploaded_at: "2026-12-14T00:59:00Z" };
  const report = { source: "codex", account_id: "test", auth_last_refresh: entry.auth_last_refresh, reported_at: "2026-12-14T00:59:00Z", report_origin: "client", status: "ok", usage_summary: { probe_kind: "quota_only", availability_evidence: { status: "ok", reported_at: "2026-12-14T00:00:00Z", auth_digest: entry.digest } } };
  await processAuthPoolEntry(entry, {
    authPoolQuotaLatestForEntryImpl: async () => report,
    decryptAuthJsonImpl: () => '{"tokens":{}}',
    recordTokenFingerprintImpl: async () => {},
    probeCodexAuthJsonImpl: () => { probed = true; return { source: "codex", account_id: "test", status: "ok", windows: {} }; },
    upsertAuthPoolQuotaImpl: async () => {},
    nowImpl: () => new Date("2026-12-14T01:01:00Z"),
  });
  assert.equal(probed, true);
});

test("quota-only client reports reuse a fresh worker inference verdict for the same generation", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const entry = { source: "codex", account_id: "test", digest: "digest" };
  const report = { report_origin: "client", status: "ok", usage_summary: { probe_kind: "quota_only", availability_evidence: { status: "ok", reported_at: "2026-12-14T00:00:00Z", auth_digest: entry.digest } } };
  const result = await processAuthPoolEntry(entry, { authPoolQuotaLatestForEntryImpl: async () => report, nowImpl: () => new Date("2026-12-14T00:15:00Z") });
  assert.equal(result.skipped_cloud_probe, true);
});

test("worker refreshes quota-only inference before the one-hour selection deadline", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  let probed = false;
  const entry = { source: "codex", account_id: "test", digest: "digest" };
  const report = { report_origin: "client", status: "ok", usage_summary: { probe_kind: "quota_only", availability_evidence: { status: "ok", reported_at: "2026-12-14T00:00:00Z", auth_digest: entry.digest } } };
  await processAuthPoolEntry(entry, {
    authPoolQuotaLatestForEntryImpl: async () => report,
    decryptAuthJsonImpl: () => '{"tokens":{}}',
    recordTokenFingerprintImpl: async () => {},
    probeCodexAuthJsonImpl: () => { probed = true; return { source: "codex", account_id: "test", status: "ok", windows: {} }; },
    upsertAuthPoolQuotaImpl: async () => {},
    nowImpl: () => new Date("2026-12-14T00:25:00Z"),
  });
  assert.equal(probed, true);
});

test("successful worker inference is bound to the exact pooled credential tested", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const auth = '{"tokens":{"account_id":"test","access_token":"synthetic","refresh_token":"synthetic-refresh"}}';
  let saved;
  await processAuthPoolEntry({ source: "codex", account_id: "test" }, {
    authPoolQuotaLatestForEntryImpl: async () => null,
    decryptAuthJsonImpl: () => auth,
    recordTokenFingerprintImpl: async () => {},
    probeCodexAuthJsonImpl: () => ({ source: "codex", account_id: "test", status: "ok", windows: {}, usage_summary: { inference_succeeded: true } }),
    upsertAuthPoolQuotaImpl: async (report) => { saved = report; },
  });
  assert.equal(saved.usage_summary.inference_auth_digest, createHash("sha256").update(auth).digest("hex"));
  assert.equal(JSON.stringify(saved).includes("synthetic-refresh"), false);
});

test("processAuthPoolEntry probes when fresh client quota belongs to older auth refresh", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  let decryptCalled = false;

  const result = await processAuthPoolEntry(
    {
      source: "codex",
      account_id: "acct-client-stale-auth",
      auth_last_refresh: "2026-06-09T11:32:06Z",
    },
    {
      decryptAuthJsonImpl: () => {
        decryptCalled = true;
        return '{"tokens":{"account_id":"acct-client-stale-auth"}}';
      },
      probeCodexAuthJsonImpl: () => ({
        source: "codex",
        account_id: "acct-client-stale-auth",
        status: "ok",
        windows: { "5h": { remaining_percent: 80 }, "1week": { remaining_percent: 70 } },
      }),
      upsertAuthPoolQuotaImpl: async () => {},
      authPoolQuotaLatestForEntryImpl: async () => ({
        source: "codex",
        account_id: "acct-client-stale-auth",
        auth_last_refresh: "2026-06-09T10:32:06Z",
        reported_at: "2026-06-09T23:30:00Z",
        report_origin: "client",
        status: "ok",
        windows: { "5h": { remaining_percent: 80 }, "1week": { remaining_percent: 70 } },
      }),
      nowImpl: () => new Date("2026-06-09T23:45:00Z"),
    }
  );

  assert.equal(decryptCalled, true);
  assert.equal(result.skipped_cloud_probe, undefined);
  assert.equal(result.status, "ok");
});

test("processAuthPoolEntry centrally refreshes an expired codex auth in disabled_refresh_token", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const authWrites = [];
  const now = new Date("2026-06-12T00:00:00Z");
  // access_token JWT exp 30 min ago -> Codex is refreshed by the hub only once the AT has expired.
  const expSeconds = Math.floor(now.getTime() / 1000) - 30 * 60;
  const atPayload = Buffer.from(JSON.stringify({ exp: expSeconds })).toString("base64url");
  const expiringBlob = JSON.stringify({
    tokens: { access_token: `h.${atPayload}.s`, refresh_token: "REAL_RT", id_token: "OLD_ID", account_id: "acct-codex" },
  });

  const result = await processAuthPoolEntry(
    { source: "codex", account_id: "acct-codex", uploader_email: "derek@stardust.ai" },
    {
      atOnlyMode: true,
      nowImpl: () => now,
      decryptAuthJsonImpl: () => expiringBlob,
      refreshCodexTokenImpl: async (rt) => {
        assert.equal(rt, "REAL_RT");
        return { ok: true, access_token: "NEW_AT", refresh_token: "NEW_RT", id_token: "NEW_ID" };
      },
      probeCodexAuthJsonImpl: (authJsonText) => {
        // the probe must see the freshly refreshed access token, not the stale one
        const tokens = JSON.parse(authJsonText).tokens;
        assert.equal(tokens.access_token, "NEW_AT");
        return { source: "codex", account_id: "acct-codex", status: "ok", error: null, windows: { "5h": null, "1week": null } };
      },
      upsertAuthPoolQuotaImpl: async () => {},
      upsertAuthPoolEntryImpl: async (entry) => {
        authWrites.push(entry);
        return { deduplicated: false };
      },
      authPoolQuotaLatestForEntryImpl: async () => null,
    }
  );

  assert.equal(result.central_refresh.ok, true);
  assert.equal(authWrites.length, 1);
  const persisted = JSON.parse(authWrites[0].auth_json).tokens;
  assert.equal(persisted.access_token, "NEW_AT");
  assert.equal(persisted.refresh_token, "NEW_RT");
  assert.equal(persisted.id_token, "NEW_ID");
});

test("processAuthPoolEntry refreshes a claude auth 45 min from expiry (1-hour threshold)", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const now = new Date("2026-06-12T00:00:00Z");
  let refreshCalled = false;
  // 45 min out: past the old 30-min window, inside the new unified 1-hour window.
  const blob = JSON.stringify({
    credentials: { claudeAiOauth: { accessToken: "OLD_AT", refreshToken: "REAL_RT", expiresAt: now.getTime() + 45 * 60 * 1000 } },
  });

  const result = await processAuthPoolEntry(
    { source: "claude", account_id: "acct-claude-45" },
    {
      atOnlyMode: true,
      nowImpl: () => now,
      decryptAuthJsonImpl: () => blob,
      refreshClaudeTokenImpl: async () => {
        refreshCalled = true;
        return { ok: true, access_token: "NEW_AT", refresh_token: "NEW_RT", expires_in: 28800 };
      },
      probeClaudeAuthJsonImpl: () => ({ source: "claude", account_id: "acct-claude-45", status: "ok", error: null, windows: { "5h": null, "1week": null } }),
      upsertAuthPoolQuotaImpl: async () => {},
      upsertAuthPoolEntryImpl: async () => ({ deduplicated: false }),
      authPoolQuotaLatestForEntryImpl: async () => null,
    }
  );

  assert.equal(refreshCalled, true);
  assert.equal(result.central_refresh.ok, true);
});

test("processAuthPoolEntry skips the probe for an entry re-uploaded within the hour", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  let decryptCalled = false;
  let quotaWritten = false;
  const now = new Date("2026-06-12T01:00:00Z");

  const result = await processAuthPoolEntry(
    { source: "codex", account_id: "acct-fresh-upload", uploaded_at: "2026-06-12T00:40:00Z" }, // 20 min ago
    {
      decryptAuthJsonImpl: () => {
        decryptCalled = true;
        return '{"tokens":{"account_id":"acct-fresh-upload"}}';
      },
      upsertAuthPoolQuotaImpl: async () => {
        quotaWritten = true;
      },
      authPoolQuotaLatestForEntryImpl: async () => ({
        source: "codex",
        account_id: "acct-fresh-upload",
        status: "ok",
        reported_at: "2026-06-12T00:40:00Z",
      }),
      nowImpl: () => now,
    }
  );

  assert.equal(decryptCalled, false);
  assert.equal(quotaWritten, false);
  assert.equal(result.skipped_cloud_probe, true);
  assert.equal(result.skip_reason, "recently_updated");
  assert.equal(result.status, "ok");
});

test("processAuthPoolEntry re-probes a recently-uploaded entry whose prior report was an error (recovery)", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  let decryptCalled = false;
  const now = new Date("2026-06-12T01:00:00Z");

  const result = await processAuthPoolEntry(
    { source: "claude", account_id: "claude-recovered", uploaded_at: "2026-06-12T00:40:00Z" }, // 20 min ago
    {
      decryptAuthJsonImpl: () => {
        decryptCalled = true;
        return '{"credentials":{"claudeAiOauth":{"accessToken":"AT"}}}';
      },
      probeClaudeAuthJsonImpl: () => ({
        source: "claude",
        account_id: "claude-recovered",
        status: "ok",
        windows: { "5h": { remaining_percent: 88 }, "1week": { remaining_percent: 95 } },
      }),
      upsertAuthPoolQuotaImpl: async () => {},
      // prior report was a hard error — a re-upload is a recovery, so we must re-probe, not skip
      authPoolQuotaLatestForEntryImpl: async () => ({
        source: "claude",
        account_id: "claude-recovered",
        status: "error",
        error: "claude auth invalid (authentication_error)",
        reported_at: "2026-06-12T00:30:00Z",
      }),
      nowImpl: () => now,
    }
  );

  assert.equal(decryptCalled, true);
  assert.equal(result.skipped_cloud_probe, undefined);
  assert.equal(result.status, "ok");
});

test("processAuthPoolEntry probes a recently-uploaded entry that has no prior report", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  let decryptCalled = false;
  const now = new Date("2026-06-12T01:00:00Z");

  const result = await processAuthPoolEntry(
    { source: "codex", account_id: "acct-new", uploaded_at: "2026-06-12T00:40:00Z" }, // 20 min ago, but brand new
    {
      decryptAuthJsonImpl: () => {
        decryptCalled = true;
        return '{"tokens":{"account_id":"acct-new"}}';
      },
      probeCodexAuthJsonImpl: () => ({
        source: "codex",
        account_id: "acct-new",
        status: "ok",
        windows: { "5h": { remaining_percent: 50 }, "1week": null },
      }),
      upsertAuthPoolQuotaImpl: async () => {},
      authPoolQuotaLatestForEntryImpl: async () => null,
      nowImpl: () => now,
    }
  );

  assert.equal(decryptCalled, true);
  assert.equal(result.skipped_cloud_probe, undefined);
  assert.equal(result.status, "ok");
});

test("processAuthPoolEntry probes an entry whose last upload is older than the hour", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  let decryptCalled = false;
  const now = new Date("2026-06-12T03:00:00Z");

  const result = await processAuthPoolEntry(
    { source: "codex", account_id: "acct-stale", uploaded_at: "2026-06-12T00:40:00Z" }, // >2h ago
    {
      decryptAuthJsonImpl: () => {
        decryptCalled = true;
        return '{"tokens":{"account_id":"acct-stale"}}';
      },
      probeCodexAuthJsonImpl: () => ({
        source: "codex",
        account_id: "acct-stale",
        status: "ok",
        windows: { "5h": { remaining_percent: 50 }, "1week": null },
      }),
      upsertAuthPoolQuotaImpl: async () => {},
      authPoolQuotaLatestForEntryImpl: async () => ({
        source: "codex",
        account_id: "acct-stale",
        status: "ok",
        reported_at: "2026-06-12T00:40:00Z",
      }),
      nowImpl: () => now,
    }
  );

  assert.equal(decryptCalled, true);
  assert.equal(result.skipped_cloud_probe, undefined);
});

test("processAuthPoolEntry keeps codex auths with missing quota details in the pool", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const quotaReports = [];
  const deletions = [];

  const result = await processAuthPoolEntry(
    {
      source: "codex",
      account_id: "acct-missing-quota",
      email: "lili.zhang@stardust.ai",
      plan_name: "Pro Lite",
    },
    {
      decryptAuthJsonImpl: () => '{"tokens":{"account_id":"acct-missing-quota"}}',
      probeCodexAuthJsonImpl: () => ({
        source: "codex",
        account_id: "acct-missing-quota",
        email: "lili.zhang@stardust.ai",
        plan_name: "Pro Lite",
        status: "error",
        error: "token_count event was present but missing quota details",
        windows: { "5h": null, "1week": null },
      }),
      upsertAuthPoolQuotaImpl: async (report) => {
        quotaReports.push(report);
      },
      deleteAuthPoolEntryImpl: async (payload) => {
        deletions.push(payload);
        return { deleted: true, ...payload };
      },
      authPoolQuotaLatestForEntryImpl: async () => null,
    }
  );

  assert.equal(result.deleted_from_auth_pool, undefined);
  assert.equal(result.status, "error");
  assert.equal(deletions.length, 0);
  assert.equal(quotaReports.length, 1);
  assert.equal(quotaReports[0].error, "token_count event was present but missing quota details");
});

test("processAuthPoolEntry deletes codex auths when refreshed metadata shows Free plan", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const authWrites = [];
  const quotaReports = [];
  const deletions = [];

  const result = await processAuthPoolEntry(
    {
      source: "codex",
      account_id: "acct-free",
      email: "derekz@stardust.ai",
      plan_name: "Pro Lite",
    },
    {
      decryptAuthJsonImpl: () => '{"tokens":{"account_id":"acct-free"}}',
      probeCodexAuthJsonImpl: () => ({
        source: "codex",
        account_id: "acct-free",
        email: "derekz@stardust.ai",
        plan_name: "Pro Lite",
        status: "error",
        error: "token_count event was present but missing quota details",
        windows: { "5h": null, "1week": null },
        refresh_capture: {
          delta: { refreshed: true },
          refreshed_metadata: { plan_name: "Free" },
          refreshed_auth_json: '{"tokens":{"account_id":"acct-free"}}',
        },
      }),
      upsertAuthPoolEntryImpl: async (entry) => {
        authWrites.push(entry);
        return { deduplicated: false };
      },
      upsertAuthPoolQuotaImpl: async (report) => {
        quotaReports.push(report);
      },
      deleteAuthPoolEntryImpl: async (payload) => {
        deletions.push(payload);
        return { deleted: true, ...payload };
      },
      authPoolQuotaLatestForEntryImpl: async () => null,
    }
  );

  assert.equal(result.deleted_from_auth_pool, true);
  assert.equal(result.delete_reason, "free_plan");
  assert.equal(authWrites.length, 0);
  assert.equal(quotaReports.length, 1);
  assert.equal(quotaReports[0].refresh_capture.refreshed_auth_json, undefined);
  assert.deepEqual(deletions, [{ source: "codex", accountId: "acct-free" }]);
});

test("processAuthPoolEntry deletes codex auths after consecutive 401 probes", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const quotaReports = [];
  const deletions = [];

  const result = await processAuthPoolEntry(
    {
      source: "codex",
      account_id: "acct-401",
      email: "mrderekzen@gmail.com",
      plan_name: "Pro Lite",
    },
    {
      decryptAuthJsonImpl: () => '{"tokens":{"account_id":"acct-401"}}',
      probeCodexAuthJsonImpl: () => ({
        source: "codex",
        account_id: "acct-401",
        email: "mrderekzen@gmail.com",
        plan_name: "Pro Lite",
        status: "error",
        error: "auth failed (401 unauthorized)",
        windows: { "5h": null, "1week": null },
      }),
      authPoolQuotaLatestForEntryImpl: async () => ({
        source: "codex",
        account_id: "acct-401",
        email: "mrderekzen@gmail.com",
        plan_name: "Pro Lite",
        status: "error",
        error: "auth failed (401 unauthorized)",
        windows: { "5h": null, "1week": null },
      }),
      upsertAuthPoolQuotaImpl: async (report) => {
        quotaReports.push(report);
      },
      deleteAuthPoolEntryImpl: async (payload) => {
        deletions.push(payload);
        return { deleted: true, ...payload };
      },
    }
  );

  assert.equal(result.deleted_from_auth_pool, true);
  assert.equal(result.delete_reason, "continuous_401");
  assert.equal(quotaReports.length, 1);
  assert.equal(quotaReports[0].error, "auth failed (401 unauthorized)");
  assert.deepEqual(deletions, [{ source: "codex", accountId: "acct-401" }]);
});

test("processAuthPoolEntry keeps first 401 probe in the pool", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const quotaReports = [];
  const deletions = [];

  const result = await processAuthPoolEntry(
    {
      source: "codex",
      account_id: "acct-first-401",
      email: "mrderekzen@gmail.com",
      plan_name: "Pro Lite",
    },
    {
      decryptAuthJsonImpl: () => '{"tokens":{"account_id":"acct-first-401"}}',
      probeCodexAuthJsonImpl: () => ({
        source: "codex",
        account_id: "acct-first-401",
        email: "mrderekzen@gmail.com",
        plan_name: "Pro Lite",
        status: "error",
        error: "auth failed (401 unauthorized)",
        windows: { "5h": null, "1week": null },
      }),
      authPoolQuotaLatestForEntryImpl: async () => null,
      upsertAuthPoolQuotaImpl: async (report) => {
        quotaReports.push(report);
      },
      deleteAuthPoolEntryImpl: async (payload) => {
        deletions.push(payload);
        return { deleted: true, ...payload };
      },
    }
  );

  assert.equal(result.deleted_from_auth_pool, undefined);
  assert.equal(result.status, "error");
  assert.equal(quotaReports.length, 1);
  assert.equal(deletions.length, 0);
});

test("dedupeEntriesByAccount keeps the freshest session per account and marks the rest stale", async () => {
  const { dedupeEntriesByAccount } = await loadWorkerModule();
  const entries = [
    { source: "claude", account_id: "claude-lei", session_id: "newest", uploaded_at: "2026-06-12T14:24:08.664Z" },
    { source: "claude", account_id: "claude-lei", session_id: "mid", uploaded_at: "2026-06-12T06:16:29.254Z" },
    { source: "claude", account_id: "claude-lei", session_id: "oldest", uploaded_at: "2026-06-11T22:08:53.384Z" },
    { source: "claude", account_id: "claude-qpt", session_id: "q-new", uploaded_at: "2026-06-12T05:03:09.126Z" },
    { source: "claude", account_id: "claude-qpt", session_id: "q-old", uploaded_at: "2026-06-11T10:37:03.000Z" },
    { source: "claude", account_id: "claude-solo", session_id: "s1", uploaded_at: "2026-05-28T04:46:08.384Z" },
  ];

  const { canonical, stale } = dedupeEntriesByAccount(entries);

  // one canonical per distinct account, each the freshest upload
  assert.deepEqual(
    canonical.map((entry) => `${entry.account_id}:${entry.session_id}`).sort(),
    ["claude-lei:newest", "claude-qpt:q-new", "claude-solo:s1"]
  );
  // every other session is pruned
  assert.deepEqual(
    stale.map((entry) => `${entry.account_id}:${entry.session_id}`).sort(),
    ["claude-lei:mid", "claude-lei:oldest", "claude-qpt:q-old"]
  );
});

test("dedupeEntriesByAccount keys on source+account so a shared id across sources is not merged", async () => {
  const { dedupeEntriesByAccount } = await loadWorkerModule();
  const entries = [
    { source: "claude", account_id: "leizhang0121@gmail.com", session_id: "c", uploaded_at: "2026-06-12T00:00:00Z" },
    { source: "codex", account_id: "leizhang0121@gmail.com", session_id: "x", uploaded_at: "2026-06-12T00:00:00Z" },
  ];

  const { canonical, stale } = dedupeEntriesByAccount(entries);

  assert.equal(canonical.length, 2);
  assert.equal(stale.length, 0);
});

test("dedupeEntriesByAccount never merges or prunes entries without an account_id", async () => {
  const { dedupeEntriesByAccount } = await loadWorkerModule();
  const entries = [
    { source: "claude", account_id: "", session_id: "a", uploaded_at: "2026-06-12T00:00:00Z" },
    { source: "claude", account_id: null, session_id: "b", uploaded_at: "2026-06-11T00:00:00Z" },
  ];

  const { canonical, stale } = dedupeEntriesByAccount(entries);

  assert.equal(canonical.length, 2);
  assert.equal(stale.length, 0);
});

test("dedupeEntriesByAccount breaks uploaded_at ties deterministically by session_id", async () => {
  const { dedupeEntriesByAccount } = await loadWorkerModule();
  const sameInstant = "2026-06-12T14:24:08.664Z";
  const entries = [
    { source: "claude", account_id: "acct", session_id: "aaa", uploaded_at: sameInstant },
    { source: "claude", account_id: "acct", session_id: "zzz", uploaded_at: sameInstant },
  ];

  const first = dedupeEntriesByAccount(entries);
  const second = dedupeEntriesByAccount([...entries].reverse());

  assert.equal(first.canonical[0].session_id, "zzz");
  assert.equal(second.canonical[0].session_id, "zzz");
});

test("summarizePoolHealth aggregates per-source health and central-refresh outcomes", async () => {
  const { summarizePoolHealth } = await loadWorkerModule();
  const items = [
    { source: "codex", status: "ok" },
    { source: "codex", status: "error", error: "auth failed (401 unauthorized)" },
    { source: "codex", status: "error", error: "something transient" },
    { source: "codex", status: "ok", deleted_from_auth_pool: true }, // excluded from the snapshot
    { source: "codex", status: "skipped", error: null }, // refresh handoff pending: not probed, not an error
    { source: "claude", status: "ok", central_refresh: { attempted: true, ok: true } },
    { source: "claude", status: "error", error: "refresh_token_rejected", central_refresh: { attempted: true, ok: false, auth_rejected: true } },
  ];
  const health = summarizePoolHealth(items);
  assert.equal(health.codex.total, 4);
  assert.equal(health.codex.ok_count, 1);
  assert.equal(health.codex.hard_dead_count, 1);
  assert.equal(health.codex.other_err_count, 1);
  assert.equal(health.codex.skipped_count, 1);
  assert.equal(health.claude.total, 2);
  assert.equal(health.claude.ok_count, 1);
  assert.equal(health.claude.hard_dead_count, 1);
  assert.equal(health.claude.central_refresh_attempted, 2);
  assert.equal(health.claude.central_refresh_ok, 1);
  assert.equal(health.claude.central_refresh_rejected, 1);
});

test("probeClaudeAuthJson retires a rejected access token without shelling out to the CLI", async () => {
  const { probeClaudeAuthJson } = await loadWorkerModule();
  const authJsonText = JSON.stringify({ credentials: { claudeAiOauth: { accessToken: "dead-token" } } });
  let seen = null;

  // The usage endpoint's 401 is the one answer that means the token is dead.
  await assert.rejects(
    () =>
      probeClaudeAuthJson(authJsonText, {
        probeAccessImpl: async () => ({ ok: true, status: 200, rejected: false, lacks_inference: false }),
        probeUsageImpl: async (text) => {
          seen = text;
          return { ok: false, status: 401, rejected: true, reason: "access_token_rejected", windows: null };
        },
      }),
    /^Error: claude auth invalid \(authentication_error\)$/
  );
  assert.equal(seen, authJsonText);
});

// The usage endpoint only needs profile scope, so it cannot see a token that is useless for
// inference (claude-leizhang0121, 2026-09-17: usage ok all day, every borrower's inference 403).
test("probeClaudeAuthJson retires an access token that cannot do inference", async () => {
  const { probeClaudeAuthJson } = await loadWorkerModule();
  const authJsonText = JSON.stringify({ credentials: { claudeAiOauth: { accessToken: "profile-only" } } });
  let usageCalled = false;
  await assert.rejects(
    () =>
      probeClaudeAuthJson(authJsonText, {
        probeAccessImpl: async () => ({ ok: false, status: 403, rejected: false, lacks_inference: true }),
        probeUsageImpl: async () => {
          usageCalled = true;
          return { ok: true, rejected: false, status: 200, reason: null, windows: {} };
        },
      }),
    /^Error: claude access token lacks inference scope$/
  );
  assert.equal(usageCalled, false);
  const { isHardAuthError } = await import("../lib/auth-status.js");
  assert.equal(isHardAuthError("claude access token lacks inference scope"), true, "must drive the forced central refresh");
});

// Quota comes from /api/oauth/usage as JSON -- the endpoint Claude Code itself reads -- not from
// scraping `claude -p /usage`, whose text dropped its window lines on some runs (2026-09-05).
test("probeClaudeAuthJson reports the usage endpoint's windows as the account's quota", async () => {
  const { probeClaudeAuthJson } = await loadWorkerModule();
  const authJsonText = JSON.stringify({
    schema: "claude_credentials_v1",
    account_id: "claude-owner@example.com",
    email: "owner@example.com",
    name: "Owner Org",
    plan_name: "Max",
    auth_last_refresh: "1790708346219",
    credentials: { claudeAiOauth: { accessToken: "live-token" } },
  });
  const windows = {
    "5h": { used_percent: 9.4, remaining_percent: 90.6, window_minutes: 300, reset_at: "2026-09-06T02:00:00Z" },
    "1week": { used_percent: 7, remaining_percent: 93, window_minutes: 10080, reset_at: "2026-09-08T12:00:00Z" },
  };
  const report = await probeClaudeAuthJson(authJsonText, {
    probeAccessImpl: async () => ({ ok: true, status: 200, rejected: false, lacks_inference: false }),
    probeUsageImpl: async () => ({ ok: true, rejected: false, status: 200, reason: null, windows }),
    nowImpl: () => new Date("2026-09-06T00:30:00Z"),
  });
  assert.equal(report.status, "ok");
  assert.equal(report.error, null);
  assert.deepEqual(report.windows, windows);
  assert.equal(report.account_id, "claude-owner@example.com");
  assert.equal(report.email, "owner@example.com");
  assert.equal(report.plan_name, "Max");
  assert.equal(report.reported_at, "2026-09-06T00:30:00Z");
  assert.equal(report.usage_summary.probe_source, "oauth_usage_api");
});

test("probeClaudeAuthJson does not retire an account when the usage endpoint itself fails", async () => {
  const { probeClaudeAuthJson } = await loadWorkerModule();
  const authJsonText = JSON.stringify({ account_id: "claude-owner@example.com", credentials: { claudeAiOauth: { accessToken: "live-token" } } });

  // A 429 or a network blip is the endpoint having a bad day, not a dead account: the report says
  // what was observed and carries no quota, so the merge keeps the previous reading.
  const report = await probeClaudeAuthJson(authJsonText, {
    probeAccessImpl: async () => ({ ok: true, status: 200, rejected: false, lacks_inference: false }),
    probeUsageImpl: async () => ({ ok: false, rejected: false, status: 429, reason: "http_429", windows: null }),
  });
  assert.equal(report.status, "error");
  assert.equal(report.error, "claude usage probe failed (http_429)");
  assert.deepEqual(report.windows, { "5h": null, "1week": null });
  assert.equal(report.usage_summary.usage_probe.status, 429);
});

// The worker reads every pooled blob every cycle, which makes it the catch-up path for the
// token->account map: a token pooled before the map existed becomes resolvable one cycle after deploy.
test("processAuthPoolEntry records the decrypted token against its account every cycle", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const recorded = [];
  const blob = JSON.stringify({
    credentials: { claudeAiOauth: { accessToken: "POOLED_AT", refreshToken: "REAL_RT", expiresAt: Date.now() + 30 * 24 * 3600 * 1000 } },
  });
  await processAuthPoolEntry(
    { source: "claude", account_id: "acct-claude", uploader_email: "owner@stardust.ai" },
    {
      decryptAuthJsonImpl: () => blob,
      recordTokenFingerprintImpl: async (source, authJson, accountId) => { recorded.push([source, authJson, accountId]); },
      probeClaudeAuthJsonImpl: () => ({ source: "claude", account_id: "acct-claude", status: "ok", error: null, windows: { "5h": null, "1week": null } }),
      upsertAuthPoolQuotaImpl: async () => {},
      upsertAuthPoolEntryImpl: async () => ({ deduplicated: false }),
      authPoolQuotaLatestForEntryImpl: async () => null,
    }
  );
  assert.deepEqual(recorded, [["claude", blob, "acct-claude"]]);
});

function fakeJwt(expSeconds) {
  return `h.${Buffer.from(JSON.stringify({ exp: expSeconds })).toString("base64url")}.s`;
}

function codexBlob(expSeconds) {
  return JSON.stringify({
    tokens: { access_token: fakeJwt(expSeconds), refresh_token: "rt.1.REAL", id_token: fakeJwt(expSeconds), account_id: "acct" },
    last_refresh: "2026-11-01T00:00:00Z",
  });
}

test("the worker does not refresh a Codex entry whose access token has not expired", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const nowMs = Date.parse("2026-11-07T00:00:00Z");
  let refreshed = false;
  await processAuthPoolEntry(
    { source: "codex", account_id: "acct-fresh" },
    {
      nowImpl: () => new Date(nowMs),
      authPoolQuotaLatestForEntryImpl: async () => null,
      decryptAuthJsonImpl: async () => codexBlob(nowMs / 1000 + 5 * 60),
      refreshCodexTokenImpl: async () => {
        refreshed = true;
        return { ok: false };
      },
      probeCodexAuthJsonImpl: () => ({ status: "ok", windows: {} }),
      recordTokenFingerprintImpl: async () => {},
      upsertAuthPoolQuotaImpl: async () => {},
      atOnlyMode: true,
    },
  );
  assert.equal(refreshed, false, "5 minutes of life left is not expiry");
});

test("the worker refreshes a Codex entry whose access token has expired", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const nowMs = Date.parse("2026-11-07T00:00:00Z");
  let refreshed = false;
  await processAuthPoolEntry(
    { source: "codex", account_id: "acct-expired" },
    {
      nowImpl: () => new Date(nowMs),
      authPoolQuotaLatestForEntryImpl: async () => null,
      decryptAuthJsonImpl: async () => codexBlob(nowMs / 1000 - 3600),
      refreshCodexTokenImpl: async () => {
        refreshed = true;
        return { ok: false, auth_rejected: true };
      },
      probeCodexAuthJsonImpl: () => ({ status: "error", error: "x", windows: {} }),
      recordTokenFingerprintImpl: async () => {},
      upsertAuthPoolQuotaImpl: async () => {},
      atOnlyMode: true,
    },
  );
  assert.equal(refreshed, true);
});

test("the worker probes Codex with the refresh token stripped", async () => {
  const { processAuthPoolEntry } = await loadWorkerModule();
  const nowMs = Date.parse("2026-11-07T00:00:00Z");
  let probedBlob = null;
  await processAuthPoolEntry(
    { source: "codex", account_id: "acct-probe" },
    {
      nowImpl: () => new Date(nowMs),
      authPoolQuotaLatestForEntryImpl: async () => null,
      decryptAuthJsonImpl: async () => codexBlob(nowMs / 1000 + 3 * 24 * 3600),
      probeCodexAuthJsonImpl: (blob) => {
        probedBlob = blob;
        return { status: "ok", windows: {} };
      },
      recordTokenFingerprintImpl: async () => {},
      upsertAuthPoolQuotaImpl: async () => {},
    },
  );
  assert.ok(probedBlob, "the entry must be probed");
  assert.notEqual(JSON.parse(probedBlob).tokens.refresh_token, "rt.1.REAL", "the probe must not hold the real RT");
});
