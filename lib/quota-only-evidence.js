export const CODEX_QUOTA_ONLY_PHASE_AT = "2026-12-15T05:30:00Z";

// Quota endpoints authenticate a token but do not demonstrate inference availability. Evidence
// belongs to the pooled credential generation tested by the worker, and is bounded to one hour.
export function hasFreshQuotaOnlyAvailability(report, entry, now, maxAgeMs = 60 * 60 * 1000) {
  const evidence = report?.usage_summary?.availability_evidence;
  if (!evidence || evidence.status !== "ok" || !evidence.auth_digest || evidence.auth_digest !== entry?.digest) return false;
  const observed = Date.parse(evidence.reported_at || "");
  const current = Date.parse(now instanceof Date ? now.toISOString() : String(now || ""));
  return Number.isFinite(observed) && Number.isFinite(current) && current >= observed && current - observed < maxAgeMs;
}
