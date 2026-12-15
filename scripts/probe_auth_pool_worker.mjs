import { writeFileSync, mkdtempSync, rmSync } from "node:fs";
import { hostname, tmpdir } from "node:os";
import { join } from "node:path";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { fileURLToPath } from "node:url";
import { hasFreshQuotaOnlyAvailability } from "../lib/quota-only-evidence.js";
import {
  authPoolEntries,
  authPoolEntry,
  authPoolQuotaLatestForEntry,
  claimAuthPoolRefreshLease,
  deleteAuthPoolEntry,
  deleteAuthPoolEntryRow,
  getFeatureFlag,
  recomputePoolScarcity,
  recordAuthPoolRefreshAttempt,
  recordAuthPoolTokenFingerprint,
  recordPoolHealthSnapshot,
  releaseAuthPoolRefreshLease,
  upsertAuthPoolEntry,
  upsertAuthPoolQuota,
} from "../lib/db.js";
import { refreshSerializedAuthPoolEntry } from "../lib/auth-pool-refresh.js";
import { decryptAuthJson } from "../lib/auth-pool.js";
import { probeAuthJson } from "../lib/auth-pool-probe.js";
import { refreshClaudeToken, refreshCodexToken, applyRefreshToBlob, accessTokenMsUntilExpiry, claudeScopesFromAuthBlob, probeClaudeAccessToken } from "../lib/token-refresh.js";
import { CLAUDE_INFERENCE_SCOPE_MISSING_ERROR, isHardAuthError, refreshValidityFromReport } from "../lib/auth-status.js";
import { probeClaudeUsage } from "../lib/claude-usage.js";
import { hubRefreshDue } from "../lib/refresh-timing.js";
import { stripRefreshToken } from "../lib/fetch-best.js";

// Proactively refresh an access token (claude OR codex) once it is within this window of expiry.
// The cron nominally fires every ~15 min, but GitHub Actions can delay it; a 1-hour window keeps the
// served token comfortably alive across normal jitter. Unknown expiry (null) also triggers a refresh.
// One threshold for both sources keeps the refresh path uniform — no per-source special casing.
const REFRESH_THRESHOLD_MS = 60 * 60 * 1000;

// Skip the cloud probe for an entry whose owner re-uploaded fresh auth within this window. A recent
// upload means the credential is alive and the client just reported its quota, so re-probing only
// ages the token for no new information. Entries quiet for longer than this — or with no prior
// report to fall back on — are still probed. The cron cycle re-evaluates this per entry every run.
const PROBE_STALE_MS = 60 * 60 * 1000;

function refreshTokenFromBlob(authJsonText, source) {
  try {
    const parsed = JSON.parse(authJsonText);
    if (source === "claude") return parsed?.credentials?.claudeAiOauth?.refreshToken || null;
    if (source === "codex") return parsed?.tokens?.refresh_token || null;
  } catch {
    return null;
  }
  return null;
}

