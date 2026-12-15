import { authPoolCurrentTokenFingerprint, authPoolEntry, authPoolTokenOwner, getFeatureFlag, upsertAuthPoolQuota, upsertReporterProbeHeartbeat } from "./db.js";
import { CLAUDE_EMAIL_UNAVAILABLE_ERROR, isAuthInvalidationError } from "./auth-status.js";
import { normalizeExhaustedUntil } from "./reports.js";
import { CODEX_QUOTA_ONLY_PHASE_AT } from "./quota-only-evidence.js";

function isHardInvalidation(payload) {
  return (
    payload?.status === "error" &&
    isAuthInvalidationError(payload?.error)
  );
}

function hasCompleteWindow(window) {
  return Boolean(
    window &&
    window.remaining_percent !== null &&
    window.remaining_percent !== undefined &&
    window.reset_at
  );
}

// A client Codex report is trustworthy when the weekly window is complete, when it is a hard
// invalidation, or when it reports exhausted_until (a limit-hit measured "unusable until T").
// Claude has no such gate here.
export function codexClientPayloadAccepted(payload) {
  if (!payload?.account_id) {
    return false;
  }
  if (isHardInvalidation(payload)) {
    return true;
  }
  return (
    payload?.status === "ok" &&
    (hasCompleteWindow(payload?.windows?.["1week"]) ||
      // A limit-hit probe measures "unusable until T" instead of windows; that is a complete,
      // trustworthy quota fact in its own right (§6.6). Shares normalizeExhaustedUntil with
      // sanitizeReport so the gate and the sanitizer can never disagree about what counts as a
      // valid timestamp. The complete-weekly branch above must stay too: old clients keep
      // sending fabricated zero-window pairs for at least one self-update cycle after this
      // ships, so both shapes are accepted during that mixed-fleet phasing (§17.3).
      normalizeExhaustedUntil(payload?.exhausted_until) !== null)
  );
}

// Normalize a client-reported quota payload into a stored report and persist it. Shared by the
// /api/auth/quota endpoint and the quota-bundled-with-upload path (/api/auth/upload) so both apply
// identical acceptance rules. Never throws on a merely-unacceptable payload — it returns a small
// result object instead, leaving HTTP-status decisions to the caller.
export async function ingestClientQuota({
  source,
  quotaPayload,
  reporterEmail,
  upsertImpl = upsertAuthPoolQuota,
  tokenOwnerImpl = authPoolTokenOwner,
  authPoolEntryImpl = authPoolEntry,
  currentTokenFingerprintImpl = authPoolCurrentTokenFingerprint,
  quotaOnlyEnabledImpl = () => getFeatureFlag("codex_quota_only_ingest", false),
  nowImpl = () => new Date(),
}) {
  if (!quotaPayload || typeof quotaPayload !== "object") {
    return { ok: false, reason: "missing_quota_payload" };
  }
  if (source === "codex" && quotaPayload?.usage_summary?.probe_kind === "quota_only" &&
      (nowImpl().getTime() < Date.parse(CODEX_QUOTA_ONLY_PHASE_AT) || !await quotaOnlyEnabledImpl())) {
    return { ok: true, ignored: true, reason: "quota_only_not_enabled" };
  }
  let payload = {
    ...quotaPayload,
    source,
    report_origin: "client",
    reporter_name: quotaPayload.reporter_name || reporterEmail,
    hostname: quotaPayload.hostname || "client-report",
  };
  if (!payload.account_id) {
    return { ok: false, reason: "missing_account_id" };
  }
  payload = await attributeByToken(payload, { tokenOwnerImpl, authPoolEntryImpl });
  if (await reportsOnSupersededToken(payload, { tokenOwnerImpl, currentTokenFingerprintImpl })) {
    return { ok: true, ignored: true, reason: "superseded_access_token", account_id: payload.account_id };
  }
  if (source === "codex" && !codexClientPayloadAccepted(payload)) {
    return { ok: true, ignored: true, reason: "quota_unavailable", account_id: payload.account_id };
  }
  await upsertImpl(payload);
  return { ok: true, account_id: payload.account_id };
}

