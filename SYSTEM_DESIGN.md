# System Design — quota-report-hub

> **Scope.** This document is the technical "how it's built" companion to [`PRODUCT_DESIGN.md`](PRODUCT_DESIGN.md) (the "why/what"). It records the behaviour of every component and the reasoning behind the load-bearing decisions, and cites `file:line` for claims worth checking. Where behaviour is subtle or surprising, it is called out explicitly (see [§14 Sharp Edges](#14-sharp-edges--known-issues)).
>
> **This is the reference for all development in this repo** ([`AGENTS.md`](AGENTS.md)). Read the
> section covering the area you are about to change *before* changing it, and update this document
> in the same commit as any change to behaviour it describes. A section that no longer matches the
> code is worse than a missing one: the whole point is that a reader can trust it without re-deriving
> it from 20k lines. `file:line` citations drift as code moves — treat the surrounding prose as the
> claim and the citation as a hint.
>
> Last full reconciliation with the code: **2026-08-27**.

## Contents

| § | Section |
|---|---|
| [1](#1-what-the-system-is) | What the system is — the four tiers and the diagram |
| [2](#2-glossary) | Glossary |
| [3](#3-component-local-client-quota-guard) | Local client (the quota guard) |
| [4](#4-data-model) | Data model — Turso tables, Tigris blobs |
| [5](#5-encryption--storage-layering) | Encryption and storage layering |
| [6](#6-component-hub-api) | Hub API — endpoints, fetch-best, identity, availability, server, ingest |
| [6.8](#68-what-makes-a-claude-credential-usable) | What makes a claude credential usable — the inference-scope check |
| [7](#7-component-worker) | Worker — probe/refresh loop |
| [8](#8-ops-scripts) | Ops scripts |
| [9](#9-the-disabled_refresh_token-mechanism) | The `disabled_refresh_token` mechanism |
| [9b](#9b-the-premium-share-gate-libpremium-ratiojs) | Fetch policy: reporting, fair-share cap, supply, scarcity, phases |
| [10](#10-selection-algorithm) | Selection algorithm |
| [11](#11-token-refresh-architecture) | Token-refresh architecture |
| [12](#12-observability) | Observability |
| [12.1](#121-auth_pool_death_events-why-a-death-log-and-not-a-state-table) | `auth_pool_death_events` — why a death log and not a state table |
| [13](#13-configuration) | Configuration |
| [14](#14-sharp-edges--known-issues) | Sharp edges and known issues |
| [15](#15-end-to-end-flow-recap) | End-to-end flow recap |
| [16](#16-token-usage-pipeline) | Token usage pipeline (collector → ingest → query → retention) |
| [17](#17-repo-layout-tests-and-deploy) | Repo layout, tests, deploy |
| [18](#18-upload-exclusions-accounts-that-never-leave-the-machine) | Upload exclusions — accounts that never leave the machine |
| [19](#19-disabled-users) | Disabled users — off-boarding a member |
| [20](#20-owner-only-accounts) | Owner-only accounts — encrypted custody and owner recovery |
| [21](#21-probe-watchdog) | Probe watchdog — keep inference evidence fresh |

---

## 1. What the system is

`quota-report-hub` runs a **shared, encrypted pool of OpenAI Codex + Anthropic Claude subscription credentials** for a team. Members install a local "quota guard" that, every 15 minutes, measures each source's remaining quota and — when a member's own auth is throttled or dead — borrows a healthier credential from the pool. The hub stores credentials encrypted, reports per-account quota for a dashboard, and (in `disabled_refresh_token` mode) acts as the **sole refresher** of OAuth refresh tokens to stop a multi-machine "refresh-token death spiral."

### Token usage read model

Token analytics is an isolated read model, not part of auth selection or quota availability. Each local installation owns a private SQLite checkpoint database at `~/.agents/auth/token-usage.sqlite3` (`0600`). The first collector run fixes a 72-hour backfill cutoff. Subsequent runs discover only changed JSONL files and resume at acknowledged byte positions, with a 10-second cycle budget and a maximum of 400 aggregate rows per batch. A pending upload and its proposed file/counter/fingerprint checkpoint are committed locally only after server acknowledgement; retries reuse the same batch.

The hub is one long-running Node process on Fly.io (`server.mjs`, one machine in `sjc`), next to the Turso primary in AWS `us-west-2`, so a request's database round trips do not cross the country. It serves the static pages too.

Read-only token analytics requests do not run schema creation or migrations. Schema work remains on initialization/write paths, and API-token lookup plus its `last_used_at` touch share one database batch before the bounded analytics query batch.

Codex parsing uses structural `session_meta`, `turn_context`, and cumulative `token_count` fields. Canonical numeric fingerprints remove copied parent history, and counter resets start a new non-negative epoch. Claude parsing uses assistant message ID, raw model, timestamp, and final usage counters; repeated records update only the positive difference. No parser output contains conversation content.

Account attribution has two cases. An automatic guard switch inserts a prepared boundary before credential installation, reads the installed target back, then finalizes or cancels that boundary. Collector events are split at finalized boundaries. A manual switch has no exact boundary, so events read in that cycle use the account observed during the report. This is intentionally approximate and is not a billing ledger.
An unhealthy Claude probe has no reportable usage account unless it still carries an email-resolved identity. Diagnostic placeholders such as `claude-auth-unavailable` are therefore treated as unknown and never written as `model_account_id`; Claude usage is attached only to a successful probe, an email-verified account, or a verified switch target.

The authenticated ingestion API writes a receipt-gated `token_usage_15m` aggregate and reporter state in one batch. The query API reads indexed time ranges from 15-minute detail and, for daily queries, `token_usage_daily`. It returns only totals, trend, breakdown, and reporter freshness; trend and breakdown are capped. Each of those aggregates is also priced in dollars by the fetch gate's own cost expression, so what a reader sees on the page is the figure the gate acted on. No token usage query selects installation IDs, batch IDs, payload digests, file paths, logical record IDs, or fingerprints. Existing status, revision, quota, history, and auth-selection paths do not join token usage.

The independent page defaults to seven days/hour/Hub-user/Total with the provider filter set to Codex and lazily makes one authenticated query. Exact query plus auth-generation results are cached for five minutes and concurrent requests are deduplicated. Token rotation moves the successful result to the new auth generation. A stale old-token response cannot clear a newer login. Charts preserve missing-bucket gaps and expose exact values by keyboard and text; breakdown rows drill into Hub user, provider, model account, and raw model.

Detail ingestion and hourly queries are bounded to 90 days. The daily protected retention cron compacts at most seven old UTC dates atomically per run, deletes the compacted detail, and prunes old receipts. Reference full-scan sizing was 95 files/about 2.9 GB, 44.97 seconds, and about 54 MB peak memory; scheduled incremental work is byte-positioned and budgeted.

It is a four-tier system:

| Tier | Runtime | Code | Role |
|---|---|---|---|
| **Local client** ("quota guard") | Python, cron/launchd, per machine | `skills/quota-reporter/scripts/` | Probe local quota, sync auth to pool, borrow better auth, rotate |
| **Hub API** | Node on Fly.io, `server.mjs` | `api/**`, `lib/**` | Auth, pool read/write, quota ingest, selection, flags, email |
| **Data layer** | Turso (libsql/SQLite) + Tigris (S3-compatible) | `lib/db.js`, `lib/auth-blob-storage.js` | Metadata + pointers in DB; encrypted blobs in object storage |
| **Worker** | Node + Python, GitHub Actions cron (~15 min) | `scripts/probe_auth_pool_worker.mjs` + `scripts/probe_*_auth_blob.py` | Cloud-probe every pooled account, central refresh, health snapshots |
| **Dashboard** | Static HTML/JS | `index.html`, `users.html`, `login.html` | Read-only observability + admin flag toggle |

```
                       ┌─────────────────────────────────────────────┐
                       │           Hub API (server.mjs, Fly.io)       │
   ┌──────────┐  HTTPS │  /auth/{fetch-best,upload,quota,delete,...}  │
   │  Local   │◄──────►│  /admin/flags  /status  /users  /cron/...    │
   │  guard   │ Bearer │                                              │
   │ (Python) │        └───────┬───────────────────────────┬─────────┘
   └──────────┘                │ lib/db.js                 │ lib/auth-blob-storage.js
        ▲                      ▼                           ▼
        │ rotate         ┌───────────┐               ┌──────────────┐
        │ local auth     │  Turso    │  auth_blob_key│   Tigris     │
        │                │ (libsql)  │──────pointer─►│ object store │
        │                │ metadata+ │               │ encrypted    │
        │                │ quota+log │               │ auth blobs   │
        │                └─────┬─────┘               └──────┬───────┘
        │                      ▲                            │
   ┌────┴───────┐  decrypt &   │ snapshots / quota / prune  │ read blob
   │ Dashboard  │  probe       │                            ▼
   │ (static)   │        ┌─────┴──────────────────────────────────┐
   └────────────┘        │  GitHub Actions worker (cron ~15 min)   │
                         │  probe_auth_pool_worker.mjs             │
                         │   ├─ probe_codex_auth_blob.py (refresh) │
                         │   └─ probe_claude_auth_blob.py (scrape) │
                         └─────────────────────────────────────────┘
```

---

## 2. Glossary

- **Source** — `codex` or `claude`. Every credential, probe, and pool entry is scoped to one source.
- **Pool entry** — one encrypted auth blob + metadata for one account, keyed `(source, account_id)` (see [§4](#4-data-model)).
- **Uploader** — the Hub member authenticated on the most recent client upload. Tracked in `uploader_email`; internal worker refreshes retain it.
- **Borrower** — a member whose local quota is low and who fetches a replacement auth from the pool.
- **AT / RT** — OAuth **access token** (short-lived, used for API calls) / **refresh token** (long-lived, mints new ATs; rotates on use).
- **Refresh-token death spiral** — when N machines share one full credential, each refresh rotates the RT and invalidates the others' copies, cascading the whole token family to death. The motivating problem (see [§9](#9-the-disabled_refresh_token-mechanism)).
- **`disabled_refresh_token`** — the admin kill-switch flag. When ON: borrowers receive **access-token-only** blobs (RT stripped to a placeholder) and the hub becomes the **sole** RT custodian/refresher.
- **Hard-dead / hard invalidation** — an account whose RT is rejected: errors `auth invalidated (token_invalidated)`, `auth failed (401 unauthorized)`, `claude auth invalid (authentication_error)`, `claude auth email unavailable`. The latest uploader must re-login. (`lib/db.js:174-183`, `lib/auth-pool.js:202-212`)
- **Abuse-class error** — provider pushback on a *shared AT*: 429 / 403 / rate-limit / suspend / ban / abuse. Categorically distinct from RT death (`lib/abuse-errors.js`).

---

## 3. Component: Local client ("quota guard")

Code: `skills/quota-reporter/scripts/{quota_guard.py, quota_reporters.py, install_quota_guard.py, claude_statusline_probe.py, trigger_remote_probe.py}`.

### 3.1 Install & scheduling (`install_quota_guard.py`)
- Label `com.openai.quota-guard`, interval **900 s** (`install_quota_guard.py:27-28`).
- **macOS** → launchd LaunchAgent (`StartInterval=900`, `RunAtLoad`) (`:71-95`); **Linux** → two managed cron lines `@reboot` + `*/15 * * * *` tagged `# quota-guard-managed` (`:107-128`); **Windows** → Task Scheduler with 15-min repetition (`:145-226`).
- Config at `~/.agents/auth/quota-reporter.json`: `auth_pool_url`, `auth_pool_user_email`, `auth_pool_user_token` (`:40-53`).
- **Hub address.** The default is `https://quota-report-hub.fly.dev/`. The hub left Vercel on 2026-11-25; each guard run first rewrites a config that still names `quota-report-hub.vercel.app` (`move_config_off_retired_hub`), and reports it as `hub_move`. Self-update comes from GitHub, so this reaches machines that could not reach the old hub: one run downloads the code, the next one moves. A machine whose self-update is broken has to be edited or reinstalled by hand. Any other address is somebody's own hub and is not touched.
- **Logs.** All three schedulers append the run's stdout/stderr to `~/.agents/auth/quota-guard.log` / `quota-guard.error.log`, and nothing else ever shrinks them (one laptop's log reached 35 MB, 2026-11-02). Each guard cycle starts by trimming (`trim_guard_log`): a file over `GUARD_LOG_MAX_BYTES` (5 MB) is cut to its newest 2.5 MB, starting on a whole line, so a trim runs about once a month and the tail still covers weeks. The file is rewritten in place, not renamed, because launchd and cron hold it open in append mode for the running guard and would go on writing to an unlinked inode after a rename. Windows is not covered: PowerShell's `>>` holds the file open without write sharing, so the trim there fails, shows up as `Errors: trim_logs`, and the file stays as it is. No Windows reporter has sent a heartbeat in the past week (checked 2026-11-02).
- Installs a Claude **statusline hook** into `~/.claude/settings.json` running `claude_statusline_probe.py` every 60 s (`:56-68`).
- **Login**: browser loopback flow against `<hub>/login.html?callback=&state=` validated by a `state` nonce and a `127.0.0.1` callback (`:348-435`); falls back to emailed-token paste when headless (`:438-466`).

### 3.2 The guard cycle (`quota_guard.py` `run_guard` `:1471-1642`)
Each step is wrapped so one failure doesn't abort the cycle (`:305-318`). Order:
1. **Self-update** from GitHub `main` unless disabled (`:1645-1664`).
   The downloaded tarball is first checked so every member resolves under the temporary extraction
   directory and to be a plain file or directory (no symlinks, devices), then written out one member
   at a time. `extractall(filter="data")` is deliberately not used: the keyword needs Python 3.9.17+,
   and macOS's `/usr/bin/python3` is 3.9.6, where it raised `TypeError` and left that machine
   permanently unable to self-update (melody, 2026-10-20). Because the updater is itself the
   delivery channel for fixes, a client stuck this way can only be repaired by reinstalling by hand
   (`quota_guard.py` `unpack_skill_from_tarball`).
2. **Desktop launcher self-heal** — macOS recreates `~/Desktop/刷新code账号.command`; Windows recreates `~/Desktop/刷新code账号.lnk` and its adjacent batch runner. The launchers invoke this same guard script with `--force`, so a manual click uses the full normal cycle rather than a reduced account-switch path; `--force` only asks the hub to skip its rationing wait for the Codex fetch that cycle makes ([§9b](#9b-the-premium-share-gate-libpremium-ratiojs), "Forced fetch").
3. **Scheduler self-heal** — re-register launchd/cron if missing (`ensure_scheduler_registration`). When re-registration fails the run shows a toast and both heartbeats carry the reason (3.7, "Scheduler fault"); the run itself carries on.
4. **Probe Codex quota** — `probe_codex_quota` reads the usage endpoint without a model turn; the guard rechecks the local credential identity after the request before acting on the result (§3.3). The cloud worker still runs inference (§7.3).
5. **Probe Claude** — `probe_claude` (or a synthetic error if a custom ANTHROPIC provider is active).
6. **Sync to pool** (only if configured) — `sync_current_{codex,claude}_auth_pool` (digest-gated upload) + `report_current_quota_to_auth_pool`, which always sends a **probe heartbeat** and attaches the quota payload only when the hub would accept it (see 3.7). The hub stores a Codex full-RT upload without refreshing it (see §3.5 Codex refresh timing).
7. **Rotate** — `maybe_replace_{codex,claude}_auth` (`:1559-1588`).
8. **Codex app-server handoff** after auth changes. The guard never restarts an active or unidentified server after a fetch. On Linux, when the Desktop activity snapshot is absent, it queries the app-server control socket for the current account and all loaded thread states; Linux peer credentials bind that response to the exact user-owned process, checked again after the query. Unknown states, incomplete pagination, socket errors and process ambiguity block maintenance. A running account or workspace that differs from `auth.json` triggers reconciliation even without a newer file timestamp. Once the identified server is idle the guard uses the supported daemon restart, then the next cycle checks again. A fetch persists a credential-free pending marker, including when the same credential was already on disk; the marker survives busy cycles and is cleared after a successful idle restart and, for the Linux socket path, a matching account/workspace readback. A failed readback retains the marker for retry. Other systems continue to require the fresh exporter-bound idle snapshot. See §3.5 for token handoff ownership. The provider's `chatgptAuthTokens` login mode is unstable and requires the caller to handle token refresh, so the guard does not use it as an automatic hot-reload API.
9. **Notifications** (toasts) unless `--no-toast`. The uploaded-auth recovery check follows the
   pool's sticky refresh verdict (`usage_summary.central_refresh.auth_rejected` or the derived
   `refresh_validity.status=rejected`), even while the last access token still makes the row's
   top-level probe `status=ok`; waiting for that access token to die would suppress the only useful
   owner recovery window.

### 3.3 Reading/writing local auth (`quota_reporters.py`)
- **Codex local quota** (`codex_quota_read.py`): the guard reads `~/.codex/auth.json` and requests the provider's `GET /backend-api/wham/usage` with the access token and account id. This is the same provider endpoint the Codex app-server uses, but is an undocumented interface: schema changes fail closed to a probe error. A 20-second timeout, no redirects, bounded response and sanitized errors protect the cycle and credential. The response account id must match, each window must have a supported duration and valid percentage, with either a future reset or an unstarted 0%-used window without a reset. A weekly window is required locally; the existing hub ingest gate still requires a weekly reset to publish it. A 401 is an access-token rejection, not proof that the pool's refresh token is dead: the local guard requests another account without reporting hard invalidation. If no alternative exists, it keeps reporting the error; a same-account refresh is not assumed to fix a token whose expiry still appears distant. A changed local token after the request invalidates the reading.
- **Quota is not inference evidence.** Local reports carry `usage_summary.probe_kind=quota_only`; their fresh windows cannot clear a worker's error or establish that the pooled credential can run inference. The worker records whether its `codex exec` actually exited successfully and, only then, binds that evidence to the SHA-256 digest already stored for the exact pooled auth blob. Selection requires matching digest and evidence younger than one hour; missing, unsuccessful, stale or mismatched evidence waits for the worker. The dashboard uses the same test. A quota-only reading cannot suppress a needed worker probe; the worker re-probes after 20 minutes so the watchdog's 25-minute cadence renews evidence before the selection deadline. The access-token fingerprint remains ingest-only (§6.2); the stored blob digest already exists on the pool entry.
- **Phased release.** The Hub accepts `quota_only` reports only after `2026-12-15T05:30:00Z` and while `codex_quota_only_ingest` is enabled. The same flag gates the new worker-result selection rule; turning it off stops ingest and withholds already-stored quota-only rows until a worker replaces them. Deploy the Hub first, allow at least one 15-minute client cycle, then enable the flag after the phase time (§17.3). Legacy clients and cloud worker reports remain accepted throughout. On 2026-12-15 the production pool had 24 Codex quota rows, 15 most recently reported by clients: switching them all to quota-only without separate evidence could otherwise suppress the serial worker or lend unavailable accounts. Fixed comparison: `scripts/eval_quota_only_policy.mjs` gives baseline 8/8 eligible and candidate 2/8 eligible on the same eight synthetic cases; the six withheld cases lack a current completed inference on the exact pooled blob. This is a conservative selection change, not an estimate of live account availability.
- **Codex cloud inference** (`probe_codex`): the worker still runs `codex exec` in a temporary isolated `CODEX_HOME` with an environment blocklist. Its stdin is closed and its 120-second cap prevents the worker from hanging indefinitely. Probe homes older than twice that cap are swept on a later run because a terminated guard or worker cannot run cleanup. The worker's separate inference result must not be inferred from the mere presence of quota windows (§7.3).
- **Claude**: the desktop app's bundled Claude Code stores its OAuth credential in the desktop's encrypted `oauth:tokenCacheV2` (`~/Library/Application Support/Claude/config.json`, key in the `"Claude Safe Storage"` keychain item); the standalone CLI uses the direct `"Claude Code-credentials"` keychain item; non-darwin uses `~/.claude/.credentials.json`. **These are separate stores belonging to separate installations, and a Mac routinely has both.** `read_claude_oauth_credentials` therefore ranks the stores by content rather than by order (`claude_credential_rank`): a real — non-placeholder, non-empty — refresh token first, then the later access-token expiry, with a stable sort keeping the old tokenCache → keychain → file precedence among equals. The same real-token-first rule applies inside each encrypted token cache: a cache can contain several grants, and a high-scoring client/scope entry carrying the hub's placeholder must not shadow a lower-scoring entry that still holds the only rotatable token. Ranking by order alone let the desktop store win every read on 2026-09-12 while it held a credential the guard had itself stripped to access-token-only the day before; four consecutive `claude auth logout && claude auth login` runs in the terminal wrote the *other* store and were invisible here, so no working refresh token reached the pool and the account ended up with none anywhere ([§5.2](#52-single-entry-per-account) covers what the pool then did with the uploads). A real refresh token is the right tiebreak because it is the only thing that can mint further access tokens, and its presence is proof the record came from an actual login rather than from a hub serve or this guard's own strip. Writes go back to the same source when possible. When the desktop's token cache has no qualifying entry, the install and per-cycle AT-only seed can create one from `/api/oauth/profile` and set `lastKnownAccountUuid`. This makes the OAuth credential readable; it does not establish the independent Desktop web session or prove the App left its login screen (live verification and key shape in [AUTH_TOKENS §2](AUTH_TOKENS.md#2-claude-auth)). Claude account id = `claude-<email-lowercased>` — **this is where the `claude-` prefix originates** (the server derive takes `account_id` as-is).
- **Claude store ranking is capability-first.** `claude_credential_rank` asks the provider whether a
  store's token may do inference (cached per token per run) and ranks that above a real refresh
  token, which used to dominate. Measured 2026-09-17 on this machine: a terminal login wrote a
  working credential to the keychain (the 06:39 guard cycle reported real quota), Claude.app restored
  its own grant — refused for inference — into `tokenCacheV2` with a real RT, and by 06:55 the guard
  had picked the app's token, uploaded it, and stripped it over the login. An unreachable provider
  returns *unknown* and demotes nothing, so an offline machine keeps the old ordering.
- **A strip removes a refresh token; it never installs an access token.**
  `strip_claude_refresh_token_from_all_stores` now writes each store's **own** credential back minus
  its RT. It used to write the picked store's credential into every store, which is the mechanism
  that carried the app's refused token into the keychain in that same 06:55 cycle. The cache strip
  was already per-entry and in place.
- **`known_auth.json` is replaced, never rewritten in place.** It is the guard's only record of
  which local credential is bound to which pooled account (fingerprints, `state_source` pins, the
  codex refresh handoff), and every cycle reads it before doing anything else. Every write goes
  through `persist_known_auth_state`: a 0600 temp file in the same directory, fsync, `os.replace`.
  Writers used to truncate and rewrite it in place, and on 2026-11-06 stardust-GPU4 was left with a
  zero-byte file that crashed every later run at `known_codex_refresh_handoff`. A file an older
  client left torn reads as no known auth (the fresh-install state); the next write replaces it.
- **Claude inference check**: a local claude token is reported usable only when the provider lets it
  run inference. `probe_claude_inference_access` asks `POST /v1/messages/count_tokens` — the same
  scope gate as a real call, unmetered — after the usage probe, whose refresh path would otherwise
  make an expired-but-renewable token read as refused. A `403 permission_error` is treated exactly
  as a 401 is: the same `CLAUDE_AT_ONLY_TOKEN_REJECTED` / hard-invalidation split by whether this
  machine owns the pooled credential ([§6.8](#68-what-makes-a-claude-credential-usable) for why the
  usage endpoint cannot see this, and what it cost).
- **Claude quota provenance**: Hub-bound quota comes only from live `/api/oauth/usage` measured
  through the credential being fingerprinted, or from the last successful usage response cached
  under that exact access-token fingerprint. A token change bypasses both the old windows and their
  polling backoff. The statusline hook remains a useful local terminal display, but its payload has
  no credential identity and a live session can retain an old token after the guard installs a new
  one, so its snapshot is not quota evidence for the Hub. On 2026-09-14 an unbound usage cache let
  11%, 0%, and 41% weekly snapshots from different token epochs oscillate under
  `claude-leizhang0121@gmail.com`; expiry-only cache validation could not detect the misattribution.
- **Finding the CLI** (`discover_cli_executable`): the three common install dirs (`~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin`), then the CLI bundled inside the desktop app (`ChatGPT.app` or `Codex.app` under `/Applications` or `~/Applications`, at `Contents/Resources/codex-cli/bin/codex`), then, for `claude` only, the CLI the Claude desktop app downloads per version into `~/Library/Application Support/Claude/claude-code/<version>/<hash>/claude.app/Contents/MacOS/claude` (newest version by numeric comparison; a Mac with only the desktop app has no `claude` anywhere else — melody, 2026-10-20, reported `claude command not found` with both apps installed), then `PATH`. The Codex bundle lookup exists because the Codex app renames itself to ChatGPT.app on update (2026-07-09), which leaves the app-installed `/usr/local/bin/codex` symlink dangling on a machine with no node at all; a dangling link fails `exists()` and `which` alike, and the probe reported `codex command not found` for an account that was perfectly healthy (melody, 2026-09-09). The path inside the bundle moved as well: builds from early October ship the CLI as `Resources/codex-cli/bin/codex` (a wrapper that execs `CodexCLI.app/Contents/MacOS/codex`) and the bare `Resources/codex` no longer exists, so the same error came back for xienxu's healthy `ChatGPT.app` (2026-10-17). Only the current layout is searched. Known follow-up: `is_current_users_bundled_codex_app_server` in `quota_guard.py` still recognises the app's app-server by the old `/Contents/Resources/codex` suffix, while the running process is now `…/codex-cli/CodexCLI.app/Contents/MacOS/codex`.

### 3.4 Rotation decision (`source_needs_replacement` `:324-347`)
Replace when the source is hard-invalidated. Neither `maybe_replace_*` gates the fetch on a healthy probe: a hub-fetched credential is AT-only ([§9](#9-the-disabled_refresh_token-mechanism)), so a machine whose access token died cannot refresh its own way out and a failed probe is exactly when the fetch matters most. Claude used to carry such a gate (`missing_stable_claude_auth`) and every hard-invalidated Claude state was therefore unrecoverable until a human re-logged in. A probe that failed without reaching a verdict on the credential (no binary, a timeout) still fetches nothing — `probe_unavailable` — because it is no evidence the account is unhealthy. `claude auth status` exits nonzero exactly when it is logged out and still prints its JSON, so that exit is parsed into the one `CLAUDE_LOGGED_OUT_ERROR` value `is_hard_invalidated` matches, not an opaque command failure. Before returning, the probe preserves an email in that JSON, asks `auth status --text` if JSON has none, and finally accepts a stored identity only when its access-token fingerprint matches `known_auth`; if all three sources fail, the account stays `claude-auth-unavailable`. Quota-based replacement uses `5h_remaining < 20%` or `1week_remaining < 5%` for both sources, judged per window the probe actually reported: Plus-tier Codex accounts still meter a 5-hour window and are held to the 20% threshold, while Codex tiers without a 5-hour limit report no `5h` window and are judged on `1week` alone. (This corrects an earlier claim that Codex `5h` was legacy metadata — that was true only of the higher tiers, and treating it as universal let a Plus account run its 5-hour window to zero without rotating.)
A codex usage-limit probe reports `exhausted_until` instead of fabricated zero windows, and
`source_needs_replacement` treats its presence as an immediate replacement trigger. The separate
`workspace is out of credits` provider verdict is also an availability trigger, but it reports
`status=error` with empty quota windows: switching can restore service without rewriting a
workspace-credit failure as `5h=0%, 1week=0%` in the fetch audit or quota history. A **lapsed plan**
is a third availability trigger of the same shape (`CODEX_FREE_PLAN_ERROR`): see [§7.3](#73-probe-mechanics).
It travels to
the Hub as the reporter heartbeat; the standalone quota report leaves `quota_payload` empty. A Codex
auth upload bundles the probe whatever it measured, because it is also the upload's evidence that
its access token works ([§9](#9-the-disabled_refresh_token-mechanism),
`bundledProbeWitnessesAccessToken`); the Hub's ingest gate and the upload's own window gate both
refuse it as quota, so it still never becomes zero windows.
`maybe_replace_*` then calls `/api/auth/fetch-best`. A caller whose own uploaded account is dead is not special: the hub lends a healthy replacement under the normal gates, and the guard never pins a dead account or stops asking. (Until 2026-12-10 the hub handed the owner's dead credential back as `repair_auth` before any replacement and the Codex guard pinned it as `owner_relogin_required` without fetching again; stardust-GPU4 and a laptop, both holding the same dead `algorithm@stardust.ai` grant, sat without Codex for as long as nobody re-logged in. Availability for the people using a machine outranks pressuring the contributor, who still gets the invalidation mail, §12.1.) One outcome matters here:
- **`replacement`** — install the better auth. If it's the same account it's an `auth_refreshed` (state `fetched_from_auth_pool`), else a true switch.

### 3.5 `disabled_refresh_token` client behavior (Phase-4 strip)
- Placeholder RTs: codex `"rt.1."+"A"*32`, claude `"disabled-by-hub-refresh-token"` (`quota_reporters.py:43-47`).
- `auth_json_is_stripped` short-circuits `sync_current_*` so AT-only auths are **never re-uploaded** (`:2000-2012, 2134-2174`).
- **Both sources install first and strip second.** For codex the payoff is different from claude's:
  the verification refresh mints a new access_token *and* a new ~1-hour `id_token`, and the codex CLI
  times its own refresh off the **id_token**, not the access_token ([§11](#11-token-refresh-architecture)).
  An AT-only codex client left holding its pre-upload id_token starts failing its own refresh within
  the hour even though its access token is good for days. Note the codex strip then reports
  `already_stripped` — the installed blob is AT-only already — so the `fetched_from_auth_pool`
  transition treats that as success; gating it on `stripped:true` alone would strand the machine in
  `owner_local`, where the near-expiry refresh never runs.
- After a successful upload whose response says `disabled_refresh_token:true`, the claude client
  **installs first and strips second**. Verifying the upload means refreshing it, which revokes the
  access token this machine is still running on ([§11](#11-token-refresh-architecture)), so the
  response carries `refreshed_auth_json` (AT-only) and `install_uploaded_claude_refresh` installs it
  before `strip_local_claude_refresh_token` runs. Only then is state recorded as
  `fetched_from_auth_pool`. Stripping first is what used to leave a machine holding a revoked AT and
  a placeholder RT: unable to work and unable to refresh its way out.
- **Interlock**: if no working AT is in hand — an older hub returned nothing, or the install was
  shadowed — the strip is **withheld** (`strip_withheld_no_working_at`) and the real RT is kept for
  the next cycle. A machine that can still refresh is recoverable; one that cannot is not. This also
  means hub and clients can roll out in either order.
- **Codex refresh timing**: the hub spends a pooled Codex RT only after the pooled AT has expired
  (`hubRefreshDue`, `lib/refresh-timing.js`). A Codex upload is stored without a hub refresh, the
  worker probes Codex with the RT stripped, `refresh_current` and the worker refresh only expired
  entries, and the id_token precautionary refresh no longer exists. A live holder renews hourly and
  re-uploads every 15 minutes, so the pooled blob is replaced long before expiry; an expired AT means
  the holder is gone. Residual risk: a live holder whose guard stopped uploading leaves a stale pooled
  RT, and the first hub refresh then revokes the family (the owner re-logs in). There is no
  `refresh_handoff_state` and no completion route: the hub ignores `defer_codex_refresh`, which the
  Python client still sends until the separate client plan ships.
- Claude strip writes the placeholder to **every inference-capable grant** in each local store that can
  shadow the hub (macOS tokenCacheV2/tokenCache, keychain, an existing `.credentials.json`), not just
  the highest-scored cache entry — the cache holds one entry per scope set, and an unstripped sibling
  is still a rotatable RT. `claude_stores_with_real_refresh_token` then **reads back**: `stripped`
  means verified AT-only, not "a write returned true". If the active Claude auth is already AT-only,
  the guard still runs this backup-store cleanup while continuing to skip uploads.
- **Installing must reach the token cache.** `read_claude_oauth_credentials` prefers Claude.app's
  encrypted token cache on darwin, so a keychain-or-file write is silently shadowed by it.
  `install_claude_credentials` writes cache, keychain and file, reads back, and reports
  `shadowed_by_<store>` when the install did not take. Before this the guard wrote that cache in
  **zero** places and every fetched or replacement AT was discarded on arrival while the code
  reported success.
- **A failed Claude install never advances the account binding.** Both pool replacement and owner
  repair must honor `install_claude_credentials`'s read-back verdict before writing `known_auth` or
  announcing success, including a same-account AT refresh and a cycle without usage tracking. The
  account id alone cannot prove a new token landed. A shadowed write raises a guard-step error and
  leaves the prior binding intact. A Claude success notice names the terminal Claude Code lane and
  explicitly says that the Claude App login does not switch (AUTH_TOKENS.md §7).
- **An empty-cache seed checks occupancy directly.** A keychain/file credential can outrank an
  existing desktop credential, so the selected store is not evidence the desktop cache is empty.
  `seed_claude_desktop_from_pool_credential` also reads the desktop cache itself and skips a qualifying
  existing entry. Seeding only installs OAuth: on 2026-10-21 a verified seed followed by an idle App
  restart still displayed the sign-in form. It is not a Desktop-login success signal.
- **Restarting Claude.app when it is idle** (`restart_claude_app_if_idle`, opt-in via
  `restart_claude_app_when_idle`). A strip only rewrites the stores; the running app keeps its
  refresh token in memory and writes it back later — measured 2026-08-29, the stores stayed clean for
  2h52m and then the app restored a real RT and re-minted from it. Nothing on disk prevents that, and
  unlike codex there is no `app-server daemon restart` that could spare hosted sessions, so the only
  safe moment is when it is hosting none. Session detection counts the versioned session binary under
  Application Support and skips the `Helpers/disclaimer` wrapper that repeats the same path; it must
  not isolate the executable by splitting on whitespace, because those paths contain spaces and doing
  so matched nothing, reported zero sessions, and let a restart fire with five live. The call refuses
  on absence of evidence — an unreadable process list, or a strip that has not landed yet — never
  only on evidence of absence.
- **Refresh on demand, not on a clock.** Every refresh spends a single-use token and revokes the
  access tokens already issued for that grant, so a timer pays that cost on every tick whether or not
  anything is wrong. A 401 is the one signal that is never a false alarm and arrives exactly when
  renewal is worth its cost. Measured for codex: an id_token 6 minutes past expiry still completed a
  real `codex exec` inference (rc=0, 10,870 tokens billed), so even its hourly cadence exceeds what
  the evidence requires — left as-is only because it is harmless there
  ([`AUTH_TOKENS.md` §3.6](AUTH_TOKENS.md)).
- **Proactive same-account refresh**: `fetched_auth_near_expiry` returns true when state is `fetched_from_auth_pool` and the local AT is within `AT_NEAR_EXPIRY_SKEW_SECONDS = 20 min` of expiry; the guard then calls `fetch-best` with `refresh_current=True` to mint a fresh AT for the *same* account before the dead placeholder RT is ever needed (`:2017-2060`).
  The deferral that protects a healthy account from being swapped onto a borrowed one
  (`kept_current_refresh_deferred`) is lifted by `current_auth_cannot_wait` once the token has been
  refused or has under one guard cycle of life: it is only defensible while the current credential
  still works, and deferring past that point trades churn for an outage.
  ⚠️ This trigger reads `expiresAt`, which is an upper bound rather than a lifetime
  ([§11](#11-token-refresh-architecture)) — it cannot see a revocation. The backstop is the rejection
  path: an AT-only client whose probe 401s reports
  `claude access token rejected (at-only; hub holds the RT)`, `needs_fresh_access_token` routes it to
  the same `refresh_current` fetch, and it is **not** hard invalidation. A client holding only a
  placeholder RT cannot distinguish a dead credential from a refused request, so it does not get to
  declare the account dead — only `auth_rejected`, where a real RT was presented and refused, does
  that ([`AUTH_TOKENS.md` §6](AUTH_TOKENS.md)).
  A lapsed access token on a pool-fetched credential also reaches the user as a logged-out CLI
  (`claude auth status` → `loggedIn=false`), because there is no refresh token to renew it with.
  `claude_logged_out_after_pool_fetch` — logged out **and** `state_source=fetched_from_auth_pool` —
  therefore takes the same `refresh_current` route instead of the plain replacement that
  `source_needs_replacement` would choose for a dead credential. The plain request excludes the
  current account, so on a pool whose only account is the caller's own (derek@, claude, 2026-10-15)
  it can never be answered. A person who signed out of a login they own (`owner_local`) is not
  affected; a person who signs out of a pool-fetched credential is handed it back, which is what
  the guard does with that credential anyway. The same condition also counts in
  `current_auth_cannot_wait`: with no OAuth record left the local expiry clock reads nothing, and
  without this the different-account deferral would keep a machine with no usable credential on
  "kept current" forever whenever the hub could only offer another account.

### 3.6 Token handling
- One personal **auth-pool user token** (issued per company email) is the Bearer for all hub calls and also unlocks the dashboard.
- **In-band token upgrade**: every hub response is run through `persist_auth_pool_token_upgrade` — if the body carries a new `auth_pool_user_token`, it's written back to config (0600) and redacted from memory (`:1638-1672`).
- On a `token_invalidated` body, `request_auth_pool_token_email_once` re-issues an emailed token at most once per (email, token-digest) (`:1675-1766`).

### 3.7 Probe heartbeat (why a failing guard is not silence)
A quota report only reaches the hub when the probe produced a payload the hub accepts (`lib/quota-ingest.js`). Every other outcome — a network failure reaching `auth.openai.com`, a rate-limited probe whose exhaustion could not be confirmed, a missing reset time — produces a `status="error"` payload with empty windows that is **not** reported. Before the heartbeat that meant a guard running every 15 minutes and failing every time was indistinguishable, from the hub's side, from a machine that was switched off. It also meant no rotation: `source_needs_replacement` returns False for a non-hard-invalidated error, so the run was treated as healthy (3.4).

So every run now posts to `/api/auth/quota` regardless of probe outcome:
- `quota_payload` — present only when `quota_payload_is_reportable` says the hub would accept it (mirrors `codexClientPayloadAccepted`, so no request is wasted on a payload that would be discarded).
- `heartbeat` — always. Carries reporter name, hostname, `status` (`ok`/`error`), the probe error, the account in use, and `client_version`. A probe that produced no usable quota counts as `error` here even when it did not raise.

**What a "reporter" is.** The row key is the installation id the client keeps beside its user token (`reporter_id` in `quota-reporter.json`, a random UUID made on first use by `reporter_installation_id`), scoped to the sending user (`<email>#<id>`) so one user cannot write another's row. It used to be `user@hostname`, and a laptop on a campus network takes a new hostname from every address it is leased: on 2026-10-22 melody.xu's one MacBook was ten rows, nine frozen at their last run (one at "codex command not found ×41" for a fault fixed days earlier), and 74 of 126 rows in the table had been silent for over a week. Hostname and reporter name stay on the row as display fields and follow the machine. A client that sends no id keeps the old key. A row silent for 14 days is deleted when the next heartbeat from anyone arrives (`HEARTBEAT_RETENTION_MS`): long enough that a laptop left over a holiday still reads as silent when it wakes, short enough that a hostname abandoned by a move stops describing a fault that no longer exists. Copying a config file to a second machine copies the id and makes the two share a row.

The hub stores one row per (source, reporter) in `reporter_probe_heartbeats`, accumulating `consecutive_failures` and preserving `last_ok_at`. `lib/reporter-health.js` derives the state the dashboard shows: **silent** (no heartbeat for over an hour — off, asleep, or the scheduled job stopped), **probe failing** (≥2 consecutive failures), **probe error** (a single failure), or **ok**. Silence outranks a stale failure.

Locally, `notify_probe_failures` toasts the machine's owner after `PROBE_FAILURE_NOTIFY_THRESHOLD = 3` consecutive failures (~45 minutes of a guard that is alive but blind), repeats at most every 6h, and toasts once on recovery.

**Identity diagnostics.** While the claude probe cannot name the account it runs (`claude auth email unavailable`), the payload carries `diagnostics` (`claude_identity_diagnostics`), the heartbeat forwards it, and the hub stores it as JSON in `reporter_probe_heartbeats.diagnostics_json`; the quota report never carries it (`report_current_quota_to_auth_pool` strips it). It records which claude binary answered, what `claude auth status` returned (booleans and short strings without an `@`, plus every key), whether `~/.claude.json` has an `oauthAccount`, each credential store's token as the first 8 hex of its SHA-256 (so two stores can be compared and a token cannot be recovered), which store the reader chose, and whether `known_auth` still names that token. It exists because the causes of this error — the standalone CLI and the desktop app's bundled copy keep separate credential stores, an install record whose fingerprint no longer matches, an empty `~/.claude.json` — are indistinguishable from the hub and live on a laptop nobody can open (xienxu, 2026-10-17). Not rendered on the dashboard; read it with SQL. Every heartbeat overwrites the column, so a recovered machine clears itself.

**Scheduler fault.** When the 15-minute job is missing and the guard cannot reinstall it, both heartbeats of that run carry `scheduler` (`scheduler_heartbeat_fault`): the scheduler, the reason (`not_registered`, `install_failed`, …), the installer's error, and on macOS the `launchd` facts gathered at the failure (`launchd_install_failure_facts`). The hub stores it in `reporter_probe_heartbeats.scheduler_json` with the same size cap, overwritten every run, so a machine whose schedule is back clears its row. An unscheduled guard only runs when someone starts it by hand, so that one run is often the only message in weeks that can explain the silence around it. xienxu's Mac sent nothing from 2026-10-17 to 2026-11-17, and the only trace of the cause was `Bootstrap failed: 5: Input/output error` in a Terminal window. `launchctl bootstrap` gives that same answer for every cause, and its stderr was not captured: the installer's exception said only "exit status 5". `run_launchctl` now puts launchctl's own words into the error. The `launchd` facts check the two causes a user account can test: the label in the `gui/<uid>` disabled list (`service_disabled`, `null` when the list cannot be read) and a plist `plutil -lint` rejects (`plist_valid`, `plist_lint`). When both read clean, the remaining known cause is the job's executable (python3) switched off under System Settings → Login Items → Allow in the Background. No command reports that without root, so it is a conclusion by elimination, not a reading. Not rendered on the dashboard; read it with SQL.

**Found with it (xienxu, 2026-10-21):** her keychain held the pooled token (`installed_fp` matched the owner's token), `~/.claude.json` had no `oauthAccount`, and `known_auth` named the right email but carried **no token fingerprint** — so the stored identity could not be accepted (§3.4). The cause was `sync_current_auth_pool_entry`: `write_known_auth_state` replaces the whole entry, and the sync's four writes did not restate the fingerprint the fetch-install had just recorded. A machine therefore alternated: install binds the token, the next sync erases the binding, the next probe cannot name its account and skips the sync that would restore it. Every sync write now passes the synced credential's fingerprint (`synced_credential_fingerprint`). Entries already written without one are repaired from the hub: the heartbeat reply carries `token_identity` (`account_id`, `email`, `name` of the account whose token the machine presented by fingerprint, from `auth_pool_token_fingerprints` and the pool entry; null for a token the pool never held), and `report_current_quota_to_auth_pool` hands it to `adopt_hub_token_identity`, which writes the email, name and fingerprint into the claude `known_auth` entry and leaves the rest of it alone. The next probe then resolves the account (§3.4). The reply field is additive: an older hub sends none and a newer one's field is ignored by an older client. It discloses nothing the caller lacks, since presenting a fingerprint requires holding the token.

Note what the heartbeat does **not** change: an ordinary probe failure still does not rotate. A
confirmed access-token 401 or provider refusal of ordinary Codex usage does trigger a local
replacement (§3.3); the consecutive-failure toast says to check the result instead of falsely
claiming that auto-switch is disabled. An unconfirmed rate limit is not itself exhaustion.
The guard also checks the hub's `ignored` receipt before displaying “quota reported”: a successful
heartbeat HTTP response does not mean the quota report passed its rollout or ingest gates.

The summary line says why, not the internal state. A refused Codex account prints which window is
spent and when it resets (from the usage reply's `blocked_window_seconds`/`blocked_until`), and a
refused switch prints the message of the hub notice whose code equals the refusal reason (§9b) —
every time, not on the notice's repeat cadence, because the person reading it just asked.

---

## 4. Data model

### 4.1 Turso (libsql/SQLite), `lib/db.js`
Single module-load client (`lib/db.js`); schema created lazily + memoized (`ensureSchema`). The
client's native `fetch` option sends `Connection: close` on database HTTP requests, preserving
their authorization, body, and error handling. A probe waits on provider calls between SQL
statements; reusing a socket the database closed during that interval failed with
`UND_ERR_SOCKET` on Actions (2026-10-01). Closing each connection after its response adds connection
setup time but avoids replaying a statement whose write outcome is unknown. Transport failures
still fail the caller; there is no automatic database retry.

**Rows read is what Turso bills, and an unindexed query reads the whole table.** The free plan allows
500M rows read a month; 2026-12 ran at about 43M a day. 90% of it was two queries on
`token_usage_15m` that ran on every fetch-best call: `poolUserCosts` (every user's 3-day spend) and
the two cost subselects of `fetchPolicyInputs` (one user's 7 days). Both answered for about a
thousand rows and read the whole table (about 49K), because the primary key leads with the user and
ends with `bucket_start`, and a database with no `ANALYZE` statistics (Turso's, like a fresh test
database) took the primary key. So both name their index (`INDEXED BY`): `token_usage_15m_time_idx`
for the cross-user range, `token_usage_15m_user_time_idx (hub_user_email, bucket_start)` for one
user's window. `tests/token-usage-read-plan.test.mjs` runs `EXPLAIN QUERY PLAN` on the exported SQL
and fails on a scan. Check usage in Turso's dashboard, Top Queries, ranked by rows read: a query
averaging far more rows than it returns is the signature.

**The migration runs once per version of itself, not once per instance.** `ensureSchema` sends one
batch — create `schema_version` if missing, read its fingerprint — and returns when the stored value
equals the SHA-256 of the migration functions' source. Otherwise it runs `migrateSchema` and records
the fingerprint only after every statement succeeded. Before this, when the hub ran on Vercel, each
cold instance sent the whole migration (67 round trips) ahead of its first query; the 12 h before 2026-11-24 showed
19.3 % cold starts and 3.2K database calls for 188 invocations, and the team was paused for exceeding
the free Active CPU allowance. Consequences to keep:

- A new function that the migration calls must be added to the list in `schemaFingerprint`, or
  editing it will not re-run anything.
- Column changes go through `addColumn` / `dropColumn`, which check `PRAGMA table_info` first. A
  failing `ALTER` propagates: swallowing it would record a migration that did not happen.
- A migration step cannot be relied on to repair data on later starts; it runs when the code changes.
- Migration code must not set module state that queries depend on — a skipped migration never sets it.

| Table | Key | Purpose |
|---|---|---|
| `auth_pool_entries` | PK `(source, account_id, session_id)` | The encrypted credential pool. One row per account in practice (see collapse, [§5.2](#52-single-entry-per-account)). Holds metadata + either inline ciphertext **or** an `auth_blob_key` pointer. (`:331-353`) |
| `auth_pool_quota_latest` | PK `(source, account_id)` | Newest merged quota report per account (dashboard + selection). (`:363-387`) |
| `auth_pool_quota_events` | PK `id` (uuid) | Append-only quota history; used for audit and continuous-invalidation windows. Not on the normal selection hot path. (`:388-420`) |
| `auth_users` | PK `email` | Known members; `disabled_at`/`disabled_by` mark off-boarded ones ([§19](#19-disabled-users)). |
| `auth_api_tokens` | PK `token_hash` | Issued tokens, **hash only**, one active per email. (`:428-435`) |
| `auth_pool_fetch_log` | PK autoinc | Audit of every pool fetch (served / repair / no-match) + requester quota. (`:436-456`) |
| `auth_pool_requester_assignments` | PK `(source, requester_key)` | Latest fetch/current-account state per requester. Used for active assignment counts and the dashboard's complete `Fetched By` read model without scanning `auth_pool_fetch_log`. |
| `auth_pool_reporter_assignments` | PK `(source, reporter_key)` | Latest quota-account state per reporting machine. Used for active reporter counts without scanning `auth_pool_quota_events`. |
| `auth_pool_invalidated_notifications` | PK `(source, account_id)` | Since-when an account is hard-dead + last email sent. (`:459-468`) |
| `auth_pool_upload_exclusions` | PK `(source, account_id)` | Accounts whose owner (`owner_email`) opted out of every upload ([§18](#18-upload-exclusions-accounts-that-never-leave-the-machine)). |
| `feature_flags` | PK `key` | `disabled_refresh_token`, `require_contribution` (stored as `"true"`/`"false"`). (`:469-476`) |
| `auth_admins` | PK `email` | Admin/owner roles; one `owner` row, seeded once ([§6.7](#67-admins--owner)). |
| `pool_health_snapshots` | PK autoinc | Observability time series: ok/hard-dead/other + central-refresh outcomes per source per worker run. (`:477-494`) |
| `reporter_probe_heartbeats` | PK `(source, reporter_key)` | Last guard run per machine: outcome, consecutive probe failures, last good probe. Written on every run, including runs with no reportable quota — this is what separates a silent machine from a failing probe ([§3.7](#37-probe-heartbeat-why-a-failing-guard-is-not-silence)). |
| `token_usage_claude_messages` | PK `message_key` | One row per Claude message (SHA-256 of the provider's message id), owned by whichever installation reported it first. The Claude rows of `token_usage_15m` are sums over it, which is what counts a message mirrored onto two machines once ([§16.3](#163-ingest-post-apitoken-usage--ingesttokenusagebatch)). |
| `dashboard_revision` | Singleton row (`singleton = 1`) | Monotonic change marker for dashboard-visible writes. The browser reads this one row instead of rebuilding full status every minute. |

**PK evolution** (`migrateAuthPoolEntriesTableShape` `:23-81`): older deployments are rebuilt to the canonical `(source, account_id, session_id)` PK with **nullable** encryption columns + `auth_blob_key`. The active PK column list lives in a mutable global `authPoolPkColumns` used to build `ON CONFLICT(...)` (`:21, 80, 734`).

### 4.2 Tigris object storage, `lib/auth-blob-storage.js`
- Configured when the Tigris triplet (or a local `AUTH_BLOB_STORAGE_DIR`) is set (`:8-18`).
- Key layout: `auth-pool/<source>/<accountId>/<sessionId|default>/<digest>.json`, each part URL-encoded (`:24-32`).
- Stores the same `{encrypted_auth_json, iv, auth_tag}` GCM envelope the DB would have held inline.

**Live state (verified 2026-06-14, unchanged since):** all entries are on object storage, none inline — migration complete (see `scripts/migrate_auth_blobs_to_object_storage.mjs`, [§8.3](#83-blob-migration)). The DB row keeps only metadata + `auth_blob_key`; the worker fetches+decrypts the blob only at the moment it actually probes/refreshes, so **storage location is orthogonal to the probe/refresh logic**.

---

## 5. Encryption & storage layering

### 5.1 Encryption (`lib/auth-pool.js:49-156`)
- **AES-256-GCM**, random **12-byte IV** per blob, GCM auth tag captured; ciphertext/iv/tag all base64 (`:125-135`).
- Key = `AUTH_POOL_ENCRYPTION_KEY` directly (no KDF): either 64 hex chars or base64 decoding to exactly 32 bytes (`encryptionKey` `:49-62`).
- `decryptAuthJson(entry)` branches: if `entry.auth_blob_key` is set, fetch the envelope from object storage then decrypt; else decrypt the inline columns (`:151-156`). This is the **only** abstraction that hides inline-vs-object storage from callers.

### 5.2 Single-entry-per-account
**Which upload wins.** `shouldReplaceAuthPoolEntry` (`lib/auth-pool.js:397`) gates the upsert: a new
account always lands, and for the same account the later `auth_last_refresh` wins. For Claude that
field is the access token's own expiry, so the comparison asks "whose token lives longer" — the wrong
question once the incumbent can no longer be renewed at all. A standing central-refresh rejection
(the worker presented the *pooled* refresh token to the provider and was refused —
`usage_summary.central_refresh.auth_rejected`, read at the upsert via `json_extract` for the same
reason `HEALTHY_POOL_ENTRY_SQL` does: no column carries the verdict for a live entry) therefore
overrides it, and an upload carrying a real refresh token replaces the incumbent outright. A
renewable credential has no death date; a refused one is a countdown to a hard death with nothing
behind it. An access-token-only upload does **not** get the override — nothing can renew either
credential, and the incumbent is at least what the pool already serves.

The forcing case (2026-09-11, `claude-leizhang0121@gmail.com`): the pool held a credential the worker
had been refused on for 48 consecutive probes (`ok_count` 0 throughout; archived
"claude auth invalid (authentication_error)" the next morning) whose access token was stamped
2026-09-29. A fresh login minted a working refresh token whose access token expired 2026-09-20, the
guard uploaded it, and the expiry comparison refused it. Because the upload was refused there was no
verification refresh and no `refreshed_auth_json` handback, yet the guard still stripped its local RT
as designed ([§3.5](#35-disabled_refresh_token-client-behavior-phase-4-strip)) — so the account's only
working refresh token ceased to exist anywhere, and the owner had to log in a second time.

On upsert (`upsertAuthPoolEntry` `lib/db.js:589-786`), before INSERT:
1. **Delete other sessions** of the same account: `DELETE … WHERE source=? AND account_id=? AND session_id IS NOT ?` (`:713-716`).
2. **Purge same-email / different-account** legacy rows from both `auth_pool_entries` and `auth_pool_quota_latest` (`:717-726`).
3. **Encrypt** → if object storage configured, write blob + null the inline columns; else store inline (`:690-706`).

`collapseAuthPoolSessions()` (`:790-803`) is the one-shot retroactive version (keep newest `uploaded_at` per account). The worker also dedupes per-run before processing ([§7](#7-component-worker)).

### 5.3 What is plaintext vs encrypted
Only the auth JSON (the actual tokens) is encrypted. Plaintext in the DB: `email`, `name`, `plan_name`, `hostname`, `reporter_name`, `uploader_email`, `account_id`, `session_id`, `digest` (a hash), timestamps, and all quota numbers. API tokens are stored **hash-only** (`tokenHash`), never raw (`:1319, 1671, 1695`).

---

## 6. Component: Hub API

`server.mjs` maps each path below to its handler; most require a Bearer token via `authenticateApiRequest` → `authenticateOrUpgradeApiToken` (`lib/api-auth.js:4-6`). Responses pass through `withTokenUpgrade` so a legacy `qrp_` token is transparently swapped for a signed `qrp.` token mid-response (`lib/db.js:1329-1347`).

| Endpoint | Method | Auth | Purpose |
|---|---|---|---|
| `/api/auth/fetch-best` | POST | Bearer | Borrow a better/refreshed auth (the core selection path, [§6.1](#61-fetch-best-the-borrow-path)) |
| `/api/auth/upload` | POST | Bearer | Upload local auth to the pool; echoes `disabled_refresh_token` |
| `/api/auth/quota` | POST | Bearer | Publish a local quota snapshot (`report_origin:"client"`) |
| `/api/auth/delete` | POST | Bearer | Remove a pool entry (cascade) |
| `/api/auth/issue-token` | POST | **none** (company-email gate) | Email a one-time access token; 403 for a disabled user ([§19](#19-disabled-users)) |
| `/api/admin/flags` | GET/POST | Bearer (POST: admin) | Read flags / flip `disabled_refresh_token` |
| `/api/cron/invalidated-auth-notifications` | GET/POST | **`CRON_SECRET`** | Daily email to latest uploaders of 24h-dead auths |
| `/api/cron/probe-auth-pool` | GET/POST | **`CRON_SECRET`** | Lightweight manual/external trigger that dispatches the GitHub probe workflow when health snapshots are stale |
| `/api/status` | any | Bearer | Dashboard dataset |
| `/api/status-revision` | any | Scoped `qrr.` ticket | Singleton dashboard revision only |
| `/api/quota-history` | GET | Bearer | Exact-account quota history, bounded to the preceding 24 hours and 96 chronological safe points |
| `/api/token-usage` | POST | Bearer | Ingest one receipt-gated usage batch ([§16](#16-token-usage-pipeline)) |
| `/api/token-usage-query` | GET | Bearer | Bounded usage read model: totals, trend, breakdown, reporter freshness |
| `/api/cron/token-usage-retention` | GET/POST | **`CRON_SECRET`** | Daily compaction of 15-minute detail into `token_usage_daily` |
| `/api/users` | GET/POST | Bearer (POST: admin) | Users + fetch-log audit; POST disables/enables a user ([§19](#19-disabled-users)) |

Daily jobs are not run by the server: `.github/workflows/daily-crons.yml` calls the invalidated-auth
notifications at `0 17 * * *` UTC and token-usage retention at `30 18 * * *` UTC with `CRON_SECRET`.
The *probe* worker has its own workflow; `/api/cron/probe-auth-pool` remains available for manual or
external stale-snapshot dispatch when called with `CRON_SECRET`.
The server also runs a flag-gated probe watchdog (§21), because the GitHub schedule alone does not
keep the inference evidence required by quota-only clients current.

### 6.1 fetch-best (the borrow path)

Code: `api/auth/fetch-best.js`.
An explicit owner-only request is handled separately ([§20](#20-owner-only-accounts)).
The shared-pool path has four branches:
1. **Policy gate** ([§9b](#9b-the-premium-share-gate-libpremium-ratiojs)): refusals for an outdated reporter, unreported consumption, a user over the fair-share cap during scarcity, or a non-contributor during scarcity. All are cooldowns or states that lift by themselves or with a fix, never lockouts.
2. **`refresh_current` mode** (`:93-142`): when `refresh_current && current_account_id`, fetch the same account's pooled blob and only return it if its AT is genuinely fresh (`accessTokenMsUntilExpiry === null || > 5 min`); otherwise fall through to a normal replacement (so an owner can't dead-lock on its own stale copy).
3. **Normal replacement**: `bestAuthPoolEntry(...)` → `pickBestAuthPoolCandidate` ([§10](#10-selection-algorithm)). `selection_key` mixes email/requester/IP for stable selection. On a hit, `recordAuthPoolFetch(reason:"served")`.
4. **Empty pool**: selection found nothing. A caller who supplies the pool gets `no_better_auth_available`; one who does not gets a `pool_empty` notice, logged as `no_uploaded_auth`. This branch refuses nobody — there was nothing to serve either way — so it carries no rule, only the explanation. Rationing non-contributors happens in branch 1, while there is still something to ration.

In branches 2–3, when `disabled_refresh_token` is ON, the served blob is run through `stripRefreshToken` (`lib/fetch-best.js:30-51`) so the borrower gets an AT-only credential.

### 6.2 Stripped-RT poison guard
`isStrippedRefreshToken` (`lib/fetch-best.js:57-74`) detects the hub placeholder RTs. `upsertAuthPoolEntry` rejects any upload carrying one (`{rejected:true, reason:"stripped_refresh_token"}`, `lib/db.js:589-597`) so a borrower running AT-only can never overwrite the pool's real shared RT.

### 6.3 Identity & email
- Company-email gate: token issuance requires one unquoted dot-atom mailbox at exactly `AUTH_ALLOWED_EMAIL_DOMAIN` (default `stardust.ai`); recipient lists, multiple `@` signs, and whitespace inside the address are rejected before issuance or mailing. A suffix-only check previously let a comma-separated external recipient precede a company address, exposing issued tokens. Admin/owner roles live in the `auth_admins` table, not env ([§6.7](#67-admins--owner)).
- HMAC tokens: `qrp.<base64url(payload)>.<hmac>` signed with `TOKEN_ISSUE_KEY`, verified with `timingSafeEqual`; DB presence still required so tokens are revocable (`:54-117`).
- Revision tickets: a successful `/api/status` authentication also returns a 12-hour HMAC-signed `qrr.` ticket scoped to `/api/status-revision`. Its routine verification is stateless, so the one-minute change check performs only the singleton revision read and does not update `auth_api_tokens.last_used_at`. The ticket exposes only revision metadata and cannot authorize a full-status or auth-pool request; full data reloads still require the revocable `qrp.` token.
- This stateless ticket is deliberately less revocable than a DB-backed personal token during its 12-hour life. The tradeoff is bounded: it reveals only `revision` and `updated_at`, cannot read account or quota data, and removes the API-token-row read/write from every routine browser poll. Revoking the personal token still blocks full status and history immediately.
- Mailgun for token delivery + 24h-stale-auth alerts (`:127-275`).

`/api/status` reads the revision before and after assembling current state. If a dashboard-visible write occurs between those reads, it retries the assembly once; if state keeps changing, it returns the normal service-unavailable response instead of labeling stale data with the new revision.

The Accounts table's **Fetched By** column reads `active_assignments` from the compact
`auth_pool_requester_assignments` table, keyed by its `active_account_id`. This returns every
current machine-to-account assignment, including a machine whose most recent request refreshed the
same account or found no better replacement; those are still evidence that it is using that account.
It does not derive the column from the bounded `fetch_log` audit preview, which can omit older active
assignments and does not represent current ownership after a non-serve request.
Assignments belonging to a disabled Hub user remain visible with an “已停用” label: they are prior
assignments, not evidence of current Hub access. The historical fetch log is retained. Disabling or
re-enabling a user advances the dashboard revision, so open dashboards reload the changed standing.
The column puts enabled users first (three shown before an expandable remainder) and groups disabled
users behind a labelled count; each expanded disabled record retains its status and full address.
Long disabled-user lists scroll within a bounded, keyboard-focusable region rather than extending the
whole account row. An open group remains open across dashboard refreshes.

The browser keys in-flight full-status requests by the exact session token and a request generation. Pasting or clearing a token invalidates older generations, so a delayed response from the previous session cannot clear or overwrite the current session. Revision responses also recheck tab visibility immediately before requesting full status.

### 6.4 Availability read model and lazy history

`lib/account-availability.js` derives one presentation-neutral state after report freshness and effective windows have been assembled. Precedence is `unavailable` → `low_quota`/`usage_limit_exhausted` (exhaustion, checked next) → `waiting_for_new_quota` → `quota_unknown` → `low_quota` → `available`:

- `unavailable`: refresh rejection, auth invalidation, ineligible plan, or an unrecoverable access-token expiry overrides quota history.
- An account with `exhausted_until` in the future renders as `low_quota` / `usage_limit_exhausted`, feeding the reset time into its next-transition candidates (the earliest of that reset or the report's staleness boundary wins) — measured-drained, not unknown. This check deliberately ignores report staleness: `exhausted_until` is a provider-issued absolute deadline, not a decaying measurement, so it stays authoritative even once the surrounding report has gone stale. The dashboard reads the deadline off the item (this state deliberately ships no `current_quota` — a snapshot would suppress the row summary): the row shows the reset countdown in the quota windows' `formatResetCountdown` style, the popover adds a "Usage limit" section with the absolute reset moment, and snapshot windows whose own reset is still ahead are shown live rather than branded "Historical".
- `waiting_for_new_quota`: a required window reset has passed and no post-reset quota exists.
- `quota_unknown`: required evidence is missing, partial, failed, older than the one-hour report-freshness boundary, or has no future reset boundary. An expired access token is also unknown—not unavailable—when the auth entry's safe `has_refresh_token` marker is true, or when a migrated legacy row still has a null/unknown marker. New AT-only entries explicitly store false and are unavailable after access expiry. An identical re-upload repairs a null marker and bumps the dashboard revision only when that visible capability changes.
- `low_quota`: all required evidence is current, but a required window is below the rotation threshold (5-hour below 20%, weekly below 5%) — except the exhaustion path above, which reaches `low_quota` without that currency requirement. Claude always requires both windows. Codex requires the weekly window and, only while the report's 5-hour window is *current*, that one too: Plus and Team accounts meter a 5-hour window (measured 2026-09-10, they report it every cycle), Pro does not, and the merge carries an old window forward past its reset for display, so presence alone would hold a Pro account to a months-old zombie. "Current" is the same test selection applies — an expired window counts as missing, and so does a reading older than the window it describes ([§10](#10-selection-algorithm)) — so the dashboard and `fetch-best` never disagree about an account. The display layer shows every window the merged report carries; it used to null the codex 5-hour window outright (2026-08-07, "weekly-only"), which listed a Plus account as available while its own probe read 5h=2%. A window whose reading has outlived its own length is dropped in the same pass, on the same test the decision layers use, so it renders as `n/a` — the account has no such window — rather than as a live number or as `quota_window_expired`, whose wording ("waiting for fresh quota") promises a refresh that a tier metering no such window will never send.
- `available`: all required windows are current and meet the same thresholds used by auth selection.

**Where a row is listed follows this state, not a separate rule.** `authPoolStatusPayload` annotates every row once and then partitions on the derived state: anything `unavailable` leaves the active table for **Invalidated Accounts** immediately, so the Availability column and the table a row sits in can never disagree. There is no grace period — an account nobody can use is not an active pool entry, and the 48-hour delay this replaced made the active table overstate what the pool actually held. The only remaining clock is retirement: a row dead longer than 14 days (dated by `deadForMs` — the later of the refresh token's death and the access token's expiry) drops off **both** lists, since excluding it from only the invalidated one would hand it back to the active table. An unavailable row whose death cannot be dated stays listed; no date is not evidence of age. The wire keys stay `archived_invalidated_items` / `archived_invalidated_count` because deployed guards read them (`quota_guard.py`), and renaming them is a client-visible protocol change ([§9b](#9b-the-premium-share-gate-libpremium-ratiojs)).

The collapsed table renders only this state plus current remaining quota and reset countdown, or the expired-window age and next automatic check. Pointer hover, keyboard focus, and touch/click open an accessible dialog; Enter, Space, and Arrow Down deliberately move focus to its close control, and Escape restores focus to the trigger. A quota window's `captured_at` is preserved independently through merge and storage; it is not replaced by a newer row-level `reported_at`. `reset_at` remains the provider's window boundary. When evidence is no longer current, the snapshot remains available in gray as historical evidence and never contributes to current usability.

`GET /api/quota-history` requires exactly one non-empty `source` and `account_id`. Quota-event `reported_at` values are validated and canonicalized to UTC millisecond precision before insertion, keeping the indexed text range correct for equivalent offsets and fractional timestamps. The endpoint queries `[generated_at - 24h, generated_at]`, returns at most 96 chronological points, and projects only report time/status/error plus 5-hour and weekly quota/reset fields. It never returns auth blobs, access/refresh tokens, token hashes, uploader identity, or unrelated accounts. Missing/failed points, reset boundaries, and observation gaps longer than 20 minutes split chart paths rather than being interpolated.

Each availability result includes its next time-derived transition. While visible, the browser schedules one bounded full-status refresh for the earliest deadline and still uses the singleton revision for routine one-minute polling. Hidden tabs clear that timer; visibility regain performs a full load if the deadline passed, otherwise only the cheap revision check.

History is excluded from `/api/status`. The browser requests it only when an account dialog opens, caches the result for five minutes within the current authentication-session generation, and deduplicates concurrent requests for the same account. Changing or clearing the session invalidates the cache key.

### 6.5 The server (`server.mjs`) and the data handlers

The server is deliberately small: an exact-path route table, an explicit list of the four pages (so
nothing else in the checkout is downloadable), HSTS, and a 4.5 MB body limit (413) because a body is
held in memory before its handler runs. A handler that throws gets `sendServiceUnavailable` (503) and
the process keeps serving. The five data endpoints (quota history, token usage and its query, upload
exclusions [§18](#18-upload-exclusions-accounts-that-never-leave-the-machine), retention) live in
`lib/data-api.js` and take an injectable `deps` object — that is what lets the API tests drive them
without a database or a clock.

It moved off Vercel on 2026-11-25: the team was paused for Active CPU with a 30-day wait, and Hobby
is limited by Vercel's terms to non-commercial use. Fly bills for the machine instead of per CPU
second, and a process that stays up pays module load and the schema check once.

Each handler enforces its own method (`405` with an `Allow` header), its own auth (Bearer for
ingest/query, `CRON_SECRET` for retention), and its own error mapping: `TokenUsageValidationError`
→ its `statusCode` (default 400), a duplicate batch id with a different payload → **409**
`token_usage_batch_conflict`, an unbounded query → **422** `query_too_broad`, anything else →
`sendServiceUnavailable` (503, internals never echoed).

### 6.6 Quota ingest and report merge

Two modules decide what a quota report means, and both are shared by every writer so the rules
cannot drift between the client path and the worker path.

**`lib/quota-ingest.js` — attribution, then acceptance.** `ingestClientQuota` stamps
`report_origin:"client"` and a reporter identity, then resolves *whose numbers these are* before
judging them. `attributeByToken` hashes nothing itself: the client sends
`access_token_fingerprint` (SHA-256 of the access token it measured through) and the hub looks it up
in `auth_pool_token_fingerprints`, filing the report under the owning account and recording
`usage_summary.identity {claimed_account_id, resolved_account_id, resolved_by:"token_fingerprint"}`
on a mismatch. An unknown fingerprint is a credential the pool never held — the machine's own login
— and the claim stands.

**A dead superseded token is not a dead account.** Once a hard invalidation is attributed, if its
token is one the pool recorded for this account but not the **current** one
(`authPoolCurrentTokenFingerprint`, the newest `auth_pool_token_fingerprints` row), ingest ignores it
as `superseded_access_token`. Every codex rotation revokes the access tokens issued before it, and a
borrower keeps probing its old copy until its next fetch. Before this rule, xienxu's machine,
still on `bd@stardust.ai`'s 09-13 token, reported `token_invalidated` at 2026-09-21T22:05Z, two hours
after bd had been re-uploaded, and the hub recorded a death and opened the re-login clock. The pool's
own current token dying is still a death, and a token the pool never held (the machine's own login)
keeps its verdict.

The order matters: attribution runs **before** the gate, so a report is never judged against an
account it does not belong to. Both sources send the fingerprint, computed from the same two blob
shapes on both sides (`accessTokenFingerprint` in `lib/fetch-best.js`, `access_token_fingerprint` in
`quota_reporters.py`) — codex was the later half (client 2.6.0). Until then a codex report asserted
"I am account X, X is N% used" and carried nothing the hub could check it against, which is how six
machines holding one byte-identical credential could disagree by 27 percentage points with no way to
tell which of them was measuring something else. Codex reports additionally carry
`usage_summary.meter` (`limit_id`, `limit_name`, `individual_limit`) — the provider's own name for
the meter that produced the numbers, the only field in the `rate_limits` response that distinguishes
two meters reachable from one login. Claude has no counterpart: `claude -p /usage` prints windows and
no meter identity.

The fingerprint is consumed at ingest and never stored: `sanitizeReport`'s field list omits it, so it
cannot leak into a dashboard payload or a quota event.

**Who may move a window's anchor.** A report whose `reset_at` disagrees with the stored one is
describing a *different window*, and the merge has to decide which is real. It is keyed on
`report_origin`, not on arithmetic over the reset times:

- the stored window has already **expired** at the incoming report's timestamp → accept, no question
  (nothing is left to protect, and demanding more would delay every ordinary weekly rollover);
- otherwise a **worker** report re-anchors immediately — it probes a pooled blob in an isolated
  `CODEX_HOME` on a clean runner ([§7.3](#73-probe-mechanics));
- otherwise a **client** report is held as `usage_summary.anchor_candidate` and applies when the next
  report carries the same anchor.

The rule this replaced asked whether `reset_at` jumped *forward* before the stored window expired.
That is unsound both ways. Forward: codex's "Full reset" credit grants a brand-new weekly window on
the spot — a supported product action indistinguishable from the fabrication the rule was written
for — so the preserved window became its own comparison baseline and nothing could lift it until the
*preserved* reset passed, up to a week out. Backward: only forward jumps were tested, so a lone
misattributed report that moved the anchor **earlier** was accepted, and then became the baseline
that refused every later correct report. Measured over 82,703 events (2026-08-07..09-07): **481
correct refusals against 560 wrong ones**, and the origin split was decisive — correct refusals 393
client / 2 worker, wrong refusals 248 worker / 98 client.

On the same month the replacement holds 1,409 client outliers out and admits 919 real re-anchors at a
median delay of 2.8 minutes (p90 15.6). Refusing client re-anchors outright was measured and
rejected: the worker *skips* probing an account whose client just reported
([§7.2](#72-per-entry-processing-processauthpoolentry)), so waiting for a worker report on exactly
those accounts costs a median 4.6 hours. Replaying the month through the new merge leaves 1 of 27
codex accounts disagreeing with its newest window, against 5-7 latched at any moment under the old
rule.

**`plan_name` has two provenances; prefer the credential's.** `auth_pool_entries.plan_name` is
decoded from the id_token's `chatgpt_plan_type` claim (`deriveCodexAuthPoolEntry`) — an intrinsic
property of the credential. Every report's `plan_name` instead prefers what the *rate-limit response*
said (`humanPlanName(payload?.plan_type)` in `lib/auth-pool-probe.js`; `probe_codex` in
`quota_reporters.py` does the same with the claim as fallback). The two can disagree: OpenAI has a
reported bug where the responses-API rate limiter resolves a plan differently from the token that
made the request (`X-Codex-Plan-Type: plus` for an account whose claim reads `prolite`,
openai/codex#29243). **Anything aggregating by plan should join `auth_pool_entries`.** Measured
2026-09-08: zero disagreements across the whole codex pool, and `plan_type` is *not* per-bucket — it
is read once from the response top level and copied into every bucket snapshot, so a bucket mix-up
cannot move it. This is a caution about a real upstream bug, not a description of current data.

**One request, several quota buckets.** Codex meters more than one limit per account and returns them
together: the plan's own (`limit_id: "codex"`) plus one per premium model actually used, under its own
metered id — `codex_bengalfox` is GPT-5.3-Codex-Spark. `premium` is not a bucket at all but the tier
named on a 429 (`x-codex-active-limit`), and it arrives with no windows. The CLI writes only **one**
snapshot into the rollout, so a probe reads whichever bucket that session surfaced. Only the plan
bucket is this account's quota (`codex_meter_is_plan_quota`); any other reading is reported with
**no windows** so it can never merge in as quota. Upstream draws the same line — `get_rate_limits()`
picks the `codex` snapshot and ignores the rest.

The direction of that error is what makes it urgent rather than cosmetic: a low-tier model's bucket is
barely consumed (ceshi's own usage screen, 2026-09-07: plan 36% left, Spark 99% left), so a foreign
reading advertises a nearly-spent account as full and gets it handed out. Measured on
`algorithm@stardust.ai`: two machines on a byte-identical credential reported 6% and 14% in the same
minute, both correct, one of them about Spark.

Such a report carries no complete weekly window, so `codexClientPayloadAccepted` refuses it and the
event log never sees it. The observation is therefore kept on the **heartbeat** instead
(`meter_limit_id`, [§3.7](#37-probe-heartbeat-why-a-failing-guard-is-not-silence)), which is always
accepted: without it, the machines whose readings are discarded would be exactly the machines that
cannot be seen, and a newly introduced metered id would arrive silently.

Then one gate: `codexClientPayloadAccepted` requires a *complete* weekly window (`remaining_percent` **and**
`reset_at`), a hard invalidation, or a valid `exhausted_until` timestamp. Only the weekly window is
required because not every codex tier meters a 5-hour one (Pro does not; Plus and Team do — a 5-hour
window that is present is stored and shown, [§6.4](#64-availability-read-model-and-lazy-history)); Claude reports are not gated here. An
unacceptable payload is not an error — it returns `{ok:true, ignored:true}` and the caller decides
the HTTP status. `/api/auth/upload` bundles a quota payload with the credential and writes a second,
refresh-verification row for it; that row runs its windows through this same predicate
(`acceptedBundledWindows`), because a write that skipped it was a way back in for numbers the gate
had just refused — BD@chuhuang, on client 2.1.0 and three days past the reporter gate, landed two
such rows on 2026-09-10. This is the same predicate the guard mirrors locally as
`quota_payload_is_reportable`, so a report that would be discarded is never sent
([§3.7](#37-probe-heartbeat-why-a-failing-guard-is-not-silence)).

`ingestReporterHeartbeat` is deliberately far cheaper to satisfy: a heartbeat carries no quota
numbers, so there is nothing to validate and nothing it can corrupt. The only hard requirement is a
reporter identity, and the error string is truncated to 500 characters.

**`lib/reports.js` — sanitize, merge, present.** `sanitizeReport` normalizes an incoming report
(sources, statuses, window shapes, timestamps, `captured_at` per window). `mergeLatestReport` is the
one that carries the sharp rules:

- A hard invalidation that is **older** than a stored report with complete windows is dropped — a
  late-arriving failure must not bury fresher good evidence.
- A hard invalidation or an ineligible plan keeps the previous windows as *stale* evidence
  (`windows_stale`) instead of blanking the account, so the dashboard can still show what was last
  true.
- A window carried over because a newer report omitted it marks the row `windows_stale` only while
  its own `captured_at` is within the window's length. An expired one is not displayed, so it must
  not label the freshly reported windows stale.
- Otherwise the newer report wins per window, and each window keeps its own `captured_at`, which is
  never overwritten by a newer row-level `reported_at`
  ([§6.4](#64-availability-read-model-and-lazy-history)).
- `exhausted_until` (account unusable until T, from a limit-hit probe) is normalized per report and
  never carried forward: a later report without it clears it, and consumers compare it to a clock so
  a stale past value is inert. It exists so the client reports limit-hits as the account-level fact
  they are, instead of fabricating per-window zeros ([§10](#10-selection-algorithm)) (a report the
  merge *accepts* clears it; the two guard branches that discard an incoming report wholesale keep
  the previous value — coherent, since they drop the incoming report entirely, and the next accepted
  report clears it within a client cycle). The refresh-verification upsert forwards the bundled
  payload's `exhausted_until` — that write restates the same client observation, and omitting the
  field would clear the just-ingested deadline under the per-report-evidence rule above.

`statusPayload` / `authPoolStatusPayload` assemble the dashboard dataset from entries, reports and
invalidation state; `lib/account-availability.js` then reduces each account to the single lifecycle
state the table renders.

### 6.7 Admins & owner

Admin standing is configuration, not deployment: the `auth_admins` table (`email, role, added_at,
added_by`) replaces the `ADMIN_EMAIL` env gate. Exactly one row carries role `owner` — the person
who first set the service up — and the roles nest: the owner is an admin plus the sole authority
over the admin list itself.

- **Read**: `/api/status` and `GET /api/admin/flags` return `admin_role` (`owner`/`admin`/null)
  and, for admins only, the `admins` list. Non-admins get `is_admin: false` and no list — who
  administers is not a member-facing fact.
- **Write**: `POST /api/admin/flags` with `add_admin`/`remove_admin` is owner-only (an admin who
  could appoint admins would be an owner in everything but name); flag flips remain open to every
  admin. The owner row is not removable — guarded in SQL (`removeAdmin`) and again in the endpoint
  — and ownership does not transfer through this API. New admins must be company-domain emails.
- **Seeding** (`seedAdminsIfEmpty`, lib/db.js) runs once, on the first read of an empty table:
  `ADMIN_EMAIL` wins if set (a live deployment keeps its admins; first listed becomes owner),
  otherwise the earliest-created `auth_users` row — the first person to set the service up —
  becomes owner. After seeding the env var is dead weight and can be deleted.
- Admin-list changes bump the dashboard revision like any other dashboard-visible write, so open
  Settings tabs converge within a revision poll.
- Every admin (not only the owner) may disable a member; admins themselves cannot be disabled
  ([§19](#19-disabled-users)).

### 6.8 What makes a claude credential usable

A pooled claude credential exists to run inference, so "usable" has to mean "the provider lets this
access token run inference" — and until 2026-09-17 nothing in the system asked that question.
`/api/oauth/profile` (the old upload check) and `/api/oauth/usage` (the worker probe, the guard
probe) both answer for a token carrying profile scope alone. A token that has lost inference scope
therefore passes every check the hub makes, gets accepted into the pool, is served to borrowers, and
reports healthy quota — while every borrower's first real call fails
`403 permission_error: OAuth token does not meet scope requirement`.

That is not hypothetical: `claude-leizhang0121@gmail.com` sat in the pool in exactly that state.
Measured 2026-09-17, one token (`sha256:d28f5eaa…`, minted ~09-04): `/api/oauth/profile` 200,
`/api/oauth/usage` served windows, `/v1/messages` 403. The dashboard showed the account ok all day;
the owner's own `claude -p` and every borrower's call failed. The row's stored `scopes` listed
`user:inference` — those are the scopes recorded in the blob, not the scopes the provider granted the
token, and the two had drifted apart ([AUTH_TOKENS §2](AUTH_TOKENS.md#2-claude-auth)).

`probeClaudeAccessToken` ([lib/token-refresh.js](lib/token-refresh.js)) therefore posts to
`POST /v1/messages/count_tokens`. It sits behind the same scope gate as `/v1/messages`, is evaluated
**before** the request body, and is not metered — so it answers the question for free, and a token
that can infer answers 200 (verified against a freshly minted CLI token, 2026-09-17). Three verdicts:

| Answer | Meaning | Who acts |
|---|---|---|
| 2xx | usable | — |
| 401 | the credential is dead | unchanged: upload 422 `access_token_rejected`; the worker records `claude auth invalid (authentication_error)` and the row stops being served |
| 403 **with** `error.type: "permission_error"` | cannot do inference | upload 422 `access_token_lacks_inference`; worker throws `claude access token lacks inference scope` |

Any other 403 (a proxy page, an org policy) says nothing about scope and is treated as a bad day
upstream — the typed error is the evidence, not the status code.

The missing-scope error is in `AUTH_INVALIDATION_ERRORS` ([lib/auth-status.js](lib/auth-status.js))
deliberately: for the pool it is exactly as unusable as a 401, and the remedy is the same one. It
drives `shouldForceRefreshAfterAuthInvalid`, so the worker refreshes centrally, asking for the
grant's own scopes; if the grant can still mint an inference token the account repairs itself in one
cycle, and if it cannot, the refresh fails and the owner is asked to re-login — instead of the
account staying "healthy" and broken indefinitely. It is a **distinct string** rather than a reuse of
`claude auth invalid (authentication_error)` because the death log's whole value is that the recorded
fact is the observed one ([§12.1](#121-auth_pool_death_events-why-a-death-log-and-not-a-state-table)).

**One refresh per credential, not one per cycle.** A refresh can succeed and still mint a token the
provider refuses for inference — the grant itself lacks the scope. Retrying would be worse than
useless: every successful refresh revokes the access tokens borrowers already hold, so a grant that
cannot infer would revoke every borrower's token every 20 minutes until some refresh happened to be
refused. When the forced refresh's re-probe still reports missing scope, the worker records
`central_refresh: {ok: false, auth_rejected: true, minted_without_inference: true}` against the
`auth_last_refresh` of the credential it just wrote, and `shouldForceRefreshAfterAuthInvalid` skips
that same credential on later cycles. It is recorded as a *refused* refresh on purpose: that is the
verdict `mergeLatestReport` keeps sticky, so a healthy report from a machine holding some other token
cannot flip the row back, and the owner is notified. A new upload changes `auth_last_refresh`, earns
its own single attempt, and — when it is a new refresh-token generation — ends the verdict
([§9](#9-the-disabled_refresh_token-mechanism)).

The guard runs the same check locally (`probe_claude_inference_access`, [§3.3](#33-readingwriting-local-auth-quota_reporterspy)).

---

## 7. Component: Worker

Code: `scripts/probe_auth_pool_worker.mjs`, spawning `scripts/probe_{codex,claude}_auth_blob.py`. Runs on GitHub Actions cron `7 * * * *`, manual dispatch (`.github/workflows/probe-auth-pool.yml`), and the stale-snapshot dispatch endpoint (`/api/cron/probe-auth-pool`). The scheduled workflow installs node 24, the Codex CLI, the Claude CLI, and `pexpect` once, then runs eight probe cycles in the same runner with `PROBE_INTERVAL_SECONDS=1200`.

> The GitHub schedule is **best-effort**: high-frequency cron events can be delayed or skipped. A
> server-side watchdog (§21) dispatches the same workflow when snapshots go stale. Manual or
> watchdog `workflow_dispatch` defaults to one cycle so it does not wait for the scheduled loop.

### 7.1 Run loop (`main`)
1. `authPoolEntries()` → `dedupeEntriesByAccount(allEntries)` → `{canonical, stale}`. Canonical = freshest `uploaded_at` per `(source, account_id)`; rest are stale.
2. **Prune stale** duplicate sessions via `deleteAuthPoolEntryRow` (single-row, **no** account cascade — preserves account-keyed quota/notification state).
3. For each **canonical** entry: `processAuthPoolEntry(entry, {atOnlyMode})`.
4. `summarizePoolHealth(items)` → one `pool_health_snapshots` row per source.

> **Why dedupe before refresh** (`probe_auth_pool_worker.mjs` dedupe comment): multiple sessions of one account each hold an RT from a different rotation generation. Centrally refreshing more than one replays a superseded RT → the provider revokes the whole family. The worker only ever refreshes the canonical session.

### 7.2 Per-entry processing (`processAuthPoolEntry`)
Each cycle decides, **per entry and independently**, whether to probe and whether to refresh:

- **Probe selectivity** (`probeSkipReason`): skip the cloud probe when the client already reported fresh quota (`fresh_client_quota_report`) **or** a client re-uploaded within `PROBE_STALE_MS = 1 h` (`recently_updated`) — *unless* there's no prior report (a brand-new entry is always probed for a baseline). For `quota_only` reports this requires a completed worker inference from the past 20 minutes bound to the exact current pooled credential digest; a fresh quota reading or upload alone cannot suppress the inference check. The shorter refresh interval is deliberately inside the one-hour selection window. Skipping avoids aging a fresh token and cuts load.
- **Refresh selectivity** (`refreshEntryIfNeeded`, when `disabled_refresh_token` ON): compute `accessTokenMsUntilExpiry(authJson, source)`; refresh only if within `REFRESH_THRESHOLD_MS = 1 h` (T-1h) of expiry — **unified for claude and codex**. Refreshed tokens are written back to the pool, and the *probe sees the fresh AT*.
- **Probe** the (possibly refreshed) blob via the source-specific Python probe.
- **Auth-invalid backstop**: if a probe reports a hard auth error in `disabled_refresh_token` mode but the worker skipped proactive refresh because the saved AT expiry looked far away, the worker force-refreshes the cloud RT once and probes again. Only a provider 400/401 from that forced refresh is treated as confirmed `refresh_token_rejected`; a successful forced refresh clears the stale AT failure.
- **A deactivated workspace is not lent.** A probe answering `402 deactivated_workspace` is normalized to `WORKSPACE_DEACTIVATED_ERROR`; `isPoolIneligible` excludes such a report from candidate selection (2026-11-08, `derek@stardust.ai` Team).
- **Delete-unusable** codex auths (Free plan, continuous 401, missing quota details, account-id migrated) (`shouldDeleteUnusableAuthPoolEntry`).
- **Codex passive refresh capture**: if the probe's `refresh_capture` shows the codex CLI self-refreshed, write the refreshed blob back. (Coexists with proactive refresh without double-rotation: after a proactive refresh the AT is fresh, so the CLI won't refresh again.)
- Persist the merged quota report (`upsertAuthPoolQuota`).

Result per item carries `central_refresh` (attempted/ok/rejected) and a probe status, aggregated into the health snapshot.

### 7.3 Probe mechanics
- A quota read fails on two conditions, reported separately: `codex returned no rate limits` and `codex returned no quota window of a duration this hub models`. The second records `usage_summary.observed_windows` — the `window_minutes`/`used_percent` the response did offer — because `codex_window_key_for_minutes` places only 300 and 10080 and anything else is dropped. Numbers only, never a token or an id. **A missing `info` is not one of the conditions**: it carries `model_context_window` and token counts, nothing about quota, and gating on it discarded complete correct windows — `starbench@stardust.ai` reported six such failures on 2026-09-07/08 and the one measured at 2026-09-08T09:57:45Z carried `primary {window_minutes: 10080, used_percent: 0}` on the plan bucket. `model_context_window` is null when `info` is absent.
- **A lapsed plan is its own error.** When no window can be placed *and* the response's `plan_type` is `free`, the probe reports `codex account is on the Free plan` (`CODEX_FREE_PLAN_ERROR`) with `plan_name: "Free"`, and `source_needs_replacement` treats it as an availability trigger so the guard rotates off the account. Measured 2026-10-24T18:21Z on `shawn.hou@preseen.ai`: the credential still claimed Pro, codex answered `plan_type: free` with a single `window_minutes: 43200` (30-day) window at 100% used, `secondary: null`, yet `codex exec` still succeeded (credits balance ~42k). Last good reading was 14:30Z; 14 consecutive failures followed, each toasted "额度探测已连续失败" and none rotated, because a generic error carries no verdict. Both conditions are required: a lone `free` label is the upstream mismatch §6 warns about (and the hub still judges Free-ness from the credential, `isPoolIneligible`), and a `free` label on a reading with a placeable window is just a quota reading. Not modelled: the 30-day window itself — a Free seat is dead to the pool, so a `1month` key would only add surface everywhere windows are read.
- **Codex** (`probe_codex_auth_blob.py` → `quota_reporters.probe_codex`): runs the Codex CLI against the blob, reads `token_count` rate-limit windows, and with `capture_refreshed_auth=True` lets the CLI **self-refresh** and captures the before/after token diff + `refreshed_auth_json` (the **`refresh_capture`**). Report: `status, error, account_id, email, plan_name, windows{5h,1week}, model_context_window, usage_summary, refresh_capture`.
- **Claude** (`probe_claude_auth_blob.py`): materializes the blob into a temp `HOME` and runs `claude -p /usage`, parsing the plaintext windows with `parse_usage_windows` (~1.5s, no inference turn, no session registered on the pooled account). The temp `HOME` gets `remoteControlAtStartup: false` / `autoUploadSessions: false`, and only whitelisted `~/.claude.json` keys (`CLI_STATE_ALLOWED_KEYS`) are restored. **No `refresh_capture`** (Claude never self-refreshes here); `model_context_window` is always null. A dead access token is invisible in that output (exit 0, header only, no windows), so the worker gates on `probeClaudeAccessToken`'s **401** and maps it to `claude auth invalid (authentication_error)`. **Plan B** (`--mode tui` / `PROBE_CLAUDE_MODE=tui`) keeps the original `pexpect` UI driver + statusline scrape.

---

## 8. Ops scripts

### 8.1 assess_health.mjs
Reads `.env.local` if env unset, then: (1) **abuse scan** over `authPoolQuotaLatest` — any abuse-class error → `VERDICT: ABUSE_SUSPECTED`, **exit 3**; (2) per-source **hard-dead trend** over a window (default 4 h) from `pool_health_snapshots` → `CLIMBING`/`flat`/`falling` + central-refresh ok/dead-RT counts. **Exit 0** contained, **1** climbing, **2** no creds, **3** abuse.

### 8.2 invalidated-auth notifications
`lib/invalidated-auth-notifications.js` + the daily cron: an account hard-dead ≥24 h triggers one email to its latest uploader (Mailgun), repeated at most every 24 h; recovery clears the state. `first_invalidated_at` is the **earliest contiguous** invalidation found by scanning the event log backward (`lib/db.js:200-241`), so a recovered-then-failed account resets the clock.

### 8.3 Blob migration
`migrate_auth_blobs_to_object_storage.mjs`: three modes (`scan` / `write-only` / `apply`). Per row it writes the envelope to Tigris, **round-trip verifies** (`readAuthBlob` must equal what was written), then in `apply` mode nulls the inline columns under an **optimistic-concurrency guard** (the UPDATE's WHERE re-checks the exact old ciphertext and `rowsAffected===1`, else throws). Backs up candidates to JSONL first.

---

### 8.4 check_reporter_uptake.mjs
Answers one question before the reporter gate's phase date fires: *who would it refuse right now?*
It reads `client_version` from `auth_pool_user_fetch_stats` — **not** `token_usage_reporter_state`,
which only ever sees clients that already report usage and therefore excludes exactly the population
at risk ([§9b](#9b-the-premium-share-gate-libpremium-ratiojs)).

### 8.5 purge_contaminated_usage.py
Removes usage buckets recording physically impossible volumes (the cumulative-as-delta bug re-emitted
whole session cumulatives as fresh usage; one pass removed 79 rows holding 86% of all recorded
volume). Since 2.4.0 the same bound is enforced at ingest
(`TOKEN_USAGE_IMPOSSIBLE_BUCKET_TOKENS`, [§16.3](#163-ingest-post-apitoken-usage--ingesttokenusagebatch)),
so the script is a cleanup tool for rows written before that, not a standing defence.

`--threshold` lowers the line for a historical repair, and below the impossible line it requires
`--provider`: claude's counters are per-message absolutes and cannot be mis-differenced, so a large
claude bucket is real usage and deleting it would be destroying data to tidy a codex problem. The
repair line is `HISTORICAL_REPAIR_BUCKET_TOKENS = 1e8`, chosen from three agreeing measurements —
claude's 748 buckets top out at 72.1M; codex user-days with no bucket ≥1e8 top out at 97.7M; and
codex matches claude at the median (3.0M vs 3.7M) before diverging to p99 543M and max 981M. The
tail is the bug, not the work. Contamination below the line survives by construction, so the repair
makes the numbers defensible rather than exact.

Backs up before deleting, supports `--dry-run`, and talks to Turso over its
HTTP API rather than `@libsql/client` because this host resolves the Turso name into Tailscale's
intercepted range, which curl and urllib traverse but node's TLS stack does not.

### 8.6 repair_latched_quota_rows.py
Rewrites `auth_pool_quota_latest` rows the merge guard froze on a pre-reset window
([§6.6](#66-quota-ingest-and-report-merge), [§14](#14-sharp-edges--known-issues)). The event log is
untouched by the guard, so the repair is a **copy, not a reconstruction**: the newest event carrying
a complete plan-bucket weekly window is written over the frozen row, column for column (both tables
have identical columns by design), with `windows_stale` cleared. An event with no windows — an
exhausted account, or since client 2.7.0 a reading that belonged to another bucket — proves nothing
about the plan window and is never a repair source.

Dry-runs by default, `--account` narrows to one, `--apply` writes after backing every affected row up
to `latched-quota-rows-<stamp>.json`, and it re-runs its own detection afterwards and exits non-zero
if anything is still latched. Uses the Turso HTTP API for the same reason as
[§8.5](#85-purge_contaminated_usagepy).

**A cleanup tool, not a standing defence.** Until the guard itself is keyed on something other than
reset-time arithmetic, a repaired row freezes again the next time that account takes a Full reset.

### 8.7 recompute_local_token_usage.py
A **diagnostic**, not a repair tool. It re-derives what a machine believes it used, by parsing every
codex rollout and claude transcript **from its first byte** with the fixed delta logic, and prints
that against the hub (`--compare --hub-user EMAIL`), per day and provider. Repairing is the
reporter's own job ([§16.4](#164-one-time-history-repair)) — writing from here would be one machine
overwriting rows it cannot see.

Compared at **day** granularity on purpose: offline and live attribution can disagree about which
account a quarter hour on a switch boundary belongs to, and daily totals do not care.

The number to read is the per-provider ratio. Claude is structurally immune to the cumulative bug,
so the hub's claude figures were always right — a recompute that reproduces them exactly has proved
both that the pipeline is correct and that this machine is the whole of that user's reporting.
Measured on Derek's machine over 2026-08-15..09-06: claude hub 4.992B vs local 4.995B (**1.00x every
single day**), codex hub 27.774B vs local 20.868B — the gap being contamination that survived the
1e8 purge.

### 8.8 start_frontend.mjs
`start_frontend.mjs` serves the static dashboards locally on `FRONTEND_PORT`
(default 6088, `127.0.0.1` only), without the API.

---

## 9. The `disabled_refresh_token` mechanism

**Problem.** Rotating OAuth refresh tokens: each refresh returns a *new* RT and invalidates the old one. Share one full credential across N machines and every machine's refresh orphans the others' RTs — a cascading death spiral that empties the pool.

**And a second, sharper edge:** a refresh also **revokes the access tokens already issued** for that grant ([§11](#11-token-refresh-architecture)). So refreshing does not merely orphan other custodians' *refresh* tokens at some future point — it kills whatever they are using **right now**. Any component that refreshes owes the new AT to everyone still holding the old one, in the same operation.

**Solution (flag ON).** The hub becomes the single point of refresh:
1. **Serve AT-only** — `fetch-best` strips the RT to a placeholder before serving ([§6.1](#61-fetch-best-the-borrow-path)). Borrowers can use the AT but cannot rotate the shared RT.
2. **Reject stripped-RT uploads** — the poison guard ([§6.2](#62-stripped-rt-poison-guard)) keeps the real RT in the pool intact.
3. **Uploads are verified by probing, not by refreshing (claude).** A refresh proves the refresh
   token works but revokes the access tokens already issued, so verifying an upload destroyed what
   the uploader was using and drove it to re-mint — the loop in
   [`AUTH_TOKENS.md` §6](AUTH_TOKENS.md). `probeClaudeAccessToken` asks the profile endpoint instead:
   a live access token is itself evidence the refresh token is unspent, since only a refresh could
   have spent it and that would have killed the access token. The response sets
   `local_auth_untouched` and the client strips immediately. The gap this leaves — a session revoked
   out-of-band kills refresh tokens while issued access tokens live on — costs borrowers nothing,
   because they consume access tokens; the dead refresh token surfaces at the first renewal that
   needs it. A Codex upload is stored without a hub refresh (refresh happens only after AT expiry, §3.5).
4. **Uploader goes AT-only too** — a Codex full-RT upload returns `local_auth_untouched` and the
   client strips its local RT without waiting for a Hub-minted replacement. Claude's
   verification-refresh path still returns `refreshed_auth_json` (AT-only), which the client installs
   *before* stripping its local RT.
5. **Hub refreshes centrally** — the worker proactively refreshes near-expiry ATs ([§7.2](#72-per-entry-processing-processauthpoolentry)) and clients pull fresh ATs via `refresh_current`.
6. **Every Hub rotation is serialized by RT generation.** `auth_pool_refresh_leases` holds a
   short lease keyed by `(source, account_id)` plus an HMAC fingerprint of the RT (never the RT).
   Upload, fetch-best's id-token/`refresh_current` paths, and the worker all claim it before calling
   OAuth. Worker and fetch-best re-read the canonical encrypted blob after claiming and refuse a
   fingerprint mismatch as `refresh_superseded`, so an invocation queued behind a completed rotation
   cannot replay the old single-use RT.
7. **The hub spends a Codex RT only after the AT expired.** `hubRefreshDue` gates the worker,
   `refresh_current` and fetch-best; the worker probe runs with the RT stripped so the CLI cannot
   self-refresh. This replaced the 2026-09 `refresh_handoff_state` freeze, which left most pooled
   Codex accounts unprobed for days and did not reduce deaths (15 of 22 pending on 2026-09-23; 18
   deaths in the 7.5 days after it shipped versus 13 before).

**Lifecycle of one account under the flag:**

```
client uploads full auth
      │
      ▼
hub verifies it by REFRESHING  ──►  pool stores the new real RT
      │   (this revokes the access token the uploader is still using)
      ▼
response carries refreshed_auth_json (AT-only)
      │
      ▼
client INSTALLS it  ──►  then strips its local RT  ──►  state = fetched_from_auth_pool
      │                       │
      │                       └─ no working AT in hand ──► strip WITHHELD, real RT kept for next cycle
      ▼
    ┌─────────────────────── steady state, AT-only ───────────────────────┐
    │                                                                     │
    │  worker probes + central-refreshes (T-1h) ──► borrowers fetch AT-only│
    │                                                                     │
    │  local AT near expiry ──► refresh_current ──► hub serves a fresh AT  │
    │  local AT revoked early ──► probe fails ──► source_needs_replacement │
    └─────────────────────────────────────────────────────────────────────┘
      │
      ▼
RT truly dead (revoked elsewhere) ──► hard-dead ──► machines using it fetch a healthy account; latest uploader is mailed to re-login
```

**Who may declare the pooled credential dead.** Only the worker ever presents the pooled refresh
token, so only its `central_refresh.auth_rejected` is evidence about the blob the pool hands out. A
client's healthy probe describes the credential on *that machine*, which may never have been
uploaded. `mergeLatestReport` therefore keeps a standing central-refresh rejection until something
proves the pooled blob itself works — a verified upload (`token_refresh.source === "upload"`) or a
successful central refresh.

**A verdict is about one refresh token, not about the account.** A codex upload the hub verifies
proves itself by being refreshed on the way in (`token_refresh.status: "refreshed"`). Two uploads are
not refreshed: a claude upload is only probed, and a codex custody upload is deferred until the
uploader's app-server hands the refresh token over ([§3.5](#35-disabled_refresh_token-client-behavior-phase-4-strip)).
Until 2026-09-17 no claude upload could lift a rejection: `claude-leizhang0121` put a fresh, working
refresh token in the pool at 07:42 and kept being told to re-login, because the account still carried
the verdict recorded at 09-16 18:00 against the token that upload had just replaced. Until 2026-09-22
the same held for every deferred codex upload: `bd@stardust.ai` re-logged in and uploaded at 21:39Z
with a bundled probe reading 5h 96% / week 69%, and the dashboard went on saying "refresh token
rejected · usable until" the *new* access token's expiry, on the strength of a 09-14 rejection of the
token that upload replaced.
`uploadSupersedesRefreshVerdict` ([lib/auth-status.js](lib/auth-status.js)) lifts it when the
upload replaced the pooled blob, carries a **real** refresh token whose HMAC fingerprint differs from
the pooled one, and has an access token seen working. For claude that is the upload's own inference
probe (a refresh revokes earlier access tokens, so a live one witnesses an unspent refresh token
beside it). For a deferred codex upload the hub may not present the credential at all, so the
witness is the probe the guard bundled with it — `bundledProbeWitnessesAccessToken` accepts it only
when its `access_token_fingerprint` is the SHA-256 of the access token being
uploaded, and it carries a provider meter (`usage_summary.meter.limit_id`), i.e. the provider
authenticated that token and returned rate limits for it. That includes an out-of-credits answer:
`hr@stardust.ai` re-logged in at 22:11Z the same day, its probe was metered but "workspace out of
credits", the guard withheld it as non-quota, and the owner's guard kept printing
`repair required -> hr@stardust.ai`. A token refused before any meter proves nothing, and a CLI
rotation between probe and upload breaks the fingerprint match. The upload then writes
`token_refresh: {status: "new_generation", source: "upload"}`, which ends the old verdict but leaves
`refresh_validity` at `unverified` — nobody refreshed the new token, and the report does not claim it.
The first central refresh after expiry is what tests it, and a refusal there records
a fresh verdict against *this* token.
A re-upload of the *same* refused token, or a borrower's AT-only blob merged into the stored one, is
not a new generation and changes nothing: that is the flip-flop that kept `claude-qpt0311` "just
invalidated" for ten days.

Symmetrically, an AT-only client's 401 is not allowed to declare death
either ([§3.5](#35-disabled_refresh_token-client-behavior-phase-4-strip)): it holds a placeholder RT
and has nothing to present. Evidence follows whoever holds the refresh token.

**Safety properties.** Because borrowers can't refresh, they can't cause cascade. The unique *new* risk is many machines sharing one AT → provider abuse pushback; this is monitored separately ([§8.1](#81-assess_healthmjs), abuse-class scan). Observed data: 0 abuse-class errors; all failures are RT-class.

The flag defaults OFF (`getFeatureFlag("disabled_refresh_token", false)`), so deploys are inert until an admin flips it on the dashboard.

---

## 9b. The premium-share gate (`lib/premium-ratio.js`)

### Why a share and not a volume cap

Users solve a problem inside one conversation, so every turn replays the whole context. Measured on
the pool, `gpt-5.6-sol` carries 26.2B raw tokens against 787.6M fresh ones: **33 replayed tokens per
new token**. That ratio is a mechanical consequence of not throwing the context away, not a choice —
capping absolute volume would penalise finishing a task, and the workaround it teaches (start a new
session, lose the context, redo the work) costs more than it saves.

Model selection *is* a choice, made fresh on every turn. So the hub caps the share of a user's usage
that goes to premium models, and leaves absolute volume unlimited.

### The metric

`modelCost(modelId, counters)` (`lib/model-tiers.js`) prices usage from a per-model **rate card**
rather than counting tokens: fresh input (`input_tokens − cache_read_tokens − cache_write_tokens`),
cache reads, cache writes and output are each charged at their own per-million rate. The
subtraction relies on the stored counters having one meaning for every provider (§16.1): cache read
and write are subsets of input. `modelCostSql()` — exported as
`MODEL_COST_SQL` — is the SQL twin of that arithmetic, kept so the gate and any dashboard cannot
drift. `premiumShare({ premiumCost, totalCost })` is then simply `premiumCost / totalCost`.

Unknown ids are still priced by family prefix (`gpt-`, `claude-`, `codex-` fall back to a
representative model's card). Only something with no card at all returns `null`, so callers can tell
"the pool does not pay for this" from "priced at zero".

`PREMIUM_MODEL_IDS` is a **blacklist**, not an allow-list of cheap models, so an unrecognised id is
**not** premium. That is deliberate now that the list only drives a notice and never a refusal: a
miss costs one missing hint instead of a wrongly throttled user. **Cost, not membership, decides who
gets held back.**

### Where the gate sits

`api/auth/fetch-best.js` consults it before **both** fetch paths. 82% of pool traffic is
`refresh_current`, so a gate covering only account switches would leave the subsidy that actually
matters — the hub keeping one account's access token alive indefinitely — untouched.

### Cooldown, not a block (non-contributors)

The supply rule below rations by waiting. A non-contributor's first fetch request while the pool is
short starts a `PREMIUM_RATIO_COOLDOWN_MINUTES` wait and is refused; the first request after that full
interval may be served. One flat duration, no per-path or per-severity multipliers: a second dial
would only make the rule harder to reason about. The fair-share cap is deliberately *not* a
cooldown (below): it opens no cycle and does not end on a timer. `cooldown_started_at` is written only when the cycle is empty, so retrying a refused request
does not restart the clock. A successful `served` / `refreshed_current` clears the completed cycle;
the next request, if the scarcity condition still holds, starts a new wait. The ordinary selection
path clears only after the auth and response are fully prepared, and an unsuccessful candidate
search never clears it, so a preparation failure cannot charge a second wait before another handoff
attempt.

Measured re-fetch intervals: the heaviest users return every 5–15 minutes (they hold AT-only
credentials under `disabled_refresh_token` and must keep coming back), so a cooldown slows them to
one fetch per interval but never stops them. That is right for somebody who only lacks an upload,
and it is why overdrawing a short pool gets a cap instead.

### Reporter gate: version travels with the request

The gate reads `client_version` off the fetch-best request body, **not** from the last usage batch.
Two traps this avoids:

- A fresh install's first act is to fetch auth, before it has any usage to report. Inferring the
  version from usage history would leave it permanently unrecognised and permanently refused.
- The collector only posts when there IS usage, so "no recent report" is indistinguishable from "took
  the afternoon off". Refusing on report silence would deadlock anyone back from leave: no auth means
  no usage, and no usage means no report to lift the refusal with.

Report silence therefore only ever produces a *notice*. Only an outdated (or absent) request version
produces a refusal, and the fix — letting `self_update_skill()` run — is available whether or not the
hub is serving that user.

### What usage costs, and who gets held back

Usage is priced from the vendors' public rate cards (`lib/model-tiers.js`), not from a hand-tuned
weighting. Only the RATIOS matter: the pool runs on subscriptions, but OpenAI's own price-cut notice
says the Terra/Luna reductions "are also reflected in how usage is counted against paid
subscriptions when using Codex and ChatGPT Work" -- subscription credit burn tracks API pricing.
Current rates, promotions included (Derek, 2026-09-24): the spend column and the fair-share cap read
what the pool is burning today. This reverses an earlier "standard rates only" rule. The cost is
maintenance: GPT-5.6 Sol's $4/$20 is promotional through at least 2026-11-21, and when it ends its
row in `lib/model-tiers.js` has to move back to the $5/$30 list rate by hand.

The previous formula weighted output at 1x input. Every rate card puts it at **5-6x**, so output was
systematically under-counted -- and that error had a direction: it under-weighted agent fleets and
over-weighted long-context replay, the exact opposite of what the mechanism is for.

A model the pool does not pay for -- somebody's own DeepSeek key, a self-hosted Qwen -- costs zero
and adds nothing to demand. That is the point, not a loophole: moving work off the pool is the
behaviour rationing exists to encourage. Unrecognised models *within* a pooled family
(`gpt-`, `claude-`, `codex-`) are charged that family's top rate, so a new flagship cannot read as
free before somebody prices it.

The fallback only guards against reading as free; it is not a price. A model left on it for long
misprices the shares in both directions. On 2026-09-24 eight pooled models seen in production had
never been priced: Opus 5.5 read at Fable rates (2.5x its real $4/$20) and GPT-6 Luna at GPT-5.6
Sol's (50x), while GPT-6 Astra ($10/$50, now the `gpt-` fallback) read at half its price. Pricing
them moved the 7-day team spend from $11,688 to $10,007, and moved individual shares enough to
matter to the gate: derek $8,671 → $5,440, shawn.hou $1,865 → $3,038. (Switching GPT-5.6 Sol to its
promotional rate the same day took the 7-day total on to $9,576.)

The premium list covers every flagship-tier model on the card: GPT-5.6 Sol, GPT-6 Astra, GPT-6.2
Astra, Fable 5/5.1/5.2, Opus 4.8/5/5.5. The notices recommend GPT-6 Luna for Codex and Sonnet 5 for Claude. Adding
Astra, Opus 5.5 and Fable 5.1 put nearly every active user over the 50% premium-share hint on
2026-09-24 (7-day: shawn.hou 1% → 96%, lingling.zhang 0% → 70%, derek 71% → 86%). That is accurate,
because the team has moved onto exactly those models, and the hint stays advisory. When a new model shows up
under `token_usage_15m.model_id`, price it from the vendor pages cited in `lib/model-tiers.js`.
The same miss recurred two months later. On 2026-11-27 seven pooled models seen in the previous 30
days had no row -- GPT-6.1 Sol (76B input tokens, 12 users), GPT-6.1 Terra, GPT-6.2 Sol and Astra,
Fable 5.2, Sonnet 5.5, Haiku 5.5 -- and all read at their family's top rate. GPT-6.2 Sol is 1/5 of
GPT-6 Astra's price on every field, so derek's 3-day codex spend read $624 against a $618 cap, $540 of
it 6.2 Sol; priced, it is $111 (the whole 3-day codex pool spend went from $846 to $150). The newer
cards also stopped discounting cache reads to a tenth (GPT-6.1/6.2 and Sonnet 5.5 at 1/20, Fable
5.1/5.2 at 1/40), which matters here because replayed context is most of the volume. `gpt-reserve`
(Codex's "Luna Reserve" fallback allowance) has no published price; it is charged as
GPT-5.6 Luna, the model it runs.

**Premium share only ever advises.** It is a proxy for "you are expensive", and once usage is priced
there is no reason to enforce a proxy instead of the thing itself -- a user at 90% premium on a tiny
volume costs the pool nothing. The list is now a blacklist: missing from it costs a hint, not a
refusal. What the share is still good for is naming the one concrete action that makes somebody
cheaper.

**Refusal targets the real failure: a short pool, overdrawn.** While the pool is scarce (below),
each user may spend up to a **fair-share cap** over the scarcity window, and whoever is over it
stops being handed capacity -- no new account, no renewal of a borrowed one -- until they are back
under it (`fairShareCap`, `fairShareFromState` in `lib/pool-scarcity.js`). There is no cap at all
while supply covers demand: a heavy user during abundance is just somebody getting their job done.

The cap is **max-min fair** (water-filling). With `r = available_points / demand_points` from the
stored scarcity verdict, it is the largest `c` with `Σ min(spend_i, c) ≤ r · Σ spend_i`: light users
are covered in full and the whole shortfall comes from the people above `c`. `r` is a ratio of quota
points to quota points, so it applies to dollars unchanged -- no points-to-dollars conversion has to
be invented. It assumes the next week looks like the last few days, which is the assumption the
scarcity verdict already makes. Spend is priced dollars (`MODEL_COST_SQL`), never raw tokens.

What counts as spend is `poolUserCosts`: the requesting source only (scarcity is per source), the
same 3-day window as the burn, and **only accounts in the pool** -- the verdict measures the pool's
accounts and nothing else, so a personal account it never held is no claim on what it rations. A
user's **own uploads count**: their quota is part of the supply everyone else draws on. Renewing an
own upload stays exempt (below), so an over-cap owner keeps their own account and loses only the
ability to borrow. The cap is computed on every fetch from one query, so the user's standing and the
cap they are judged against can never come from different arithmetic; `api/users.js` runs the same
functions per source for the Users page. Both go through `poolFairShare`, which reads the stored
scarcity verdict first and scans spend **only while the pool is scarce**: a healthy pool has no cap
(`fairShareFromState` returns null whatever anyone spent), so the scan had nothing to feed and was the
largest reader in the database.

The cap is not a wait. A refusal (`fair_share_cap`, notice title `取号已暂停`) opens no cooldown
cycle and carries no `retry_after_seconds`: it lasts exactly as long as the user is over, and lifts by
itself as old usage leaves the window or quota arrives and the cap widens. `forced` does not lift it
-- the shortcut skips a wait and this is not one; a flag any client can send would otherwise make
the cap optional for exactly the people it exists for.

It replaced the 80th-percentile demand-share cooldown on 2026-11-04. That rule had two gaps the
2026-11-03/04 shortage showed. It was a rank, not a level, so it ignored how big the gap was. And it
was a 30-minute cooldown: whoever was over the line was still served once every half hour. One serve
of a codex access token lasts about 10 days (§11), so the heaviest user kept drawing. shawn.hou was
refused 12 times by `demand_share_cooldown` on those two days and was still served
`starbench@stardust.ai` at 11-04 09:15Z. He then spent 46 亿 tokens on it over the next 20 hours.
Replayed over 2026-10-20..11-05 with a 3-day window, the cap ranged $2.6k-$7.3k per 3 days.
shawn.hou was over it at every scarce point, derek at two of six, and nobody else at any. That
replay rebuilt supply from `auth_pool_quota_events` and only approximates the stored verdicts.

What the cap cannot do is take back an account already handed over: a refused user keeps the token in
hand until it is drained or expires. Rotating the grant would revoke it (§11), but also every other
borrower's copy, so it is not done.

### Scarcity: rationing only bites when there is something to ration

Throttling during abundance is pure friction -- nobody gains from slowing a heavy user while there is
quota to spare. `lib/pool-scarcity.js` decides whether the pool is on track to run dry, and the
fair-share cap and contribution cooldown are inert unless it is.

Demand uses the same unit as supply, percentage points of weekly quota. Over the last **3 days**
(`SCARCITY_BURN_WINDOW_DAYS`), `WEEKLY_BURN_SQL` takes the net decline from the first to the last
observation for each account and provider week, floors it at zero, then sums across accounts and weeks.
The daily average and each user's spend use the same window. A 24h replay over 2026-10-20..11-05
put the Codex cap between $2.4k and $26k, while the 3-day mean kept it within $2.6k-$7.3k.

The same allowance can have different readings from the API and the CLI. Adding every downward move
recounts the same usage when reports alternate. Reset times are grouped by their distance from the
latest reported reset in whole weeks. This keeps second-level differences together and assigns a late
report with an old reset time to the correct week. For accounts with dated readings, the calculation
uses those readings to keep the weekly boundaries. For an entirely undated series, it measures one
net decline. The horizon is 7 days to match the quota cycle. Each renewal within the horizon adds
the full 100 points to supply, giving the pool the benefit of a pending reset.

On 2026-11-29, five machines reporting the only Claude account produced 290 points of downward
moves for a net decline of 30 points. Replaying the production snapshots put 7-day demand at 70
points against 100 available including the pending reset, clearing the false fair-share refusal.

Measured on 2026-08-20 the codex pool was in deficit: 403 points/day burn against 941 in hand plus
1400 renewing, a runway of 5.8 days against a 7-day horizon. Claude had 32 days.

Missing or stale state (`SCARCITY_STATE_MAX_AGE_HOURS`) reads as **not scarce**. A broken cron must
fail open: throttling people on the strength of missing data is worse than letting a busy week
through, and a stale verdict is missing data wearing a timestamp.

The recompute runs in the probe worker right after fresh quota snapshots land -- the 3-day window
function over `auth_pool_quota_events` is far too heavy for the fetch path, which reads one stored
row instead.

### Supply: rationing demand cannot create quota

Every other rule here rations demand, and no amount of rationing puts a single point of quota into
the pool -- when it runs dry the only remedy is another account in it. Supply therefore gets the same
treatment demand does: `hasHealthyUpload` (one entry uploaded by this user that the pool can actually
lend -- not a dead login, not a Free plan; a *drained* account still counts, since being drained is
what a shared account is for -- including one that reports only `exhausted_until` with no windows at
all) decides whether the same cooldown applies while the pool is scarce.

"Free" is judged from the **credential** (`auth_pool_entries.plan_name`, the id_token claim), in all
three SQL sites that ask — `HEALTHY_POOL_ENTRY_SQL`, the owner's invalidated-entry lookup, and the
scarcity supply count — never from `auth_pool_quota_latest.plan_name`. That row is whoever reported
last, and a borrower's report names no plan, so the NULL made `NOT (... OR plan_name = 'Free')`
evaluate to NULL and the owner's healthy upload vanished from both the contribution check and the
supply count the moment anyone borrowed it. Measured 2026-10-17: 10 of 19 pool entries had a NULL
latest plan, 5 passed the predicate as written and 15 do once the plan comes from the credential;
melody.xu's one healthy Codex upload (`yx4478@nyu.edu`, borrowed by another user) was counted as
nothing, which is what put her in `contribution_cooldown`. Comparisons use `IS` / `IS NOT`, the
null-safe forms.

This is not payment for access, and the numbers are why it cannot be. Over 14 days to 2026-08-27,
half the people who fetched had never supplied anything, but they accounted for 7.4% of priced spend
-- refusing them outright would have recovered almost nothing while locking colleagues out of a
company tool over a Free plan or a broken login. What the pool actually lacked was accounts: 9
suppliers against 28 borrowers, with 718 `no_better_auth_available` refusals in the window. So the
rule buys supply rather than saving demand: a non-contributor is warned while the pool is healthy,
and during scarcity draws once per cooldown instead of every five minutes, keeping the account
already in their hand. Becoming a contributor means putting a working account in the pool.

**The reporting gate is deliberately NOT scarcity-gated.** It is a measurement precondition, not a
rationing rule. Gating it would be self-defeating: nobody fixes their reporter during abundance, so
when the pool does tighten those users still have no measurable share and the cooldown -- the actual
rationing rule -- cannot reach them. The meter has to be running before it is needed.

**`require_contribution` — the admin's hard mode.** A dashboard flag (Settings tab, default OFF)
that turns the soft supply rule above into a precondition: while ON, a fetch from somebody with no
healthy upload is refused outright (`contribution_required`, no retry window), abundance or not —
it is an explicit access decision by an admin, not a scarcity-triggered rationing rule, so the
scarcity fail-open principle does not apply to it and the flag itself is its kill switch. It is
also deliberately independent of the `premium_ratio_enforcement` kill switch: turning ratio-gate
refusals off must not silently disarm an access rule an admin chose to enforce
(`api/auth/fetch-best.js`). A person whose only upload died counts as a non-contributor here, so
with the flag ON they are refused until they re-login and upload again (the owner-handback that used to
exempt them was removed 2026-12-10, because it also left their machines without any account). The refusal
notice (`contributionRequiredNotice`) names the admin decision, what counts as a valid account,
and that renewal of the account currently in hand will also require contributing once its access
token expires.

**Owner renewal is not rationed.** A `refresh_current` request for an account the caller uploaded
(`uploader_email` equals the token's email) bypasses the fair-share, contribution and
`require_contribution` gates. The hub is only keeping the caller's own
contribution alive, and an AT-only owner has no other way to mint a token: derek@'s claude access
token lapsed during a (since replaced) demand-share cooldown on 2026-10-15, the hub refused 411 renewals of his own
account over 14 days, and the CLI stayed logged out. The exemption covers the renewal only — if the
pooled copy cannot be served in place and the request falls through to choosing another account, it
is evaluated again as a switch and rationed like any other. A served owner renewal is logged as
`owner_refreshed_current`, not `refreshed_current`: the latter completes (clears) a running cooldown
cycle, and a renewal is not a hand-over, so the owner's next real switch must finish the wait it
already started rather than queue for a fresh one. The version floor
(`reporter_upgrade_required`) is bypassed too, as it is for owner renewals. Of 2,370 renewals served
2026-10-02..16, 369 were on the requester's own account; the cooldown log cannot tell renewals from
switches, so the 679 cooldown refusals on an account the requester uploaded (two users) bound the
change from above.

**Forced fetch — the desktop shortcut.** `~/Desktop/刷新code账号.command` (and the Windows
launcher) runs the guard with `--force`; `fetch_best_auth` then sends `command: "force"` on the
Codex fetch that cycle makes. The hub (`forced` in `api/auth/fetch-best.js`, honoured for
`source == "codex"` only and for the exact string `force`) lifts the **cooldown** for that request:
the contribution wait is skipped, the notice becomes the ordinary warning rather than `取号已限速`,
and the request is served like any other. Everything that is not a wait stays: the version floor
and unreported-consumption gate (measurement preconditions), `require_contribution` (an admin
access decision), and the fair-share cap, which is a level rather than a wait. The flag opens no cooldown cycle and consumes
none, so the next ordinary request is rationed as before; a *served* forced request completes a
running cycle exactly as an unforced served one does. `--force` does not make the cycle fetch when it
otherwise would not: a healthy, unexpiring account is still left alone, so the shortcut only helps
someone whose guard is being held back. Only the shortcut passes it -- the scheduled guard never
does.

The limit of this design is that the flag is a client assertion: anyone holding a personal token can
send `command: "force"` by hand and skip the wait for any request, so the cooldown is a nudge to
the guard's own cadence rather than a hard cap on a determined caller. That is why the fair-share
cap ignores the flag. It is not recorded separately
in the fetch log. Rationing was already client-cooperative in this sense (the guard chooses how often
to ask); if forced calls turn out to be abused, the fix is to rate-limit the flag per user, not to
trust it less.

### Schedule and kill switch

Phase dates are hardcoded in `lib/premium-ratio.js` and cumulative:

| Phase | From | Behaviour |
|---|---|---|
| notice | always | Notices ride on every response; nothing is refused |
| reporter_gate | `PHASE_REPORTER_GATE_AT` | Outdated clients refused |
| cooldown | `PHASE_COOLDOWN_AT` | Non-contributors cooled down while scarce |
| fair_share | `PHASE_FAIR_SHARE_AT` (2026-11-09) | Over-cap users refused while scarce; before it they get `fair_share_warning` |

`PREMIUM_RATIO_REPORTER_GATE_AT` / `POOL_COOLDOWN_AT` / `POOL_FAIR_SHARE_AT` override the dates (for a canary, an
emergency rollback, or reaching a phase from a test). The `premium_ratio_enforcement` feature flag
is a separate live kill switch: it stops refusals within one request while advisory notices keep
flowing. Notice wording follows the actual response, not merely the fact that scarcity exists: only
a request refused inside its cooldown carries `contribution_cooldown` and the title `取号已限速`, and
only a request refused by the cap carries `fair_share_cap` and `取号已暂停`; the first allowed request,
a request after the interval, a kill-switch bypass and an owner renewal
carry the corresponding warning instead. Turning enforcement off must never turn the warning off or claim a served request was
refused.

Clients surface notices through `notify_hub_notices()` (`quota_guard.py`), once per notice code per
`repeat_seconds`, which the hub sends on every notice so the cadence can be re-tuned without a
client release. Each notice picks one of two cadences (`lib/premium-ratio.js`): a notice about
something holding the user back right now (an outdated client, reporting debt, a live cooldown, a
refused fetch, an empty pool) repeats every 6 h, because acting on it changes their situation within
the hour; an advisory that refuses nothing and reports a rolling figure (`premium_ratio_warning`,
`fair_share_warning`, `contribution_warning`) repeats once per 24 h, because the number it reports
cannot move faster than the window it is measured over. The guard runs every 15 minutes; a toast on
every run would train people to dismiss it without reading, which is the opposite of what a warning
is for -- and so would the same seven-day percentage four times a day (2026-09-09: two advisories,
eight toasts a day, number unchanged).

## 10. Selection algorithm

Code: `pickBestAuthPoolCandidate`, `lib/auth-pool.js:312-376`.

For a borrow request, candidates are filtered then ranked:

**Eligibility** (`:325-333`): same source; not excluded (incl. `current_account_id`); not `Free` plan and not hard-invalidated; report fresh (`reported_at` within `max_report_age_seconds`, default 3600 s).
The database keeps owner-only entries out of shared candidate selection ([§20](#20-owner-only-accounts)).

An account whose report carries `exhausted_until` later than now is excluded outright — a limit-hit
probe measured it as unusable until then, whatever its (possibly carried-forward) windows claim.

Both sources are held to the same thresholds, judged per window the report carries (5h ≥ 20%, weekly ≥ 5%), and must beat the requester's `5h × weekly` product — with a codex candidate's *missing* 5h window counting as unconstrained (higher codex tiers meter no 5-hour window), while a missing claude window means the quota is unknown and the account is not shareable.

**Expired windows count as missing, and so do readings that have outlived their own window.** Every selection read of a window (`windowRemainingPercent`) drops a window whose `reset_at` is at or before the report's own `reported_at`, and — `windowEvidenceLive`, `lib/report-freshness.js` — one whose `captured_at` is more than the window's own length behind that report. The second rule exists because the first trusts a provider timestamp that is not always the provider's: a client on 2.1.0 that hit "workspace out of credits" fabricated a 5-hour window and stamped it with the *weekly* reset time, and since a Pro account reports no 5-hour window at all, nothing ever replaced it. `leizhang0121@gmail.com` therefore carried a 2026-09-06 "5h 0%" dated 2026-09-12 and sat out of rotation for four and a half days with a 98% weekly window (measured 2026-09-10). Judging a reading by its own age needs no timestamp from the provider and is scale-correct — five-hour evidence dies in five hours, weekly evidence lasts a week. A window with no `captured_at` on record cannot be judged this way and keeps its value. The original reason for the first rule: the provider has rolled that window over, so its stored numbers describe a spent period. The merge layer deliberately carries such windows forward for the dashboard's stale-evidence display ([§6.4](#64-availability-read-model-and-lazy-history)), so expiry is enforced here, at the decision boundary, not at merge. The forcing case (2026-09-03, codex `leizhang0121`): a Pro account's probes stopped reporting a 5h window on 08-29 — Pro no longer meters one — and the last synthesized "5h 0%" (a weekly-exhaustion pair from the client's `zero_remaining_window`) was carried five days past its reset, failing the 5h threshold while the live weekly window sat at 96%. A window without `reset_at` cannot be judged and keeps its value.

**Ranking** (`:335-365`): primary key is `projectedWeightedLoad` ascending — a fairness/load score combining a **deterministic exponential jitter** seeded by `selection_key:source:account_id` (stable per requester, spreads load) and a recent-served penalty. Both are divided by the limiting window's remaining percent, so an account's odds are proportional to what it has left. It was the fourth root of that until 2026-12-24, which flattened 62% against 5% into 2.81 against 1.50 and served the 5% account to a borrower while the 62% one sat eligible. Quota weight uses the limiting window for both sources (a missing codex 5h term reads as unconstrained); codex tie-breaks weekly-first, claude by 5h, weekly, then recency. This balances *give the borrower good quota* against *don't stampede one account*.

**Read budget**: `fetch-best` reads only the requested source's pool entries and latest quota rows. Active load is read from the compact requester/reporter assignment tables, which have one row per requester or reporter, rather than using window functions over the append-only fetch/quota history tables on every request.

---

## 11. Token-refresh architecture

`lib/token-refresh.js` is the server-side refresher (hub is sole refresher under the flag):
- **Endpoints**: Claude `platform.claude.com/v1/oauth/token` (client `9d1c…`); Codex `auth.openai.com/oauth/token` (client `app_EMoam…`, no scope) (`:5-10`).
- **A refresh revokes the access tokens already issued for that grant.** Not textbook rotation, and
  the single most misleading property of this system: a live AT went `200` → `401 OAuth access token
  has been revoked` within one guard cycle of the hub refreshing that grant, 30 days before its
  stated expiry ([`AUTH_TOKENS.md` §3.5](AUTH_TOKENS.md)). Whoever refreshes therefore **must hand
  the new AT to everyone still using the old one** — which is why `/api/auth/upload` returns
  `refreshed_auth_json` ([§9](#9-the-disabled_refresh_token-mechanism)).
- **Claude scope was believed to decide AT lifetime; it does not.** `user:inference` alone returns
  `expires_in` 28800 while the CLI's own scope set claims 30 days on the same `client_id`, so
  `6e08c8f` made `refreshClaudeToken` ask for the scopes the stored blob was granted
  (`claudeScopesFromAuthBlob`), retrying once with the narrow set if the provider rejects them (a
  rejected refresh does not consume the RT, so the retry cannot orphan the grant). **Deployed
  2026-08-28; the two uploads that followed still minted 8.00 h pool tokens.** Either the wide scope
  is rejected every time and the fallback fires, or scope is not the lever — the `logRefreshOutcome`
  telemetry below distinguishes them and has not been read yet. Do that before changing scope again.
  Codex sends no scope.
- **Every refresh logs one line** (`logRefreshOutcome`): source, attempt, requested scope, granted
  scope, `expires_in`, status, rejection. Stored expiry mirrors only show the result after the fact;
  this is what makes "which scope buys which lifetime" answerable from the hub and Actions logs.
  Telemetry is wrapped so it can never fail a refresh.
- **The refresh endpoint is entered only under an RT-generation lease.** The lease record contains
  an HMAC-SHA-256 fingerprint derived from `AUTH_POOL_ENCRYPTION_KEY`, not a raw token or an ordinary
  token hash. The short expiry recovers from a terminated invocation; normal paths release after
  the rotated credential is persisted. `refresh_current`, id-token refresh, upload verification,
  and the worker therefore cannot race one another into an RT replay.
- **Classification** (`postRefresh` `:12-39`): HTTP 400/401 → `auth_rejected` (RT dead, latest uploader must re-login); anything else (network, 5xx, 200-without-token) → transient.
- **`applyRefreshToBlob`**: per-source field updates that preserve unrelated sections (e.g. claude `mcpOAuth`); sets `expiresAt`/`last_refresh`.
- **`accessTokenMsUntilExpiry`** — the crux of selectivity:
  - **Claude**: `credentials.claudeAiOauth.expiresAt` — an **upper bound, not a lifetime**. The token
    is usually revoked by the next refresh of the grant long before this, so treat a comfortable
    margin here as "not yet expired", never as "still works".
  - **Codex**: decode the **access_token JWT** `exp` (real ~**10-day** lifetime), falling back to the `id_token` JWT (~1 h, identity only) **only** if the access_token isn't a decodable JWT (`:105-122`). The id_token is also what makes codex's refresh *client-initiated* — the CLI refreshes on its hourly schedule, so `fetch-best` refreshes and delivers in the same request and no exposure window opens. Claude has no such clock, which is the structural reason its rotations turn into outages ([`AUTH_TOKENS.md` §3.6](AUTH_TOKENS.md)).

**Why one T-1h threshold for both** (today's unification): the worker decides which accounts to refresh each cycle by comparing `accessTokenMsUntilExpiry` to `REFRESH_THRESHOLD_MS = 1 h`. Codex's 10-day AT means proactive refresh almost never fires on a healthy codex account (it's effectively claude-driven), but unifying the code path removes per-source special-casing. The threshold is sized against the worst worker gap (~110 min); the backstops for a missed window are client re-upload + the `refresh_current` AT-freshness fallback.

> **Historical pitfall (encoded in tests + memory):** codex AT lifetime was once misread from the id_token (~1 h), producing a wrong "codex AT dies hourly" analysis. The fix reads the access_token JWT. See `memory/codex-access-token-lifetime.md`.

---

## 12. Observability

- **`pool_health_snapshots`** — one row per source per worker run: `total, ok_count, hard_dead_count, other_err_count, skipped_count, central_refresh_{attempted,ok,rejected}`. `skipped_count` is the entries the worker deliberately did not probe this cycle: they are neither healthy nor unhealthy, so they sit in their own bucket rather than in `other_err_count`. (Before 2026-11-07 it was dominated by Codex entries with a pending refresh handoff, a state that no longer exists.) Before the split they read as errors — on 2026-09-25 that showed codex as 2/19 healthy when 13 of the 17 non-dead accounts were merely unprobed and their last reports were ok. A skipped account that was already invalidated is invisible in `hard_dead_count` until its handoff completes.
- **Account availability** (`index.html`): one primary lifecycle state per account. Detailed probe/token/refresh evidence and the lazy 24-hour quota chart are secondary diagnostics, not peer status lines. Its 5-hour and weekly series keep their teal and orange identities in both line/point/legend; historical evidence is faded rather than recolored gray so the two windows remain distinguishable.
- **Dashboard trend** (`index.html` `renderHealthTrend`, at the top of the Accounts tab): per-source healthy ratio, hard-dead count + trend badge, an SVG sparkline of the hard-dead series, and central-refresh outcomes. The framing: *the death spiral is closed when hard-dead stops climbing*.
- **Reporter health** (`index.html` `renderReporterHealth`, the Devices tab): per-machine guard heartbeat states ([§3.7](#37-probe-heartbeat-why-a-failing-guard-is-not-silence)).
- **`assess_health.mjs`** — CLI verdict + abuse scan ([§8.1](#81-assess_healthmjs)).
- **`auth_pool_fetch_log`** — full borrow audit surfaced on `users.html`. That page's Token Holders
  table also carries each member's **pool spend over the gate's own window**: `authUsersList` takes
  `spendSince` as an argument (never a clock of its own) and joins one `bucket_start` range scan over
  `token_usage_15m`, the same shape `fetchPolicyInputs` already runs on every fetch-best call, grouped
  by user instead of filtered to one. `api/users.js` also returns, per source, the fair-share cap and
  who is over it (`fair_share`), computed by the gate's own `poolFairShare`
  over the gate's 3-day window, so somebody who was sent a `fair_share_*` notice can see the number
  that produced it. The page only marks those users; it computes no rule of its own (§9b).
- **`auth_pool_death_events`** — append-only credential deaths and revivals ([§12.1](#121-auth_pool_death_events-why-a-death-log-and-not-a-state-table)).

### 12.1 `auth_pool_death_events` — why a death log and not a state table

`auth_pool_invalidated_notifications` records the **current** invalidation and nothing else: an
account someone re-onboards is deleted from it. That makes the pool's own history unreadable. A
cross-section taken 2026-09-07 showed codex Team 6/6 dead against Pro 0/12 and read as a plan
effect — while the June-era snapshot had Pro dying at 75% against Team's 77%, and three of the Pro
accounts alive in September had been dead in June and were simply re-uploaded. The state table
cannot show that, because every repaired account had already vanished from it
([AUTH_TOKENS §3.7](AUTH_TOKENS.md)).

`recordAuthPoolDeathEvent` ([lib/db.js](lib/db.js)) appends one row **per transition** — `death` when
an entry's hard-auth state flips on, `revival` when it flips off — written from
`processAuthPoolEntry` ([scripts/probe_auth_pool_worker.mjs](scripts/probe_auth_pool_worker.mjs))
immediately before the delete branch, since an entry about to leave the pool is precisely the one
whose death has to outlive it. Transitions, not states: an account dead for a fortnight leaves one
row, not a thousand. The `previousReport` the worker already fetched for its skip decision supplies
the comparison, so this costs no extra read.

Each row carries `plan_name` snapshotted at the death (the entry may be deleted moments later),
`hub_last_refresh_at`, `last_healthy_probe_at`, and `central_refresh_verdict`
(`ok`/`rejected`/`failed`/`not_attempted`). The first two are the join the hub could not previously
make: a refresh revokes the access tokens already issued for that grant
([AUTH_TOKENS §3.5](AUTH_TOKENS.md)), so an access token that dies while the hub has not refreshed
for days implicates something outside the hub, and one that dies right after a hub refresh does not.
The verdict column separates a dead refresh token from a dead access token.

**Why the classification is not stored.** The rule for splitting *foreign refresh* from *foreign
revocation* is still open, and only the second would implicate anything plan- or workspace-side. A
verdict computed by today's rule would silently outlive the rule. Facts in the table, judgement in
the query.

**Why a refused refresh token died.** Each death row also carries `refresh_error_code`, the provider's own
word for the refusal, and every server-side refresh lands in `auth_pool_refresh_attempts` (below). Both
exist because the hub used to keep only `refresh http 401`, which cannot separate three explanations of
one dead grant: `refresh_token_expired` (unused too long), `refresh_token_reused` (someone else spent it),
`refresh_token_invalidated` (the session was ended). The code is read by `providerRefreshErrorCode`
([lib/token-refresh.js](lib/token-refresh.js)) and restricted to `[a-z0-9_.-]{1,80}`, so it cannot carry
anything but an identifier. It follows the verdict's rule: recorded on a death, null on a revival.

**`auth_pool_refresh_attempts`** — one append-only row per refresh that reached the provider, written at
the single choke point every server-side rotation passes through, `refreshSerializedAuthPoolEntry`
([lib/auth-pool-refresh.js](lib/auth-pool-refresh.js)): `path` (`worker` / `fetch_best` / `upload`), `ok`,
`http_status`, `provider_error_code`, and `rt_age_seconds` — how long the RT had been unused when it was
presented. A lease that was not won and a superseded RT are not uses of the token and are not recorded.
`rt_age_seconds` is codex-only (the blob's `last_refresh` is the moment the current RT was minted);
claude's `auth_last_refresh` mirrors the access token's *expiry*, so an age from it would be negative and
look like data, and it is null. The recorder is injected and its failures are swallowed: the provider has
already accepted the old RT by then, and losing the persist would strand the pool on a spent token.

**Rotations inside a probe are now visible.** The worker's probe runs the real Codex CLI against a copy of
the stored blob, and that CLI can rotate the RT itself. The capture that says so (`refresh_capture.delta`)
was dropped by `sanitizeReport`, so such a rotation left no trace but a moved `auth_last_refresh`. The
worker now writes `usage_summary.codex_probe_refresh = {refreshed: bool}`; `false` means "instrument
present, no rotation", which is different from the key being absent.

**Owners' daily digest** ([lib/death-digest.js](lib/death-digest.js)). Once a day the hub emails the
**owners** (not every admin) the deaths of the last 24 h that carry a `refresh_error_code`, each with the RT's
idle hours and the provider's reason. Deaths seen only through an access-token probe have no code and, at ~2 a
day and mostly flapping, would make it noise, so they are counted in one line rather than listed. Nothing is
sent when there is nothing to list, and an unconfigured mailer sends nothing. It rides on the existing
`api/cron/invalidated-auth-notifications` handler instead of adding a job of its own: the schedule, the
`CRON_SECRET` auth and the mail configuration are all the same, and a digest failure is caught so it cannot take
the owner notifications' result down with it. Account ids come from users' own credentials, so every
interpolated value is HTML-escaped.

**Never pruned.** `pruneAuthPoolQuotaEvents` does not touch either table. Retention is the entire value: the
question this table exists to answer is longitudinal, and losing the old rows recreates exactly the
blindness it was built to remove.

---

## 13. Configuration

| Variable | Used by | Purpose |
|---|---|---|
| `TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN` | API, worker, ops | DB |
| `AUTH_POOL_ENCRYPTION_KEY` | API, worker | AES-256-GCM key (32 bytes hex/base64) |
| `TIGRIS_STORAGE_{ACCESS_KEY_ID,SECRET_ACCESS_KEY,BUCKET}` | API, worker | Object storage for blobs |
| `AUTH_BLOB_STORAGE_DIR` | API, worker | Local-dir alternative to Tigris |
| `TOKEN_ISSUE_KEY` | API | HMAC signing of `qrp.` tokens |
| `AUTH_ALLOWED_EMAIL_DOMAIN` | API | Company-email gate (default `stardust.ai`) |
| `ADMIN_EMAIL` | API | Legacy seed only: consulted once, on the first read of an empty `auth_admins` table ([§6.7](#67-admins--owner)). Safe to delete after seeding. |
| `MAILGUN_API_KEY`, `MAILGUN_DOMAIN`, `MAILGUN_FROM` | API | Email delivery |
| `CRON_SECRET` | API | Auth for the daily notification cron |
| `FRONTEND_PORT` | dev | Local static server port (default 6088) |

---

## 14. Sharp edges & known issues

Facts surfaced during the read that future maintainers should know:

1. **`authPoolEntry()` never returns `auth_expires_at`** — both SELECT projections omit the column while the row mapper reads `row.auth_expires_at`, so it comes back `undefined` on that path (`lib/db.js:889-960`). Other readers (`authPoolEntries`, `getInvalidatedUploaderEntry`) do select it. Not a crash; just unavailable through that one accessor.
2. **No HTTP-method guards** on `/api/status`, `/api/users`, and GET `/api/admin/flags` (they accept any method). Low risk but inconsistent with the POST endpoints' 405s.
3. **`/api/auth/delete` has no owner check** — any authenticated company user can delete any pool entry. Acceptable for a trusted team; worth gating if the trust boundary widens.
4. **Dashboard escaping is now uniform** — `index.html`, `users.html` and `token-usage.html` all run server-supplied strings (`item.error`, emails, requester fields) through `escapeHtml`. This was a real stored-XSS surface on the main dashboard and is fixed; the rule to keep is that *every* interpolation of a server string into markup goes through `escapeHtml`.
5. **`fetch-best.js` is misleadingly named** — it holds RT-stripping/repair helpers, *not* the borrower selection logic. Selection is `pickBestAuthPoolCandidate` in `lib/auth-pool.js` (reached via `lib/db.js bestAuthPoolEntry`).
6. **Two refreshers exist** — the worker (central, server-side, under the flag) and the client's own Claude AT refresh (`ensure_fresh_claude_access_token`). They don't conflict because under the flag the client strips its RT and stops self-refreshing the shared credential.
7. **Probe schedule is unreliable** — never assume 15 min. Thresholds (`REFRESH_THRESHOLD_MS`, `PROBE_STALE_MS`) are tuned against the real worst-case gap, and the named constants make them a one-line tune.
8. **Probe success is not current quota evidence** — an `ok` request may omit a required window, may be older than the one-hour freshness boundary, or may describe a window whose reset has passed. Diagnose `QUOTA UNKNOWN` or `WAITING FOR NEW QUOTA` by comparing probe time, per-window `captured_at`, and `reset_at`; request latest-uploader login only for an explicit unavailable authentication reason.

---

## 15. End-to-end flow recap

**Onboard:** `login.html` → `/api/auth/issue-token` → emailed `qrp.` token → installer writes config + schedules the guard.

**Dashboard:** authenticated `/api/status` → render one availability state per account and save its revision + scoped `qrr.` ticket → while visible, check the singleton revision once per minute and on visibility regain → reload full status only after a change → fetch one account's bounded history only when its details open, with a five-minute browser cache. Only a missing token or explicit `401` returns the UI to login; transient failures retain the last data and retry.

**Steady state (per machine, every 15 min):** probe local quota → if local auth changed, upload to pool (digest-gated) → publish quota snapshot → if quota low or dead, `fetch-best` → install replacement/refresh.

**Steady state (hub, every ~15–35 min):** dedupe pool to one entry per account → prune stale sessions → for each account: skip-probe-if-fresh, central-refresh-if-near-expiry (T-1h, both sources, only under the flag), cloud-probe, delete-if-unusable, write quota → record a health snapshot.

**Daily:** notify latest uploaders of auths hard-dead ≥24 h.

**Admin:** flip `disabled_refresh_token` on the dashboard to switch the whole pool between full-credential distribution and hub-sole-refresher AT-only distribution.

---

## 16. Token usage pipeline

An isolated read model. Nothing here feeds auth selection, quota availability, or the dashboard's
account states — the only place usage numbers cross over is the fetch policy's cost arithmetic
([§9b](#9b-the-premium-share-gate-libpremium-ratiojs)), and that reads the same stored aggregates
everyone else does. No parser output contains conversation content.

### 16.1 Client collector (`skills/quota-reporter/scripts/token_usage_*.py`)

Each installation owns a private SQLite checkpoint at `~/.agents/auth/token-usage.sqlite3` (`0600`,
`token_usage_state.py`). The first run fixes a **72-hour backfill cutoff** so a machine with years of
transcripts does not upload its history. Subsequent runs:

1. `discover_changed_files` — stat the Codex session roots and `~/.claude/projects`, keep files whose
   size or mtime moved past the acknowledged byte offset. File identity is the **inode alone**
   (`_file_identity`): `st_dev` is not stable on macOS — APFS hands out a different device number
   after a reboot or a remount — so a key including it made every session log look like a new file
   on the next boot and replayed it from byte zero. Measured on one machine: 1,363 of 15,029 tracked
   paths carried more than one cursor row, one per device number.

   Each file's cursor is looked up by path, so `file_cursors` carries an index on
   `(path, updated_at)`. The 10-second budget below starts before discovery, and discovery is not
   bounded by it. Without the index every lookup scanned the whole table. On derek's laptop
   (38,369 cursors, ~8,400 session logs) one discovery took 103 s. Every cycle then spent its
   budget before opening a file: it read 0 bytes, reported `ok`, and sent nothing from
   2026-10-22T19:14Z until the hub's reporting-debt gate ([§9b](#9b-the-premium-share-gate-libpremium-ratiojs))
   refused this user's fetches on 10-31. With the index, discovery takes 1.3 s and one cycle reads
   ~390 MB. `CREATE INDEX IF NOT EXISTS` adds it to existing state on the next open.
2. Parse forward from that offset (`token_usage_parsers.py`):
   - **Codex** reads the structural `session_meta` / `turn_context` / cumulative `token_count`
     fields. Canonical numeric fingerprints drop copied parent history, and `codex_counter_delta`
     charges a difference **only when it is one turn's worth of growth**
     (`CODEX_MAX_EVENT_TOKENS = 2M`, generously above a full context window). Anything else — the
     charged counters going backwards, an absent predecessor, or a jump past that bound — means the
     counter being differenced against is not this session's real predecessor, so the collector
     re-seeds and charges nothing. A dropped `cached_input_tokens` is explicitly *not* a reset: codex
     compacting the context is the most common thing a long conversation does, and the turn is still
     charged in full.

   The asymmetry is the whole design. Re-seeding loses at most one turn; charging a cumulative that
   was never differenced against a real predecessor bills a months-old conversation's entire
   history. On 2026-09-05/06 that produced eleven buckets holding 63.3 billion tokens from a single
   codex session open since 2026-06-17, on a client that already had the compaction fix.
   - **Claude** keys on assistant message id, raw model, timestamp and final usage counters; a
     repeated record contributes only the positive difference. Claude counters are per-message
     absolutes rather than session cumulatives, which is why none of the above applies to it — and
     why every contaminated bucket ever found was codex.

   **One meaning for the counters, whatever the provider.** `input_tokens` is every input token;
   `cache_read_tokens` and `cache_write_tokens` are subsets of it; `total_tokens = input + output`.
   That is codex's native shape. Anthropic's `input_tokens` counts only the uncached part of the
   prompt, so `parse_claude_line` adds the cache read and write back in at the source. Before
   2026-09-24 the Claude rows kept Anthropic's shape, and the hub validated each provider against
   its own rule. Every consumer then had to know which provider a row came from, and the cost
   formula did not: it priced uncached Claude input at $0. The Usages page's "subset of Input"
   captions were also false for Claude. (Claude's `total_tokens` was right under both shapes, since
   it always added the cache back.)

   The switch shipped in one push with no dual-format code on either side (client 2.11.0). A client
   still on the old shape for its first cycle after the push sends Claude rows the hub now refuses
   (400), and the collector drops that batch. That costs each active machine at most one 15-minute
   cycle, Codex rows in the same batch included. Stored history was converted in place by
   `UPDATE token_usage_15m SET input_tokens = total_tokens - output_tokens WHERE provider = 'claude'`
   (and the same on `token_usage_daily`). That statement is idempotent and needs no cutoff: Claude's
   total was correct in both shapes, so it also repairs a bucket that took old-shape rows before
   the deploy and new-shape rows after it. Run on 2026-09-24 after backing up every Claude row: 763 of 764
   rows converted (one had no cache and was already in shape). A 10-row sample was checked against
   the backup first, then the rest, row by row: input = total − output, total unchanged, cache ≤
   input. Claude input went from 11.3M to 6.11B tokens. The first 2.11.0 batches then landed 725
   Claude rows, all passing the single rule.
3. Bucket each event into a 15-minute `bucket_start` and attribute it to an account
   (`account_for_event`, [§16.2](#162-account-attribution)). Codex is aggregated into rows. Claude is
   sent **one record per message** (`claude_message`): a SHA-256 of the message id, the bucket and
   account, and the message's own full counts rather than a difference. At most
   `MAX_AGGREGATE_ROWS = 400` rows and `MAX_BATCH_MESSAGES = 400` messages per batch, inside a
   **10-second cycle budget**.

   Why Claude is per message: the Claude desktop app mirrors a remote session into the laptop's
   `~/.claude/projects/ssh-<sessionId>/` byte for byte, with the same message ids, uuids and
   timestamps. So the laptop and the remote host both hold, and both report, the same messages, and
   neither can see the other. Found on 2026-09-25: stardust-GPU4 began reporting, and 21 desktop
   sessions (1.76B tokens) were counted twice against derek's laptop. Only the hub sees both copies,
   and only a key on the message lets it keep one. Matching the `ssh-` directory name was rejected:
   it is an undocumented app convention and would miss any other copy (a synced or restored
   `~/.claude`). Having the remote host skip those sessions was rejected too: no field
   distinguishes a desktop-driven remote session from the desktop's own local ones, and the remote
   host also runs sessions only it has (GPU4's 1,763 `sdk-cli` runs).
4. Upload, then commit. The proposed file/counter/fingerprint checkpoint is written locally **only
   after the server acknowledges**, and a retry re-sends the same `batch_id` with the same payload.

### 16.2 Account attribution

Two cases, and the second is deliberately approximate:

- **Automatic guard switch** — before installing a new credential the guard inserts a *prepared
  boundary*, reads the installed account back, then finalizes or cancels it. Collector events are
  split at finalized boundaries, so tokens land on the account that actually served them.
- **Manual switch** — there is no boundary to split on, so events read in that cycle are attributed
  to the account observed during the report. That includes every event after the last boundary
  (`account_for_event`): a boundary proves its account only until something newer is observed.
  Until 2026-11-27 the last boundary outranked the observation, so a machine switched to a pooled
  account and then logged back into its owner's own by hand kept filing the owner's usage under the
  pooled account. stardust-GPU4 was switched to `solutions@` on 11-20 and back to an excluded
  personal account the same day; the next week of its usage (1.5B input tokens over the last three
  days alone) landed on `solutions@` and counted against derek's fair-share cap (§9b), and the
  laptop's went to `ceshi@` since 11-09. For an excluded account the observed id now matches the
  exclusion, so that usage is not sent at all (§18). The offline repair (§16.4) applies the same
  rule with the collector's last observed account; history already filed wrongly is corrected
  only by a repair generation that re-derives it.

This is a usage read model, not a billing ledger, and the doc says so on purpose: precision beyond
"which account was in use this cycle" would require instrumenting the provider CLIs.

### 16.3 Ingest (`POST /api/token-usage` → `ingestTokenUsageBatch`)

Exactly-once by receipt, in **one batch**: insert a `token_usage_batch_receipts` row keyed
`(hub_user_email, installation_id, batch_id)` carrying a digest of the payload, then apply every
aggregate row and the reporter-state update **guarded on that receipt existing with the same digest
and `applied_at IS NULL`**, then mark it applied. Consequences:

- A retry of the same batch re-inserts nothing (the receipt exists and is applied) — the counters do
  not double.
- The same `batch_id` with a *different* payload has a different digest, so no row applies and the
  API answers **409 `token_usage_batch_conflict`** rather than silently mixing two payloads.
- Codex counters accumulate with `ON CONFLICT … DO UPDATE SET x = x + excluded.x` per
  `(hub_user_email, installation_id, provider, model_account_id, model_id, bucket_start)`.
- Claude messages upsert into `token_usage_claude_messages` on `message_key`, globally. A message
  already on file keeps its owner (installation, account, bucket) and takes the larger of each
  counter: a mirror can lag its original mid-stream, so the fuller copy wins, once. Every Claude
  `token_usage_15m` row those messages belong to is then **recomputed** from the message table, the
  owner's rows included, which need not be the sender's. So a second machine reporting a mirrored
  message adds nothing.
- A repair's `replace_from` also deletes the messages this installation owns in the window. It is
  about to send them again, and a message still on file would read as already counted.
- `token_usage_reporter_state` keeps the **maximum** `last_reported_at` and the reporting
  `client_version` — the version the reporter gate reads only for display; the gate itself judges the
  version carried on the fetch-best request ([§9b](#9b-the-premium-share-gate-libpremium-ratiojs)).

Validation lives in `lib/token-usage.js` (`normalizeTokenUsageBatch`): canonical quarter-hour buckets
inside the accepted window, known providers, non-negative safe counters, and one rule for every
provider: cache read and cache write each at most input, reasoning at most output, total equal to
input plus output ([§16.1](#161-client-collector-skillsquota-reporterscriptstoken_usage_py)). No
unknown fields. A malformed batch is rejected, never partially stored.

Plus a plausibility ceiling: `TOKEN_USAGE_IMPOSSIBLE_BUCKET_TOKENS = 1e9`. A billion tokens in a
900-second bucket for one account and model is 1.11M tokens/second — an order of magnitude past
anything a fleet produces, so such a row is not usage but a client differencing a cumulative counter
against state it lost. The client-side bound ([§16.1](#161-client-collector-skillsquota-reporterscriptstoken_usage_py))
is the real fix; this one covers the machines that have not taken it yet, because a single stale
reporter can bury every real number on the dashboard.

The ingest path also enforces the reporter version floor, answering **HTTP 426** (not 400, not 200)
so a refused batch stays staged on the client and is reported once it has upgraded rather than being
discarded or falsely acknowledged. See the write-path floor in
[AUTH_TOKENS.md](AUTH_TOKENS.md).

### 16.4 One-time history repair

`token_usage_15m` is keyed **per installation**, not just per hub user. That is the load-bearing
decision: with every machine writing into one shared row, a reporter can add to a bucket but can
never correct it, and the only copies of the truth — the raw logs on each laptop — can never be
applied. Databases created before this rebuild once on the next `ensureSchema`; pre-existing rows
carry `installation_id = ''`, an undifferentiated blob attributable to no machine.

After a client updates past the version whose collector got history wrong, `maybe_start_usage_repair`
([quota_guard.py](skills/quota-reporter/scripts/quota_guard.py)) launches
`token_usage_repair.py` **detached** — re-reading several gigabytes takes minutes and the guard's
whole cycle budget is ten seconds, so blocking would make every machine look hung and skipping the
collector would lose live usage to fix old usage. It runs once per installation, marked by
`repair_generation` in the collector state; a new generation reruns the repair when the corrected
account-attribution rules change what can be safely proven. Generation 3 re-derives recent usage
after failed Claude status probes began retaining identities proven by JSON, text status, or an
exact installed-token fingerprint; sessions without one remain unattributed. Generation 4
(2026-09-25) re-sends Claude as per-message records, so the hub can drop the copies a mirrored
remote session left on a second machine. It is also how the history gets deduplicated: each machine
replaces its own window, and a message another machine already owns is not counted again. A failed
attempt backs off six hours rather than relaunching a multi-gigabyte parse every quarter hour.

The order in which machines repair does not matter for the end state. If the remote host repairs
first it takes ownership of the mirrored messages, and the laptop's older aggregate rows still
hold the same usage until the laptop repairs. At that point its re-sent copies meet an owner and add
nothing. Before generation 4 shipped, the overlap already on file was removed by hand: the 21
desktop sessions' per-bucket totals were computed from GPU4's own transcripts and subtracted from
GPU4's rows. 709 rows were touched, 702 of them deleted, verified row by row against a backup. That subtraction was
wrong for everything before 2026-09-17. The laptop's files hold every mirrored message, but its hub
rows did not, because of the next paragraph. So for those 1.29B tokens GPU4's upload had been the only
copy. Generation 5 restores them.

**Attribution labels usage; it never decides whether usage counts.** Deduplication is by message id
and knows nothing of accounts. Generations 3 and 4 dropped every event they could not prove an
account for. The laptop's only Claude boundary is "unknown → leizhang0121" at 2026-09-17 17:54,
left by a `claude-auth-unavailable` probe outage ending, although the hub's quota history shows it
never reported another account. So everything before that boundary was dropped, and the replace
cleared what the live collector had filed: 9.57B tokens of local sessions were missing from the hub
from 2026-09-22 on. GPU4 has no Claude boundary at all, so its generation-4 repair uploaded nothing.
Generation 5 (`opening_account`, client 2.13.0) files usage before the first boundary under the
nearest known account:
1. the last boundary before the window;
2. otherwise the first boundary's `from` account, or its `to` account when `from` is unknown (a
   switch from an unknown account is no evidence of a different one);
3. otherwise, with no boundary at all, the account the collector last observed
   (`observed_account:<provider>`, written every run before the repair is spawned).

Only a machine with no evidence whatsoever still drops. Dry run on the laptop: 59,672 Claude
messages (19.9B tokens) re-derived, 11.9B of them from before 2026-09-17, all under
claude-leizhang0121, and all 150 batches passing the hub validator.

The upload is chunked at `MAX_AGGREGATE_ROWS`. **Only the first batch carries `replace_from`**: that
is what clears this installation's rows for the window (and the `''` blob for that user, which
cannot be split and would double-count against the attributed rows replacing it). Every later chunk
is an ordinary additive batch — the window is already clear and the buckets are disjoint, so
accumulating is exact, and a second replace would delete the chunks before it. The clear runs inside
the same batch and behind the same receipt guard as the rows, so a retried repair clears once, not
once per attempt. Batch ids are **deterministic per recomputation**
(`repair-<generation>-<since>-<content digest>-<index>`). A half-finished repair over unchanged
history resumes by re-sending identical payloads, which the receipt refuses as duplicates rather than
counting twice. History that grew between attempts is a new recomputation with new ids, and its first
chunk clears again. Until 2026-09-25 the ids were positional only
(`repair-<generation>-<since>-<index>`). The laptop's generation-3 repair landed 12 chunks on
2026-09-22 and died before its marker. Every retry since paired chunk 0's old id with a grown
payload, the hub answered 409, and the repair could never finish.

What it costs: a machine that never updates loses its historical contribution when some other
machine under the same user clears the blob. That is the price of a number that can be trusted — the
blob is exactly the data known to be wrong.

### 16.5 Query (`GET /api/token-usage-query`)

`parseTokenUsageQuery` bounds every request (detail is capped at `TOKEN_USAGE_DETAIL_DAYS = 90`;
trend at 2000 points; breakdown at 500 rows) and rejects an unbounded one with **422
`query_too_broad`**. Hourly and shorter ranges read `token_usage_15m`; daily ranges read
`token_usage_daily`. The response carries only totals, trend, breakdown and reporter freshness.

Deliberately **never selected**: installation ids, batch ids, payload digests, file paths, logical
record ids, fingerprints. Read-only analytics requests also skip schema creation on cold start, and
the API-token lookup plus its `last_used_at` touch share one round trip before the bounded analytics
batch.

Every aggregate also carries **`cost_usd`**, summed with the same `MODEL_COST_SQL` the fetch gate
spends (§9b, "What usage costs"). Tokens alone cannot answer what a week cost the pool: an hour of
cache replay on Luna and an hour of Opus output are three orders of magnitude apart, and a model the
pool does not pay for — an own-key DeepSeek, a self-hosted Qwen or MiniMax — is real usage worth zero
demand. Sharing one expression is what stops the page and the gate reporting two different shares of
the same week; measured on 2026-09-17, derek's 24-hour share read 97% by tokens and 95% by spend,
and his codex-only share read 72% by tokens against 30% by spend, because 60% of those tokens were
his own MiniMax. `cost` is therefore a selectable metric alongside the six counters, and it is the
only one that is comparable across providers and models.

The page (`token-usage.html`) defaults to 7 days / hour / Hub user / Total and makes one lazy
authenticated query. Spend leads the summary cards, is its own Breakdown column whatever metric is
selected, and always ranks and sizes the per-user bars: that panel answers "who costs the pool the
most", and its percentages are shares of the filtered spend. They are not what the fetch gate
rations on: the fair-share cap is per source, over pooled accounts only, across 3 days, and the Users
page shows it (§9b). The selected
token counter (Total when the metric is Spend) rides alongside each bar as the second figure, so a
user with a large own-key workload still shows up, at $0. The Breakdown ranks by spend only when
Spend is the selected metric. Results are cached five minutes keyed by exact query **plus auth generation**,
concurrent identical requests are deduplicated, and a token rotation moves the successful result to
the new generation so a stale old-token response cannot clear a newer login. Charts preserve
missing-bucket gaps rather than interpolating, and expose exact values to keyboard and screen reader.

### 16.6 Retention (`/api/cron/token-usage-retention`, daily `30 18 * * *` UTC)

`compactTokenUsage` moves at most **seven** UTC days older than the 90-day boundary into
`token_usage_daily` atomically per run, deletes the compacted detail and the per-message Claude records of
those days, and prunes old receipts. Nothing past the ingest window can be re-reported, so a message
record that old has nothing left to deduplicate against. A
failed daily aggregation leaves that day's detail untouched — the compaction is all-or-nothing per
day, so a partial run can only ever be retried, never lose rows.

---

## 17. Repo layout, tests, and deploy

### 17.1 Layout

| Path | What lives there |
|---|---|
| `server.mjs`, `Dockerfile`, `fly.toml` | The hub process and how it is deployed ([§6.5](#65-the-server-servermjs-and-the-data-handlers), [§17.3](#173-deploy)). |
| `api/**` | HTTP handlers. Thin: auth, method check, delegate to `lib/`. |
| `lib/**` | All server logic. Pure modules where possible so tests need no database or clock. |
| `scripts/*.mjs`, `scripts/*.py` | Worker and ops scripts ([§7](#7-component-worker), [§8](#8-ops-scripts)). |
| `skills/quota-reporter/**` | The local client, its installer, and its own docs. Self-updates from `main`. |
| `*.html` | Static dashboards: `index.html` (Accounts/Devices/Settings hash-switched tabs), `users.html` (members + fetch audit), `token-usage.html`, `login.html`. All three share one five-tab top nav (Accounts · Devices · Usages · Users · Settings); Usages and Users are separate pages, the other three are `index.html` tabs, so cross-page tab links use `./#devices`-style hashes. |
| `tests/*.test.mjs` | Server tests, `node --test`. |
| `tests/*_test.py`, `tests/test_*.py` | Client tests, pytest. |
| `docs/superpowers/{plans,specs}` | Per-change design notes, kept for the reasoning trail. |

### 17.2 Tests

```bash
npm test              # node --test over tests/*.test.mjs
python3 -m pytest tests -q
```

Both suites must pass before a commit. Conventions that make them worth having:

- **The policy layer is pure.** `evaluateFetchPolicy` takes every input — including `now` — as an
  argument, so the whole gate is tested without a database or a clock, and phase dates are reached by
  passing a date rather than by waiting.
- **Handler tests share one database per file.** `api/**` imports `lib/db.js` *without* a cache-
  busting query, so the handler binds to the single unqueried module instance. A test that seeds
  through a separately cache-busted copy writes to a different database than the handler reads. Set
  the env and import once at the top of the file (see `tests/premium-ratio-handler.test.mjs`).
- **Order matters in those files.** They share state, so a test that needs an empty pool has to run
  before whatever seeds it.
- **Every bug fix ships a regression test** that fails before the fix and passes after.

### 17.3 Deploy

```bash
fly deploy --ha=false
```

Run it from the repo root after pushing: **a push to `main` does not deploy the API or dashboards.**
`--ha=false` keeps the one machine `fly.toml` describes. `.dockerignore` is an allow list, so a new
top-level file the server needs must be added there and to the `Dockerfile`. A restart interrupts
requests for a few seconds; clients retry on their next run.

Secrets live in Fly (`fly secrets list`): `TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN`,
`AUTH_POOL_ENCRYPTION_KEY`, `TOKEN_ISSUE_KEY`, `TIGRIS_STORAGE_ACCESS_KEY_ID`,
`TIGRIS_STORAGE_SECRET_ACCESS_KEY`, `TIGRIS_STORAGE_BUCKET`, `ADMIN_EMAIL`,
`AUTH_ALLOWED_EMAIL_DOMAIN`, `MAILGUN_API_KEY`, `MAILGUN_DOMAIN`, `MAILGUN_FROM`, `CRON_SECRET`,
`GITHUB_WORKFLOW_DISPATCH_TOKEN`. `TOKEN_ISSUE_KEY` ends in a newline that is part of the key: every
issued token was signed with it, so setting it without the newline invalidates them all.
`CRON_SECRET` is also a GitHub Actions secret, with the same value, for the daily jobs.

The worker deploys with the repo: GitHub Actions reads
`.github/workflows/probe-auth-pool.yml` from `main`. Clients self-update from `main` on their next
15-minute run, which is why a client-visible protocol change must stay backward-compatible for at
least one cycle, and why enforcement of anything client-side is put behind a phase date rather than
shipped hot ([§9b](#9b-the-premium-share-gate-libpremium-ratiojs)).

---

## 18. Upload exclusions — accounts that never leave the machine

A person may keep an account (typically a personal mailbox) out of the hub entirely and still draw
from the pool. The credential is exactly what such an account must not give up, so exclusion is not a
flag on the upload but the absence of every hub-bound channel that names the account.

**Data.** `auth_pool_upload_exclusions (source, account_id, owner_email, created_at)`. Keyed by
account, not uploader, so every machine holding the account reaches the same decision. There is no
UI or endpoint to write it: rows are added by an operator (Turso HTTP API, [§8.5](#85-purge_contaminated_usagepy)
for why not `@libsql/client`).

**Four channels, each closed at both ends.**

| Channel | Client (current version) | Hub (older clients that have not learned the list) |
|---|---|---|
| Credential upload | `sync_current_{codex,claude}_auth_pool` returns `upload_excluded` before anything is read into a request | `/api/auth/upload` → 403 `upload_excluded`, before decrypt/probe/refresh/store |
| Quota report | `report_current_quota_to_auth_pool` sends no `quota_payload` and blanks `account_id` / `access_token_fingerprint` in the heartbeat; the heartbeat itself still goes, so the machine is not mistaken for a switched-off one | `/api/auth/quota` drops the payload (`reason: upload_excluded`) and blanks the same two heartbeat fields |
| fetch-best | `maybe_replace_*` sends `current_account_id=None`; the quota numbers are all the hub needs to pick a better account | n/a — the id is only a hint, and an excluded account is not in the pool |
| Token usage | the collector reads and checkpoints the events but does not emit them | `tokenUsageHandlerImpl` drops excluded rows/messages and still acknowledges the batch |

`token_usage_repair.py` re-uploads historical usage on its own path and is covered by the hub filter
only.

**How the client learns the list.** `GET /api/auth/upload-exclusions` (in `lib/data-api.js`,
[§6.5](#65-the-data-router-apidatajs)) returns only the *caller's* exclusions — the list contains
personal mailboxes and every member holds a token that can ask. It is read once per guard cycle,
before any other hub call. **If it cannot be read, every account counts as excluded for that cycle**
(`account_upload_excluded(None, …)`): the cycle sends no credential, no quota identity and no usage,
and the next 15-minute run repairs it. Failing open would upload the one account the owner asked us
to keep private.

**The owner still borrows.** `fetchPolicyInputs.hasHealthyUpload` is true for any user who owns an
exclusion row. Without it the contribution rules of [§9b](#9b-the-premium-share-gate-libpremium-ratiojs)
would read "nothing uploaded" as "contributes nothing" and warn, cool down and, under
`require_contribution`, refuse exactly the people who asked for privacy. Their usage on the excluded
account is not reported, so the premium-share split does not see it.

**Consequences worth knowing.**
- A fetch replaces `auth.json` as it always did. For an excluded account that credential exists
  nowhere else, so after a borrow the owner re-logs in to get it back.
- An excluded account has `current_account_confirmed_on_hub` false (`upload_excluded` is in
  `_SYNC_REASONS_NOT_ON_HUB`), so a manual `--switch-account` for it is refused rather than naming
  the account to the hub.
- Adding a row does not remove what the hub already holds: the pool entry, its blob and the
  `auth_pool_quota_*` history rows for that account stay until deleted separately.

---

## 19. Disabled users

Off-boarding: an admin cuts a member's access to the hub without deleting anything.

**Data.** `auth_users.disabled_at` / `disabled_by`, added by the migration. Disabled is a standing,
not a deletion — the person's rows in `auth_api_tokens` stay, so re-enabling a colleague disabled by
mistake brings every one of their clients back with no reissue round-trip. Re-disabling keeps the
original `disabled_at`: it records when access ended.

**Where access is cut.** In `authenticateApiToken`, the one function every Bearer request passes
through ([§6](#6-component-hub-api)). The lookup joins `auth_users` and matches no row for a
disabled person, so every endpoint answers 401 `token_invalidated` with no per-handler check. The
`last_used_at` touch in the same batch is skipped for them too: the users page must not show
activity from someone who no longer has access. The function still runs no migration and stays one
round trip (`tests/db-read-budget-static.test.mjs`), which is why the columns must exist in
production *before* code that reads them is deployed — apply the two `ALTER TABLE auth_users ADD
COLUMN` statements first; they are additive and the migration's own copy is a no-op afterwards.

**Why issuance is blocked too.** On a 401 `token_invalidated` the guard emails itself a fresh token
(`request_auth_pool_token_email_once`). Without a check in `/api/auth/issue-token` that would be a
self-service way back in, so a disabled email gets 403 and no mail is sent.

**Who.** Any admin, through `POST /api/users {email, disabled}` — off-boarding should not wait for
the owner. Admins cannot be disabled (400): otherwise one admin could lock out another, or the owner;
the owner removes admin standing first ([§6.7](#67-admins--owner)). An unknown email is a 404, not a
silent success. `GET /api/users` returns `disabled_at`/`disabled_by` to everyone (it explains why a
colleague has no access) but `viewer_admin_role` and per-row `admin_role` to admins only, matching
§6.7's rule that who administers is not member-facing. The Users page renders Disable/Enable only for
admin viewers and only on non-admin rows.
The Token Holders table defaults to enabled users and offers a toggle to include disabled users;
the summary shows both counts, and the fetch log retains historical activity for audit.

**What it does not do.**
- Pool entries the person uploaded stay in the pool: they are company seats, and removing one is
  the separate `/api/auth/delete`.
- A `qrr.` revision ticket already issued keeps reading the revision number until its 12-hour expiry
  ([§6.3](#63-identity--email)); it exposes nothing else.
- No notice reaches the disabled client — the person has left and the guard just sees a dead token.

## 20. Owner-only accounts

`auth_pool_owner_only_accounts (source, account_id, owner_email)` reserves an account for one
authenticated Hub user. The operator inserts this row before removing an upload exclusion. Do the
two changes in one write transaction after deploying the server checks. This preserves the upload
block until the credential can only be served to its owner.

The owner uploads through the normal encrypted credential path and keeps the existing refresh
handoff (§3.5). Upload, deletion and direct renewal enforce the
configured owner using the authenticated email. Shared candidate selection omits the account for
every requester. Private quota and usage remain reportable and are left out of shared-pool runway
and fair-share spend. The existing contribution exemption for a user who keeps a credential out
of shared circulation applies to this mode too.

The existing upload-exclusions response advertises a separate `owner_only_accounts` list, scoped
to the authenticated owner. A Codex client using a pool-fetched login, or missing a login, asks
`fetch-best` for `owner_only: true`. The Hub returns a fresh, usable owner-only account using the
same quota thresholds as a normal switch, independent of the shared quota already available to the
client. This request bypasses shared-pool rationing and leaves an existing borrowing cooldown
intact. If the account has no usable credential or enough quota yet, the normal guard rules apply
to the installed account. The client only installs an account in its own advertised list. Older
clients ignore the list and continue their existing cycles, while the Hub enforces the restriction
on every credential response.

## 21. Probe watchdog

Quota-only clients rely on a completed cloud inference for the exact pooled credential, less than
one hour old (§3.3). GitHub scheduled workflows alone do not provide that cadence: measured on
2026-12-15 across 96 completed scheduled starts over 36 days, the gap between starts had median
8.2 h, p90 14.2 h and maximum 26.5 h. Enabling the one-hour selection guard without another trigger
would regularly withhold the shared pool for hours, so the Hub's always-on process starts
`lib/probe-watchdog.js` only after listening. The existing `codex_quota_only_ingest` live flag and
phase date gate it; when disabled, it dispatches nothing.

Every five minutes it reads the latest pool-health snapshot. A snapshot under 25 minutes old needs
no action. An absent or stale snapshot leads to an authenticated GitHub concurrency-group check;
only a complete, successfully read group listing and an empty `probe-auth-pool` group permit a
dispatch of the existing one-cycle workflow. An observed running or queued job prevents a dispatch.
The read and dispatch are not atomic: a schedule may enter the group in between, and GitHub can
replace a pending run in that race. Its `cancel-in-progress: false` setting still keeps an active
refresh job running and prevents two refreshers. Group-list failures, a disappearing group, invalid snapshot timestamps and GitHub errors
fail closed and are logged without credentials. An in-process single-flight guard and a 25-minute
post-dispatch cooldown cover overlapping ticks and eventual consistency. GitHub's existing
`cancel-in-progress: false` concurrency group remains the single-refresher control; no new
refresher or direct token rotation is introduced.

The worker renews quota-only inference evidence at 20 minutes, ahead of the one-hour selection
deadline. Without that shorter worker skip, watchdog passes at roughly 25 and 50 minutes would
both skip a still-young reading and the next pass could arrive after 75 minutes, withholding the
account for part of every hour. This increases inference probes when active reporters use the new
path: at most roughly one per account per watchdog dispatch, rather than assuming GitHub's
scheduled runs actually arrive. Monitor pool usage and worker duration alongside availability.
On the fixed `scripts/eval_probe_watchdog.mjs` scenario (14 hours without a scheduled start,
successful eight-minute passes and immediate queueing), the one-hour guard would otherwise withhold
evidence for 780 minutes; the watchdog withholds it for zero minutes and dispatches 24 workflows.
For the 12 active Codex entries measured on 2026-12-15, this can mean up to 288 inference attempts
in that scenario before skips and failures. These are simulation bounds, not observed production
rates, and the successful-run assumptions are necessary for the zero-minute result.

Before enabling the flag at 2026-12-15 21:47 UTC, a read-only replay over the 12 active Codex pool
entries projected 10 eligible under the existing selection rules and 7 if each entry received a
quota-only report: three timeout reports would be withheld, and none newly promoted. This is a
scenario, not a claim that all reporters immediately changed or that the three accounts were
permanently unavailable.

On the single always-on Fly machine, a five-minute check, 25-minute snapshot threshold and a
12-account pass bounded by 120 seconds per Codex account can normally complete inside the
one-hour evidence window. This is not a guarantee: a GitHub outage, queued runner, longer pass or
Hub outage may still make evidence expire and accounts temporarily unavailable. The watchdog
does not manufacture healthy evidence or bypass the selection guard. A failed GitHub dispatch
is retried on a later tick; once a dispatch is accepted the watchdog waits for a snapshot rather
than treating acceptance as a successful probe.