// When disabled_refresh_token is on, the hub is the sole refresher (borrowers hold a stripped RT), so
// proactively rotate any near-expiry access token — claude or codex alike — and persist the rotated
// tokens to the pool. Selective: only entries whose AT is within REFRESH_THRESHOLD_MS of expiry are
// refreshed; everything else returns { attempted: false } untouched (no RT replay, no needless rotation).
// Returns the (possibly refreshed) auth_json plus a small result for the run report.
async function refreshEntryIfNeeded(
  authJsonText,
  entry,
  source,
  {
    refreshTokenImpl,
    upsertAuthPoolEntryImpl,
    authPoolEntryImpl = null,
    claimLeaseImpl = null,
    releaseLeaseImpl = null,
    recordAttemptImpl = null,
    nowImpl,
    force = false,
  },
) {
  const now = nowImpl().getTime();
  const msLeft = accessTokenMsUntilExpiry(authJsonText, source, now);
  if (!force && !hubRefreshDue(source, msLeft, REFRESH_THRESHOLD_MS)) {
    return { authJsonText, result: { attempted: false } };
  }
  const refreshToken = refreshTokenFromBlob(authJsonText, source);
  if (!refreshToken) {
    return { authJsonText, result: { attempted: false, reason: "no_refresh_token" } };
  }
  // Claude refreshes carry the credential's own scopes: the narrow `user:inference` default mints an
  // 8-hour access token where the full set mints a 30-day one, and a short token means the pool has
  // to rotate (and risk orphaning a custodian) ~90x more often. Codex takes no scope argument.
  const refreshAuthBlob = async (blobText) => {
    const result = source === "claude"
      ? await refreshTokenImpl(refreshToken, claudeScopesFromAuthBlob(blobText))
      : await refreshTokenImpl(refreshToken);
    if (!result.ok) return { attempted: true, ...result };
    return {
      ok: true,
      attempted: true,
      auth_json: applyRefreshToBlob(blobText, source, result, now),
    };
  };
  const serialized = await refreshSerializedAuthPoolEntry({
    source,
    accountId: entry.account_id,
    authJson: authJsonText,
    // Unit-level callers use their supplied entry as the canonical snapshot; main passes the DB
    // re-read so a queued worker item cannot present an RT another hub route has already replaced.
    loadCurrentAuthJson: authPoolEntryImpl
      ? async () => {
          const current = await authPoolEntryImpl(source, entry.account_id);
          return current ? decryptAuthJson(current) : null;
        }
      : async () => authJsonText,
    claimLease: claimLeaseImpl || (async () => ({ claimed: true, reason: null })),
    releaseLease: releaseLeaseImpl || (async () => {}),
    recordAttempt: recordAttemptImpl,
    path: "worker",
    now: () => now,
    refreshAuthBlob,
    persistRefreshedAuth: async (refreshedAuthJson) => upsertAuthPoolEntryImpl({
      source,
      auth_json: refreshedAuthJson,
      uploader_email: entry.uploader_email || null,
      // A refresh write-back rotates the token but is not a new upload — keep the original uploader's
      // machine so the dashboard doesn't reattribute the entry to "github-actions".
      reporter_name: entry.reporter_name || "actions@github-actions",
      hostname: entry.hostname || "github-actions",
    }),
  });
  if (!serialized.ok) {
    return {
      authJsonText,
      result: serialized.attempted
        ? {
            attempted: true,
            ok: false,
            auth_rejected: serialized.auth_rejected,
            status: serialized.status,
            provider_error_code: serialized.provider_error_code ?? null,
          }
        : serialized,
    };
  }
  return { authJsonText: serialized.auth_json, result: { attempted: true, ok: true, forced: Boolean(force) } };
}

function probeCodexAuthJson(authJsonText) {
  const tempDir = mkdtempSync(join(tmpdir(), "quota-report-codex-"));
  const authBlobPath = join(tempDir, "auth.json");
  writeFileSync(authBlobPath, authJsonText, "utf8");
  try {
    const result = spawnSync(
      "python3",
      [join(process.cwd(), "scripts/probe_codex_auth_blob.py"), "--auth-blob-path", authBlobPath],
      {
        cwd: process.cwd(),
        encoding: "utf8",
      }
    );
    if (result.status !== 0) {
      throw new Error((result.stderr || result.stdout || "codex cloud probe failed").trim());
    }
    return JSON.parse(result.stdout);
  } finally {
    rmSync(tempDir, { recursive: true, force: true });
  }
}