// A dead token is a fact about that token. It is a fact about the account only while that token is
// the one the pool holds: once a newer generation has been uploaded or refreshed in, the old token's
// 401 is the expected end of a superseded credential, not the account dying. Codex makes this the
// common case -- whoever rotates a grant revokes the access tokens issued before it, and a machine
// that borrowed the previous generation keeps probing it until its next fetch. Measured
// 2026-09-21T22:05Z: xienxu's machine, still on bd@stardust.ai's 09-13 token, reported
// token_invalidated two hours after bd had been re-uploaded; the hub recorded a death, opened the
// invalidation clock, and told the owner to re-login a credential that was working.
// Only a token the pool has recorded can be judged; an unknown one is a machine's own login and its
// verdict stands.
async function reportsOnSupersededToken(payload, { tokenOwnerImpl, currentTokenFingerprintImpl }) {
  if (!isHardInvalidation(payload)) {
    return false;
  }
  const fingerprint = typeof payload.access_token_fingerprint === "string" ? payload.access_token_fingerprint.trim() : "";
  if (!fingerprint) {
    return false;
  }
  const owner = await tokenOwnerImpl(payload.source, fingerprint);
  if (!owner || owner.account_id !== payload.account_id) {
    return false;
  }
  const current = await currentTokenFingerprintImpl(payload.source, payload.account_id);
  return Boolean(current) && current !== fingerprint;
}

// The account a report is filed under is decided by the token that produced its numbers, not by the
// account the client names. The client cannot verify its own claim: claude's access token is opaque
// and /api/oauth/usage returns no identity, so its account_id is local bookkeeping, and bookkeeping
// drifts -- measured on claude-qpt0311@uw.edu, whose borrower filed another account's quota under it
// for ten days. The hub issued the token, so the hub knows whose it is.
//
// An unknown fingerprint is a credential the pool never held: the machine's own login. The claim is
// the only information there, and it stands. A mismatch is kept on the report itself rather than in
// a side table, so it is visible wherever the report is.
async function attributeByToken(payload, { tokenOwnerImpl, authPoolEntryImpl }) {
  const fingerprint = typeof payload.access_token_fingerprint === "string" ? payload.access_token_fingerprint.trim() : "";
  if (!fingerprint) {
    return payload;
  }
  const owner = await tokenOwnerImpl(payload.source, fingerprint);
  if (!owner || owner.account_id === payload.account_id) {
    return payload;
  }
  const entry = await authPoolEntryImpl(payload.source, owner.account_id);
  // The one error the client raises about not knowing its own identity is answered by resolving it:
  // the hub now knows the account (and its email), so a report whose only fault was that stays what
  // its numbers say it is. Any other error is about the token or the probe and is left alone.
  const identityHealed = payload.status === "error" && payload.error === CLAUDE_EMAIL_UNAVAILABLE_ERROR;
  return {
    ...payload,
    account_id: owner.account_id,
    email: entry?.email ?? null,
    name: entry?.name ?? null,
    plan_name: entry?.plan_name ?? null,
    ...(identityHealed ? { status: "ok", error: null } : {}),
    usage_summary: {
      ...(payload.usage_summary && typeof payload.usage_summary === "object" ? payload.usage_summary : {}),
      identity: {
        claimed_account_id: payload.account_id,
        resolved_account_id: owner.account_id,
        resolved_by: "token_fingerprint",
      },
    },
  };
}

const HEARTBEAT_ERROR_MAX_LENGTH = 500;

// A heartbeat is deliberately much cheaper to accept than a quota report: it carries no quota
// numbers, so there is nothing to validate against and nothing it can corrupt. The only thing that
// matters is that it is attributable to a machine, which is why a reporter identity is the sole
// hard requirement.
const HEARTBEAT_DIAGNOSTICS_MAX_LENGTH = 4000;

function serializeClientJson(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const text = JSON.stringify(value);
  return text.length <= HEARTBEAT_DIAGNOSTICS_MAX_LENGTH ? text : null;
}

