# Changelog

## 2026-12-21

### Fixed
- The hub read about 43M database rows a day, over twice what Turso's free plan allows, because the
  per-user spend queries behind every fetch-best call scanned all of `token_usage_15m` instead of the
  last few days. They now seek by index, and the all-users spend is read only while the pool is scarce
  (SYSTEM_DESIGN.md §4.1, §9b).

## 2026-12-15

### Fixed
- The Hub now requests a serialized probe workflow when cloud evidence goes stale, so quota-only
  clients do not depend solely on GitHub's delayed scheduled runs (SYSTEM_DESIGN.md §21).

## 2026-12-14

### Fixed
- Codex quota reads no longer wait for a model inference that can time out during capacity errors.
  Hub selection keeps quota-only readings separate from a completed cloud inference, bound to the
  current pooled credential; activation is phased and has a live switch (SYSTEM_DESIGN.md §3.3).
- A successful heartbeat whose quota payload the hub ignored is no longer displayed as “quota
  reported” (SYSTEM_DESIGN.md §3.7).

## 2026-12-10

### Removed
- The owner-repair handback. `fetch-best` no longer returns a caller's own invalidated upload as
  `repair_auth` ahead of every healthy replacement, and the guards no longer install it or pin it as
  `owner_relogin_required`. The pin made the guard return before asking the hub again, so two
  machines holding the same revoked Codex grant (stardust-GPU4 and a laptop, `algorithm@stardust.ai`)
  stayed without Codex until someone re-logged in by hand. A machine now fetches a healthy shared
  account the same cycle its own dies; the owner is still mailed to re-login (`SYSTEM_DESIGN.md` §12.1).
  `known_auth.json` files that still carry the old pin need no cleanup. With `require_contribution`
  ON, a person whose only upload died is refused like any other non-contributor.

## 2026-11-25

### Changed
- The hub moved from Vercel to Fly.io: `server.mjs` serves the API and pages at
  `https://quota-report-hub.fly.dev/`. Installed guards rewrite the old address in their config.
  Daily jobs run from `.github/workflows/daily-crons.yml`. Deploy is `fly deploy --ha=false`.

### Removed
- `vercel.json`, the `/api/data` router and `scripts/deploy_vercel.py`.

## 2026-11-24

### Fixed
- A cold serverless instance no longer re-runs the whole schema migration (67 database round trips)
  before its first query; it reads one stored fingerprint of the migration code. This was the largest
  share of the Vercel Active CPU that got the team paused (`SYSTEM_DESIGN.md` §4.1).
- A failing migration column change now fails the caller instead of being swallowed.

## 2026-11-08

### Fixed
- An account whose ChatGPT workspace is deactivated (`402 deactivated_workspace`) is no longer lent
  out. The Codex probe names it `WORKSPACE_DEACTIVATED_ERROR` (`lib/auth-status.js`) and
  `isPoolIneligible` (`lib/auth-pool.js`) excludes it. It is not an auth invalidation (the refresh
  token is intact), and the owner's own `repair_returned` path is unchanged.

## 2026-11-07

### Changed
- The hub refreshes a pooled Codex refresh token only after the pooled access token has expired
  (`hubRefreshDue`, `lib/refresh-timing.js`). A Codex upload is stored without a hub refresh, the
  worker probes Codex with the refresh token stripped, `refresh_current` and the worker refresh only
  expired entries, and the id_token precautionary refresh is gone.

### Removed
- `auth_pool_entries.refresh_handoff_state`, the owner-only handoff completion route, and the
  `local_refresh_handoff_pending` worker skip. The hub ignores `defer_codex_refresh`, which the Python
  client still sends until the separate client plan ships.
- Superseded plan `docs/superpowers/plans/2026-11-06-release-expired-refresh-handoff.md`.