// Claude quota comes from /api/oauth/usage -- the endpoint Claude Code itself reads -- with the pooled
// access token, in one request. It is also the one place a dead token announces itself: a 401. The
// previous source, scraping "Current session: N% used" out of `claude -p /usage`, was not a contract:
// CLI 2.1.260 prints a usage-behaviour breakdown with no window lines on some runs, and 10 of 36 probes
// of a healthy account came back "no usage windows" and flipped its row to error (2026-09-05).
// Plan B -- driving the interactive UI -- stays behind PROBE_CLAUDE_MODE=tui for the day the endpoint
// changes shape; it is a deliberate switch, never an automatic fallback, because it costs an inference
// turn and registers a session against the pooled account.
//
// The usage endpoint accepts a token with profile scope alone, so it cannot say whether the token can
// do what borrowers borrow it for. The inference-scope check runs first, and a refusal takes the same
// forced-refresh path as a 401 (claude-leizhang0121, 2026-09-17: usage ok, every inference call 403).
export async function probeClaudeAuthJson(authJsonText, { probeAccessImpl = probeClaudeAccessToken, probeUsageImpl = probeClaudeUsage, nowImpl = () => new Date() } = {}) {
  const access = await probeAccessImpl(authJsonText);
  if (access?.lacks_inference) {
    throw new Error(CLAUDE_INFERENCE_SCOPE_MISSING_ERROR);
  }
  const usage = await probeUsageImpl(authJsonText);
  if (usage?.rejected) {
    // Exact string from AUTH_INVALIDATION_ERRORS: it is what drives the force-refresh path below.
    throw new Error("claude auth invalid (authentication_error)");
  }
  if (process.env.PROBE_CLAUDE_MODE === "tui") {
    return probeClaudeAuthJsonViaTui(authJsonText);
  }
  const blob = JSON.parse(authJsonText);
  const report = {
    source: "claude",
    hostname: "github-actions",
    reporter_name: `actions@${hostname()}`,
    reported_at: nowImpl().toISOString().replace(/\.\d{3}Z$/, "Z"),
    account_id: blob.account_id,
    email: blob.email ?? null,
    name: blob.name ?? null,
    plan_name: blob.plan_name ?? null,
    auth_path: null,
    auth_last_refresh: blob.auth_last_refresh ?? null,
    model_context_window: null,
    usage_summary: { probe_source: "oauth_usage_api", usage_probe: { status: usage.status ?? null, reason: usage.reason ?? null } },
  };
  if (usage.ok) {
    return { ...report, status: "ok", error: null, windows: usage.windows };
  }
  // A throttled or unreachable endpoint is a probe that produced nothing, not a verdict on the account.
  // Say what was observed; the merge keeps the previous quota for a worker soft-fail.
  return { ...report, status: "error", error: `claude usage probe failed (${usage.reason})`, windows: { "5h": null, "1week": null } };
}

function probeClaudeAuthJsonViaTui(authJsonText) {
  const tempDir = mkdtempSync(join(tmpdir(), "quota-report-claude-"));
  const authBlobPath = join(tempDir, "auth.json");
  writeFileSync(authBlobPath, authJsonText, "utf8");
  try {
    const result = spawnSync(
      "python3",
      [join(process.cwd(), "scripts/probe_claude_auth_blob.py"), "--auth-blob-path", authBlobPath],
      { cwd: process.cwd(), encoding: "utf8" }
    );
    if (result.status !== 0) {
      throw new Error((result.stderr || result.stdout || "claude cloud probe failed").trim());
    }
    return JSON.parse(result.stdout);
  } finally {
    rmSync(tempDir, { recursive: true, force: true });
  }
}

function failureReport(entry, error) {
  return {
    source: entry.source,
    report_origin: "worker",
    hostname: "github-actions",
    reporter_name: "actions@github-actions",
    reported_at: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
    account_id: entry.account_id,
    email: entry.email || null,
    name: entry.name || null,
    plan_name: entry.plan_name || null,
    auth_path: null,
    auth_last_refresh: entry.auth_last_refresh || null,
    status: "error",
    error: String(error?.message || error || "cloud probe failed").slice(0, 1200),
    model_context_window: null,
    windows: { "5h": null, "1week": null },
    usage_summary: {
      probe_source: "github_actions_worker",
    },
  };
}

// The central refresh's outcome rides on the report as evidence. refresh_validity is derived from it
// on the hub (auth-status.js), so a rejection keeps the refresh-token verdict "rejected" and a success
// lifts it -- while status/error stay what the access-token probe said. Nothing is attached when no
// refresh was attempted, so a plain probe report is unchanged.
function withCentralRefreshEvidence(report, centralRefreshResult) {
  if (!centralRefreshResult?.attempted || !report) {
    return report;
  }
  return {
    ...report,
    usage_summary: {
      ...(report.usage_summary || {}),
      central_refresh: centralRefreshResult,
    },
  };
}