export function normalizeReporterHeartbeat({ source, heartbeat, reporterEmail }) {
  if (!heartbeat || typeof heartbeat !== "object") {
    return { ok: false, reason: "missing_heartbeat" };
  }
  const reporterName = String(heartbeat.reporter_name || "").trim();
  const hostname = String(heartbeat.hostname || "").trim();
  if (!reporterName && !hostname) {
    return { ok: false, reason: "missing_reporter_identity" };
  }
  const status = heartbeat.status === "error" ? "error" : "ok";
  const error = status === "error"
    ? String(heartbeat.error || "probe failed").trim().slice(0, HEARTBEAT_ERROR_MAX_LENGTH)
    : null;
  return {
    ok: true,
    heartbeat: {
      source: String(source),
      reporter_name: reporterName || hostname,
      hostname: hostname || null,
      hub_user_email: reporterEmail || null,
      reporter_id: heartbeat.reporter_id ? String(heartbeat.reporter_id).trim().slice(0, 64) || null : null,
      last_run_at: heartbeat.last_run_at || new Date().toISOString(),
      status,
      error,
      account_id: heartbeat.account_id ? String(heartbeat.account_id) : null,
      client_version: heartbeat.client_version ? String(heartbeat.client_version) : null,
      client_sha: heartbeat.client_sha ? String(heartbeat.client_sha) : null,
      // Tri-state on purpose. null is "this client is too old to say", which is not the same claim
      // as "its updater failed" -- collapsing them would make every pre-2.4.0 machine look broken
      // and hide the ones that actually are.
      self_update_ok: typeof heartbeat.self_update_ok === "boolean" ? heartbeat.self_update_ok : null,
      self_update_checked_at: heartbeat.self_update_checked_at
        ? String(heartbeat.self_update_checked_at)
        : null,
      self_update_error: heartbeat.self_update_error
        ? String(heartbeat.self_update_error).trim().slice(0, HEARTBEAT_ERROR_MAX_LENGTH)
        : null,
      access_token_fingerprint: heartbeat.access_token_fingerprint ? String(heartbeat.access_token_fingerprint).trim() : null,
      // The quota bucket this reporter's codex read. Kept because a report about any bucket but the
      // plan's carries no windows and never reaches the event log; without this the only machines
      // whose readings were being discarded would also be the only ones we could not see.
      meter_limit_id: heartbeat.meter_limit_id ? String(heartbeat.meter_limit_id).trim().slice(0, 64) : null,
      // The client's account of why it cannot name its own account. Stored as a JSON string for a
      // human to read with SQL, never interpreted: a cap keeps a misbehaving client from filling
      // the row, and an object that will not fit is dropped rather than cut into invalid JSON.
      diagnostics_json: serializeClientJson(heartbeat.diagnostics),
      // Why the machine's 15-minute schedule is missing and could not be reinstalled, same storage
      // rules. An unscheduled guard reports only when someone runs it by hand, so this is often the
      // one message in weeks that explains the silence around it.
      scheduler_json: serializeClientJson(heartbeat.scheduler),
    },
  };
}

export async function ingestReporterHeartbeat({
  source,
  heartbeat,
  reporterEmail,
  upsertImpl = upsertReporterProbeHeartbeat,
  tokenOwnerImpl = authPoolTokenOwner,
  authPoolEntryImpl = authPoolEntry,
}) {
  const normalized = normalizeReporterHeartbeat({ source, heartbeat, reporterEmail });
  if (!normalized.ok) {
    return normalized;
  }
  // Same rule as the quota report: the machine's account is whatever token it is running, decided
  // by the hub that issued it -- not the name the machine's own drifting identity record supplies.
  const { access_token_fingerprint: fingerprint, ...row } = normalized.heartbeat;
  const owner = fingerprint ? await tokenOwnerImpl(row.source, fingerprint) : null;
  const resolved = owner ? { ...row, account_id: owner.account_id } : row;
  await upsertImpl(resolved);
  // Tell the machine whose token it runs. A claude install leaves the CLI's own identity record
  // untouched, so the machine's only way to name its account is the binding it kept when the token
  // was installed -- and that binding can be lost (xienxu, 2026-10-17). The hub never loses it: it
  // issued the token. Answering with the account is what lets such a machine repair itself, and it
  // discloses nothing the caller lacks: it had to hold the token to present its fingerprint.
  const entry = owner ? await authPoolEntryImpl(row.source, owner.account_id) : null;
  const tokenIdentity = owner
    ? { account_id: owner.account_id, email: entry?.email ?? null, name: entry?.name ?? null }
    : null;
  return {
    ok: true,
    reporter_name: resolved.reporter_name,
    status: resolved.status,
    account_id: resolved.account_id,
    token_identity: tokenIdentity,
  };
}