// The probe runs the real Codex CLI against a copy of the stored blob, and that CLI can rotate the
// refresh token on its own. The capture that says so (`refresh_capture.delta`) never survives to the
// stored report -- sanitizeReport drops it -- so a rotation inside a probe was invisible: the only
// trace was a moved `auth_last_refresh`, and a rotation that failed to write back left no trace at
// all. Surfacing the one boolean settles whether the hub's own probes are spending grants.
function withProbeRefreshEvidence(report) {
  const delta = report?.refresh_capture?.delta;
  if (!delta) {
    return report;
  }
  return {
    ...report,
    usage_summary: {
      ...(report.usage_summary || {}),
      codex_probe_refresh: { refreshed: Boolean(delta.refreshed) },
    },
  };
}

function withoutSensitiveRefreshCapture(report) {
  if (!report?.refresh_capture) {
    return report;
  }
  const refreshCapture = { ...report.refresh_capture };
  delete refreshCapture.refreshed_auth_json;
  return {
    ...report,
    refresh_capture: refreshCapture,
  };
}

function isFreePlan(value) {
  return String(value || "").trim().toLowerCase() === "free";
}

function isAuthFailed401(report) {
  return report?.error === "auth failed (401 unauthorized)";
}

function isAccountIdMigrated(entry, report) {
  // Detect when a probe returns a different account_id than the pool entry,
  // which happens when canonicalCodexAccountId switched UUID→email format.
  return (
    entry.source === "codex" &&
    report?.account_id &&
    report.account_id !== entry.account_id &&
    report.account_id === entry.email
  );
}

function shouldDeleteUnusableAuthPoolEntry(entry, report, previousReport = null) {
  if (entry.source !== "codex") {
    return false;
  }
  if (isFreePlan(entry.plan_name) || isFreePlan(report?.plan_name) || isFreePlan(report?.refresh_capture?.refreshed_metadata?.plan_name)) {
    return true;
  }
  if (isAuthFailed401(report) && isAuthFailed401(previousReport)) {
    return true;
  }
  // Old UUID-based entry where probe returns email-based account_id — the
  // email-based entry (or its upsert) covers this auth now.
  if (isAccountIdMigrated(entry, report)) {
    return true;
  }
  return false;
}

function deleteReason(entry, report, previousReport = null) {
  if (isFreePlan(entry.plan_name) || isFreePlan(report?.plan_name) || isFreePlan(report?.refresh_capture?.refreshed_metadata?.plan_name)) {
    return "free_plan";
  }
  if (isAuthFailed401(report) && isAuthFailed401(previousReport)) {
    return "continuous_401";
  }
  if (isAccountIdMigrated(entry, report)) {
    return "account_id_migrated";
  }
  return "unknown";
}

function parseDateMillis(value) {
  const millis = Date.parse(String(value || ""));
  return Number.isFinite(millis) ? millis : null;
}

function shouldSkipFreshClientQuotaReport(entry, previousReport, now = new Date()) {
  if (previousReport?.report_origin !== "client") {
    return false;
  }
  const reportedAt = parseDateMillis(previousReport.reported_at);
  if (reportedAt === null) {
    return false;
  }
  const ageMillis = now.getTime() - reportedAt;
  if (ageMillis < 0 || ageMillis >= 60 * 60 * 1000) {
    return false;
  }
  if (entry.auth_last_refresh && previousReport.auth_last_refresh !== entry.auth_last_refresh) {
    return false;
  }
  return true;
}

function entryRecentlyUpdated(entry, now = new Date()) {
  const uploadedAt = parseDateMillis(entry.uploaded_at);
  if (uploadedAt === null) {
    return false;
  }
  const ageMillis = now.getTime() - uploadedAt;
  return ageMillis >= 0 && ageMillis < PROBE_STALE_MS;
}

// Why this entry's probe can be skipped this cycle, or null if it must be probed. The cron cycle
// re-runs this per entry: we skip when the client already reported fresh quota, or when the owner
// re-uploaded fresh auth within PROBE_STALE_MS. A brand-new entry (no prior report) is always probed
// so it gets a baseline quota reading. The recently-updated skip applies ONLY when the prior report
// was healthy (status ok): a previously-errored account that was just re-uploaded is a recovery, and
// must be re-probed promptly to clear the stale error and publish fresh quota — the client often
// cannot report quota right after a re-login (empty statusline snapshot / usage backoff).
function probeSkipReason(entry, previousReport, now = new Date()) {
  if (previousReport?.usage_summary?.probe_kind === "quota_only") {
    // Refresh before the one-hour selection deadline. Waiting for the exact expiry made a
    // 25-minute watchdog cadence miss the deadline on every third pass.
    return hasFreshQuotaOnlyAvailability(previousReport, entry, now, 20 * 60 * 1000) ? "fresh_client_quota_report" : null;
  }
  if (shouldSkipFreshClientQuotaReport(entry, previousReport, now)) {
    return "fresh_client_quota_report";
  }
  if (previousReport && previousReport.status === "ok" && entryRecentlyUpdated(entry, now)) {
    return "recently_updated";
  }
  return null;
}

function skippedProbeItem(entry, previousReport, skipReason, centralRefreshResult) {
  return {
    source: entry.source,
    account_id: entry.account_id,
    status: previousReport?.status ?? null,
    error: previousReport?.error ?? null,
    skipped_cloud_probe: true,
    skip_reason: skipReason,
    latest_reported_at: previousReport?.reported_at ?? null,
    refreshed_auth_written: false,
    refreshed_auth_result: null,
    central_refresh: centralRefreshResult,
  };
}

// The credential this entry holds was already refreshed once and came back still refused for
// inference. auth_last_refresh names the credential generation: a refresh or a new upload changes it.
function refreshAlreadyMintedWithoutInference(entry, previousReport) {
  return (
    previousReport?.usage_summary?.central_refresh?.minted_without_inference === true &&
    previousReport?.auth_last_refresh != null &&
    String(previousReport.auth_last_refresh) === String(entry?.auth_last_refresh)
  );
}

function shouldForceRefreshAfterAuthInvalid(entry, report, centralRefreshResult, atOnlyMode, previousReport = null) {
  return (
    atOnlyMode &&
    (entry.source === "claude" || entry.source === "codex") &&
    report?.status === "error" &&
    isHardAuthError(report.error) &&
    !centralRefreshResult?.attempted &&
    // A successful refresh revokes the access tokens borrowers hold. Repeating one that already minted
    // a token the provider refuses for inference buys nothing and costs every borrower their token,
    // every cycle, until some refresh happens to be refused.
    !refreshAlreadyMintedWithoutInference(entry, previousReport)
  );
}

export async function processAuthPoolEntry(
  entry,
  {
    decryptAuthJsonImpl = decryptAuthJson,
    probeAuthJsonImpl = probeAuthJson,
    probeCodexAuthJsonImpl = probeCodexAuthJson,
    probeClaudeAuthJsonImpl = probeClaudeAuthJson,
    upsertAuthPoolQuotaImpl = upsertAuthPoolQuota,
    upsertAuthPoolEntryImpl = upsertAuthPoolEntry,
    authPoolEntryImpl = null,
    claimLeaseImpl = null,
    releaseLeaseImpl = null,
    recordTokenFingerprintImpl = recordAuthPoolTokenFingerprint,
    recordAttemptImpl = recordAuthPoolRefreshAttempt,
    deleteAuthPoolEntryImpl = deleteAuthPoolEntry,
    authPoolQuotaLatestForEntryImpl = authPoolQuotaLatestForEntry,
    refreshClaudeTokenImpl = refreshClaudeToken,
    refreshCodexTokenImpl = refreshCodexToken,
    atOnlyMode = false,
    forceRefreshUnverified = false,
    nowImpl = () => new Date(),
  } = {}
) {
  const now = nowImpl();
  const previousReport = await authPoolQuotaLatestForEntryImpl({ source: entry.source, accountId: entry.account_id });
  const skipReason = probeSkipReason(entry, previousReport, now);
  const probeNeeded = skipReason === null;
  const verifyUnverified = forceRefreshUnverified && refreshValidityFromReport(previousReport) === "unverified";

  // Nothing to do this cycle: not probing and not in central-refresh mode. Skip before decrypt.
  if (!probeNeeded && !atOnlyMode && !verifyUnverified) {
    return skippedProbeItem(entry, previousReport, skipReason, null);
  }

  let report = null;
  let centralRefreshResult = null;
  let authJsonText = null;
  try {
    authJsonText = await decryptAuthJsonImpl(entry);
    // The worker is the one process that reads every pooled blob every cycle, so this is where the
    // token->account map catches up on tokens that never passed through the upsert hook -- those
    // pooled before the map existed, still held by borrowers, whose AT-only owners never re-upload.
    // Idempotent; known tokens are ignored.
    await recordTokenFingerprintImpl(entry.source, authJsonText, entry.account_id);
    if ((atOnlyMode || verifyUnverified) && (entry.source === "claude" || entry.source === "codex")) {
      const refreshTokenImpl = entry.source === "claude" ? refreshClaudeTokenImpl : refreshCodexTokenImpl;
      const refreshed = await refreshEntryIfNeeded(authJsonText, entry, entry.source, {
        refreshTokenImpl,
        upsertAuthPoolEntryImpl,
        authPoolEntryImpl,
        claimLeaseImpl,
        releaseLeaseImpl,
        recordAttemptImpl,
        nowImpl,
        force: verifyUnverified,
      });
      authJsonText = refreshed.authJsonText;
      centralRefreshResult = refreshed.result;
      // A rejected refresh used to end the cycle here with a synthetic error report. It no longer
      // does: the refresh token's death says nothing about whether the ACCESS token still works, and
      // an account whose RT is dead can carry a live 30-day token for weeks. The verdict travels on
      // the report as evidence (withCentralRefreshEvidence); the probe below decides the status.
    }
    if (!probeNeeded && !centralRefreshResult?.auth_rejected) {
      // Central refresh was evaluated above; the probe is the only part we defer for a fresh entry.
      // A rejection is never deferred: it has to be recorded this cycle, with the access token probed.
      return skippedProbeItem(entry, previousReport, skipReason, centralRefreshResult);
    }
    report =
      entry.source === "codex"
        ? probeCodexAuthJsonImpl(stripRefreshToken(authJsonText, "codex"))
        : entry.source === "claude"
          ? await probeClaudeAuthJsonImpl(authJsonText)
          : await probeAuthJsonImpl(entry.source, authJsonText);
    report = {
      ...report,
      report_origin: "worker",
    };
  } catch (error) {
    if (!probeNeeded && !centralRefreshResult?.auth_rejected) {
      return skippedProbeItem(entry, previousReport, skipReason, centralRefreshResult);
    }
    report = failureReport(entry, error);
  }
  if (shouldForceRefreshAfterAuthInvalid(entry, report, centralRefreshResult, atOnlyMode, previousReport) && authJsonText) {
    const refreshTokenImpl = entry.source === "claude" ? refreshClaudeTokenImpl : refreshCodexTokenImpl;
    const refreshed = await refreshEntryIfNeeded(authJsonText, entry, entry.source, {
      refreshTokenImpl,
      upsertAuthPoolEntryImpl,
      authPoolEntryImpl,
      claimLeaseImpl,
      releaseLeaseImpl,
      recordAttemptImpl,
      nowImpl,
      force: true,
    });
    authJsonText = refreshed.authJsonText;
    centralRefreshResult = refreshed.result;
    if (centralRefreshResult?.ok) {
      try {
        report =
          entry.source === "codex"
            ? probeCodexAuthJsonImpl(stripRefreshToken(authJsonText, "codex"))
            : await probeClaudeAuthJsonImpl(authJsonText);
        report = {
          ...report,
          report_origin: "worker",
        };
      } catch (error) {
        report = failureReport(entry, error);
      }
      if (entry.source === "claude" && report?.error === CLAUDE_INFERENCE_SCOPE_MISSING_ERROR) {
        // The grant itself cannot mint an inference token: only the owner re-logging in fixes that.
        // Recorded as a refused refresh, not a successful one -- the refresh produced nothing usable, and
        // a rejection is the verdict that stays sticky (mergeLatestReport) until a new upload or a
        // refresh that works. Pinned to the credential the refresh just wrote, so the next cycle
        // recognises it and does not spend another rotation on it.
        centralRefreshResult = { ...centralRefreshResult, ok: false, auth_rejected: true, minted_without_inference: true };
        report = { ...report, auth_last_refresh: JSON.parse(authJsonText)?.auth_last_refresh ?? report.auth_last_refresh };
      }
    }
  }
  report = withCentralRefreshEvidence(report, centralRefreshResult);
  report = withProbeRefreshEvidence(report);
  if (entry.source === "codex" && report?.usage_summary?.inference_succeeded === true && authJsonText) {
    // Bind the inference to the exact pooled blob tested, including a central refresh this cycle.
    // The entry already stores this digest; no token or refresh token is exposed by the evidence.
    report = { ...report, usage_summary: { ...report.usage_summary, inference_auth_digest: createHash("sha256").update(authJsonText).digest("hex") } };
  }
  if (shouldDeleteUnusableAuthPoolEntry(entry, report, previousReport)) {
    await upsertAuthPoolQuotaImpl(withoutSensitiveRefreshCapture(report));
    const deleteResult = await deleteAuthPoolEntryImpl({ source: entry.source, accountId: entry.account_id });
    return {
      source: entry.source,
      account_id: entry.account_id,
      status: report.status,
      error: report.error,
      deleted_from_auth_pool: Boolean(deleteResult?.deleted),
      delete_reason: deleteReason(entry, report, previousReport),
      refreshed_auth_written: false,
      refreshed_auth_result: null,
      central_refresh: centralRefreshResult,
    };
  }
  let refreshedAuthResult = null;
  const refreshCapture = report?.refresh_capture;
  if (entry.source === "codex" && refreshCapture?.delta?.refreshed && refreshCapture?.refreshed_auth_json) {
    refreshedAuthResult = await upsertAuthPoolEntryImpl({
      source: "codex",
      auth_json: refreshCapture.refreshed_auth_json,
      uploader_email: entry.uploader_email || null,
      // Refresh write-back, not a new upload — keep the original uploader's machine (see above).
      reporter_name: entry.reporter_name || "actions@github-actions",
      hostname: entry.hostname || "github-actions",
    });
  }
  await upsertAuthPoolQuotaImpl(withoutSensitiveRefreshCapture(report));

  return {
    source: entry.source,
    account_id: entry.account_id,
    status: report.status,
    error: report.error,
    refreshed_auth_written: Boolean(refreshedAuthResult && !refreshedAuthResult.deduplicated),
    refreshed_auth_result: refreshedAuthResult,
    central_refresh: centralRefreshResult,
  };
}

// Aggregate a worker run's per-entry results into one health row per source: how many auths are
// ok vs hard-dead (RT gone, needs owner re-login) vs other errors, plus central-refresh outcomes.
// Deleted entries are excluded (they're no longer in the pool). An entry the worker deliberately did
// not probe (skipped this cycle) is its own bucket: it says nothing about the account's health,
// and counting it as an error made a pool of mostly-healthy accounts read as 2/19 healthy.
export function summarizePoolHealth(items) {
  const bySource = {};
  for (const item of items) {
    if (!item || item.deleted_from_auth_pool) {
      continue;
    }
    const source = item.source || "unknown";
    const h = bySource[source] || (bySource[source] = {
      source,
      total: 0,
      ok_count: 0,
      hard_dead_count: 0,
      other_err_count: 0,
      skipped_count: 0,
      central_refresh_attempted: 0,
      central_refresh_ok: 0,
      central_refresh_rejected: 0,
    });
    h.total++;
    if (item.status === "ok") {
      h.ok_count++;
    } else if (item.status === "skipped") {
      h.skipped_count++;
    } else if (isHardAuthError(item.error, { includeNonRefresh: true })) {
      h.hard_dead_count++;
    } else {
      h.other_err_count++;
    }
    const refresh = item.central_refresh;
    if (refresh && refresh.attempted) {
      h.central_refresh_attempted++;
      if (refresh.ok) {
        h.central_refresh_ok++;
      } else if (refresh.auth_rejected) {
        h.central_refresh_rejected++;
      }
    }
  }
  return bySource;
}

// Collapse pool entries to one canonical session per (source, account_id), keeping the freshest
// by uploaded_at. Multiple sessions of one account each hold a refresh token from a different
// rotation generation of the SAME OAuth token family; centrally refreshing more than one of them
// makes the hub replay a superseded refresh token, which the provider treats as token reuse and
// answers by revoking the whole family — i.e. the death spiral the disabled_refresh_token kill
// switch was meant to stop, reintroduced inside the worker itself. We only ever process/refresh
// the canonical session and prune the rest. Rows with no account_id are always kept (each is its
// own group), so an unidentified entry can never swallow another.
export function dedupeEntriesByAccount(entries) {
  const groups = new Map();
  let anonymousSeq = 0;
  for (const entry of entries) {
    const accountId = entry?.account_id ? String(entry.account_id) : "";
    const key = accountId
      ? `${entry.source}\0${accountId}`
      : `${entry.source}\0__anon__\0${anonymousSeq++}`;
    const bucket = groups.get(key);
    if (bucket) bucket.push(entry);
    else groups.set(key, [entry]);
  }

  const canonical = [];
  const stale = [];
  for (const bucket of groups.values()) {
    if (bucket.length === 1) {
      canonical.push(bucket[0]);
      continue;
    }
    const ranked = bucket
      .map((entry, index) => ({ entry, index }))
      .sort((left, right) => {
        const leftAt = Date.parse(left.entry.uploaded_at || "") || 0;
        const rightAt = Date.parse(right.entry.uploaded_at || "") || 0;
        if (leftAt !== rightAt) return rightAt - leftAt; // freshest upload first
        const leftSession = String(left.entry.session_id || "");
        const rightSession = String(right.entry.session_id || "");
        if (leftSession !== rightSession) return leftSession < rightSession ? 1 : -1;
        return left.index - right.index;
      })
      .map((ranked) => ranked.entry);
    canonical.push(ranked[0]);
    for (const duplicate of ranked.slice(1)) stale.push(duplicate);
  }
  return { canonical, stale };
}

export async function main() {
  const allEntries = await authPoolEntries();
  const { canonical: entries, stale } = dedupeEntriesByAccount(allEntries);
  const atOnlyMode = await getFeatureFlag("disabled_refresh_token", false);
  const forceRefreshUnverified = process.env.FORCE_REFRESH_UNVERIFIED === "true";

  // Prune stale duplicate sessions before any refresh runs, so the worker never replays a
  // superseded refresh token of an account whose canonical session it is about to refresh.
  const prunedDuplicates = [];
  for (const entry of stale) {
    try {
      const result = await deleteAuthPoolEntryRow({
        source: entry.source,
        accountId: entry.account_id,
        sessionId: entry.session_id || "",
      });
      if (result?.deleted) {
        prunedDuplicates.push({ source: entry.source, account_id: entry.account_id, session_id: entry.session_id || "" });
      }
    } catch (error) {
      console.error("failed to prune duplicate auth pool entry:", error?.message || error);
    }
  }

  const items = [];
  for (const entry of entries) {
    items.push(await processAuthPoolEntry(entry, {
      atOnlyMode,
      forceRefreshUnverified,
      authPoolEntryImpl: async (source, accountId) => authPoolEntry(source, accountId),
      claimLeaseImpl: claimAuthPoolRefreshLease,
      releaseLeaseImpl: releaseAuthPoolRefreshLease,
    }));
  }

  const health = summarizePoolHealth(items);
  const capturedAt = new Date().toISOString();
  for (const snapshot of Object.values(health)) {
    try {
      await recordPoolHealthSnapshot({ ...snapshot, captured_at: capturedAt });
      // Recompute here rather than in the fetch path: the three-day query over quota events is
      // far too heavy to run per request, and this is the moment the numbers it reads just changed.
      await recomputePoolScarcity({ now: new Date(capturedAt) })
        .catch((error) => console.error("scarcity recompute failed:", error?.message || error));
    } catch (error) {
      console.error("failed to record pool health snapshot:", error?.message || error);
    }
  }

  console.log(
    JSON.stringify(
      { ok: true, count: items.length, pruned_duplicates: prunedDuplicates.length, atOnlyMode, forceRefreshUnverified, health, pruned: prunedDuplicates, items },
      null,
      2
    )
  );
}

const isDirectRun = process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1];

if (isDirectRun) {
  main().catch((error) => {
    console.error(error);
    process.exit(1);
  });
}
