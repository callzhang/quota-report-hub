# Auth Tokens — Codex & Claude (Technical Reference)

> Hard-won operational knowledge about how Codex and Claude OAuth credentials are stored, refreshed,
> rotated, pooled, and how they die. Companion to [`SYSTEM_DESIGN.md`](SYSTEM_DESIGN.md). Most claims
> here are grounded in code (`lib/token-refresh.js`, `lib/auth-pool.js`, `lib/fetch-best.js`,
> `scripts/probe_auth_pool_worker.mjs`, `skills/quota-reporter/scripts/*`) and in live debugging.

| Section | What it answers |
|---|---|
| [0. TL;DR — the rules that matter](#0-tldr--the-rules-that-matter) | the six rules; read these even if you read nothing else |
| [1. Codex auth](#1-codex-auth) | storage, the two JWTs, why codex rarely refreshes |
| [2. Claude auth](#2-claude-auth) | four stores — the one that wins is not the obvious one |
| [3. The refresh-token rotation death spiral](#3-the-refresh-token-rotation-death-spiral) | rotation, two custodians, and what was ruled out |
| [3.5 Refreshing REVOKES the access tokens already issued (measured 2026-08-28)](#35-refreshing-revokes-the-access-tokens-already-issued-measured-2026-08-28) | **a refresh revokes access tokens already issued** — the rule most things got wrong |
| [3.6 Why codex never goes dark and claude does: who opens the conversation](#36-why-codex-never-goes-dark-and-claude-does-who-opens-the-conversation) | the initiator decides whether there is a gap at all |
| [3.7 Why the pool's dead accounts cluster on one plan (open question, measured 2026-09-07)](#37-why-the-pools-dead-accounts-cluster-on-one-plan-open-question-measured-2026-09-07) | what the plan column can and cannot be read to mean, and why refreshing on upload cannot buy sole custody |
| [4. `disabled_refresh_token` mode (centralized refresh + AT-only distribution)](#4-disabled_refresh_token-mode-centralized-refresh--at-only-distribution) | AT-only distribution when the hub is sole refresher |
| [5. Hub central refresh (the worker)](#5-hub-central-refresh-the-worker) | the worker: proactive refresh + lazy probe |
| [6. Failure modes & invariants (and the fixes)](#6-failure-modes--invariants-and-the-fixes) | every failure seen, its cause, and its fix |
| [7. Claude Desktop vs the CLI](#7-claude-desktop-vs-the-cli) | the two lanes, and who actually holds the credential |
| [8. Quota probing (how each source is measured)](#8-quota-probing-how-each-source-is-measured) | how quota is measured per source |
| [9. Key code map](#9-key-code-map) | where each concern lives in code |

---

## 0. TL;DR — the rules that matter

1. **Both providers use *rotating* refresh tokens.** Each refresh issues a *new* RT and invalidates the
   old one. Replaying a superseded RT is treated as token reuse and the provider revokes the **whole
   token family** → permanent `authentication_error` / `token_invalidated`.
2. **A credential can have only ONE refresher.** If two independent actors refresh the same account
   (two machines, two pool sessions, two overlapping worker runs, or Claude Desktop + the hub), they
   rotate each other out and the credential dies. It is the *reuse* that kills it, **not** the network/IP
   the refresh runs from — a valid RT refreshes fine from residential, AWS, and Azure alike (verified,
   [§3](#3-the-refresh-token-rotation-death-spiral)); a *successful* refresh is precisely what consumes the
   RT and orphans any other holder of that generation. This is the "refresh-token death spiral."
3. **`disabled_refresh_token` mode makes the hub the sole refresher**: borrowers get access-token-only
   blobs (RT stripped to a placeholder), the hub holds the one real RT and refreshes centrally.
4. **A desktop-used account IS poolable (fixed `4b9b49f`) — the old "don't pool it" rule is obsolete.**
   Claude Desktop periodically **rewrites the CLI keychain credential access-token-only** (`refreshToken=""`).
   The guard would upload that, and an empty RT used to slip past the strip-guard and **overwrite the real
   pooled RT with nothing** → the account died. Both the server (`isStrippedRefreshToken`) and the guard
   (`auth_json_is_stripped`) now **reject empty/absent RTs**, so the blank can't reach the pool. The desktop
   does **not** "revoke the OAuth family" (a myth — the CLI RT refreshes fine with the app open).
   (See [§7](#7-claude-desktop-vs-the-cli).)
5. **AT expiry ≠ death, and RT death ≠ account death.** An expired access token is normal and
   refreshable. A dead RT (`token_invalidated` / `401 unauthorized` / `authentication_error` /
   `refresh_token_rejected`) means nobody can renew — only an **owner re-login** can — but the access
   token already issued keeps working until it expires, and that can be weeks. The two are tracked as
   **two independent facts**: the row's `status` is what happened the last time the *access* token was
   used; `refresh_validity` is the *refresh* token's verdict, derived from `central_refresh` evidence. An
   account is *unavailable* / *archived* only when **both** are gone; RT-dead with a live AT is a warning
   carrying its deadline (the AT's expiry) and is still lent out (2026-09-05, see §6).
6. **A refresh REVOKES the access tokens already issued for that grant**, immediately, whatever their
   `expiresAt`. Not textbook rotation, and the most misleading property here: measured, a live AT went
   `200` → `401 OAuth access token has been revoked` one guard cycle after the hub refreshed that grant
   ([§3.5](#35-refreshing-revokes-the-access-tokens-already-issued-measured-2026-08-28)). Two rules follow:
   **whoever refreshes must hand the new AT to everyone still using the old one**, and `expiresAt` is an
   upper bound, never proof a token still works.

---

## 1. Codex auth

### Storage — CLI lane vs desktop-app lane (two lanes, like Claude — see [§7](#7-claude-desktop-vs-the-cli))
- **CLI/pool lane:** `~/.codex/auth.json`. Shape: `{ "tokens": { access_token, refresh_token, id_token, account_id }, "last_refresh": <iso> }`. The Codex CLI can self-refresh during use; the quota guard also probes, uploads, and replaces this file when weekly quota is low or the auth is invalid.
- **Desktop-app lane (`Codex.app`):** the standalone Codex desktop app manages its own local state and can hold the current RT/AT generation in memory. The hub never refreshes a pooled Codex RT before its AT expires ([§3 refresh timing](#superseded-2026-11-07)), so the app's own rotation is not raced by the hub. The client guard's restart logic is unchanged until the separate client plan ships; it never launches `codex login`.

### The two JWTs (critical, easy to get wrong)
- **`access_token`** — a JWT with `exp` **~10 days**. This is the *real* access-token lifetime and what the API uses.
- **`id_token`** — a JWT with `exp` **~1 hour**. Identity only; does **not** reflect the access token's
  life. `aud` is the CLIENT (`app_EMoam…`), not the API, so the API never sees it and an expired one
  cannot break an API call. It answers a different question — "is this login session still good?" —
  which is why it is short where the access token is long. Its real job here is to be **the alarm
  clock**: the codex CLI refreshes on the id_token's schedule, hours before the access token is at
  risk, and that is what keeps codex from ever going dark
  ([§3.6](#36-why-codex-never-goes-dark-and-claude-does-who-opens-the-conversation)).
- ⚠️ Pitfall: reading the codex AT lifetime from `id_token` (~1h) gives a wildly wrong "codex AT dies hourly"
  picture. Always decode **`access_token`** for AT expiry. `accessTokenMsUntilExpiry(authJson, "codex")`
  ([lib/token-refresh.js](lib/token-refresh.js)) decodes the access_token JWT `exp`, falling back to id_token
  only when access_token isn't a decodable JWT.

### Identity
- Pool account id is **canonicalized to the lowercased email** (`canonical_codex_account_id`,
  [skills/quota-reporter/scripts/quota_reporters.py](skills/quota-reporter/scripts/quota_reporters.py)) — falling back to the
  provider UUID, then `"codex-email-missing"`. Email-keying stops Team users who share a provider UUID
  from colliding.

### Refresh endpoint
- `POST https://auth.openai.com/oauth/token`, `client_id = app_EMoamEEZ73f0CkXaXp7hrann`,
  `grant_type=refresh_token`, no scope (`refreshCodexToken`, [lib/token-refresh.js](lib/token-refresh.js)).

### Consequence of the ~10-day AT
- A healthy codex account almost never sits inside the T-1h proactive-refresh window, so the worker's
  proactive refresh rarely fires on it. Codex mostly relies on the CLI's own passive refresh during a
  probe (the "`refresh_capture`" write-back). Codex `token_invalidated` failures are **RT** problems
  (rotation/death-spiral), not AT expiry.

---

## 2. Claude auth

### Storage — four stores, and the one that wins is not the obvious one
| Store | Path / service | Owner |
|---|---|---|
| **Encrypted token cache** ← *source of truth* | `oauth:tokenCacheV2` (older: `oauth:tokenCache`) inside `~/Library/Application Support/Claude/config.json`, encrypted with the `Claude Safe Storage` keychain key | **Claude.app** — modern Claude Code's real OAuth record. Holds one entry per `client_id` + scope set |
| **macOS keychain** | service `Claude Code-credentials`, account `$USER` | older Claude Code builds **and the quota guard** |
| **File** | `~/.claude/.credentials.json` | fallback for the CLI/guard (non-darwin primary); often absent on macOS |
| **Claude Desktop web session** | claude.ai session cookie (`sessionKey`) in `~/Library/Application Support/Claude/Cookies` | **Claude Desktop only** — a *separate* web-session auth, not OAuth ([§7](#7-claude-desktop-vs-the-cli)) |

- **Read order on macOS is token-cache first**, then keychain, then file (`read_claude_oauth_credentials`,
  [quota_reporters.py](skills/quota-reporter/scripts/quota_reporters.py)). A write that skips the cache is therefore
  **shadowed**: it returns success and changes nothing. That is not hypothetical — the guard wrote the
  cache in zero places until 2026-08-28, so every fetched or replacement AT was discarded on arrival
  ([§6](#6-failure-modes--invariants-and-the-fixes)). Write through `install_claude_credentials`, which
  writes all stores and reads back.
- **The cache holds several entries, across several client ids.** One account routinely carries more
  than one OAuth grant — this machine had three client ids, two of them inference-capable. A strip has
  to cover **every grant that can do inference**, not every entry of one client id: a second grant
  re-mints just as effectively, and rotating it revokes the tokens the hub is serving. That is what
  `claude_cache_entry_can_mint_inference` decides. Grants without inference scope are left alone.
- **Entry key shape** (read off a signed-in desktop cache, 2026-10-21):
  `acct:<account uuid>|<client uuid>:<organization uuid>:https://api.anthropic.com:<scopes, space-separated>`,
  with the three ids exactly what `GET /api/oauth/profile` returns for the token (`account.uuid`,
  `application.uuid`, `organization.uuid`); an entry carries `token`, `refreshToken`, `expiresAt`,
  `subscriptionType`, `rateLimitTier` and `identityChecked: true`, and `config.json` names the signed-in
  account in `lastKnownAccountUuid`. `write_claude_token_cache_credentials` creates the V2 entry
  (and sets `lastKnownAccountUuid`) when none qualifies, naming it from the profile call; it creates
  nothing if the profile cannot be fetched. It runs on every credential install, and also every guard cycle through
  `seed_claude_desktop_from_pool_credential`, which fills an empty desktop cache from a keychain/file
  credential that is in the hub's AT-only placeholder form (a machine served its account before this
  existed would otherwise wait hours for the next renewal). It never copies a real refresh token and
  never overwrites a qualifying entry: it reads desktop-cache occupancy separately because a ranked
  keychain/file winner does not prove the cache is empty. The strip still never copies one store's
  token into another. **This installs OAuth, not the independent Desktop web session.** A live check
  on 2026-10-21 wrote the V2 entry successfully, restarted the idle App, and still reached the sign-in
  form after Get started. Neither cache read-back nor `lastKnownAccountUuid` proves App login; see
  [§7](#7-claude-desktop-vs-the-cli).
- **Only an entry whose scope set includes `user:inference` is ever a credential.**
  `select_claude_token_cache_entry` skips every other entry for reading *and* for installing. A
  credential read from an entry takes the entry's scopes as its own; those become the uploaded blob's
  `scopes`, which is what the hub's refresh asks the provider for. A `user:profile`-only entry — which
  can hold the only real refresh token, because the strip leaves non-inference grants alone — read as
  the machine's credential would teach the pool to mint tokens that cannot infer, and installing into
  it hides a working token where Claude Code never looks. Measured 2026-09-17: that entry held the
  same access token as the inference entries. Among qualifying entries the provider's answer
  (`claude_credential_can_infer`) ranks first, as it does between stores.
- **Selection inside the cache is content-first too.** A cache may contain a high-scoring client/scope
  entry whose refresh token is the hub's `disabled-by-hub-refresh-token` placeholder alongside a
  lower-scoring entry with a real refresh token. `select_claude_token_cache_entry` ranks the real,
  non-placeholder token before client/scope metadata and expiry; otherwise the placeholder shadows
  the only rotatable credential and the next upload/probe repeats the same failure one level down.
- **A credential's stored `scopes` are a label, not the token's permissions.** They are read from the
  cache key the entry sits under (`claude_token_cache_scopes`) and copied along when the credential is
  written to another store, while the scopes the provider actually granted are fixed when the token is
  minted and are not observable from the blob. Measured 2026-09-17: the keychain, all three
  `tokenCacheV2` entries — including the `user:profile`-only one — and the pooled blob all held the
  same access token, every one of them labelled `user:inference`, and the provider refused it for
  inference. **Never treat the label as capability**: ask, with
  `probe_claude_inference_access` / `probeClaudeAccessToken`
  ([SYSTEM_DESIGN §6.8](SYSTEM_DESIGN.md#68-what-makes-a-claude-credential-usable)).
- **Capability outranks rotatability.** `claude_credential_rank` ranks a token the provider allows
  for inference above one carrying a real refresh token. The app's own grant reappears in
  `tokenCacheV2` with a real RT within minutes of a strip ([§7](#7-claude-desktop-vs-the-cli)); when
  that grant cannot do inference, the old rank handed it the read, the upload and — through the strip
  — the keychain, wiping a login that worked (measured 2026-09-17, 06:39 → 06:55).
- **Two different things are both called "desktop".** The claude.ai *cookie session* really is separate
  and unaffected by a stripped keychain RT. But the OAuth *token cache* above lives in Claude.app's own
  config, and every Claude Code session runs as a child of the Claude.app process — so the app's process
  tree is very much in the OAuth path ([§7](#7-claude-desktop-vs-the-cli)).

### Credential shape
- `credentials.claudeAiOauth = { accessToken, refreshToken, expiresAt (ms epoch), subscriptionType }`.
- **`expiresAt` is not the token's real lifetime.** A refresh on the grant revokes every access token
  already issued for it, whatever their stated expiry
  ([§3.5](#35-refreshing-revokes-the-access-tokens-already-issued-measured-2026-08-28)) — so a token
  claiming 30 days routinely dies in minutes. `accessTokenMsUntilExpiry(authJson, "claude")` reads
  `expiresAt - now` and is therefore an **upper bound**, not a prediction; anything that must know
  whether a token still works has to probe it.
- Observed lifetimes: a CLI-minted token claims **30 days**, a hub refresh returns `expires_in` 28800
  (**8 h**). Scope looked like the cause and is not — the correction and what to check instead are in
  [§3.5](#35-refreshing-revokes-the-access-tokens-already-issued-measured-2026-08-28) point 3.
- The pool blob is wrapped as schema `claude_credentials_v1` (`build_claude_auth_blob`), carrying
  `credentials`, `account_id`, `session_id`, `auth_last_refresh`, `claude_cli_state`.

### Identity
- Pool account id = **`claude-<email-lowercased>`** (the `claude-` prefix is added **client-side** in the
  reporter, e.g. `probe_claude` / `build_claude_auth_blob`; the server's `deriveClaudeAuthPoolEntry` takes
  `account_id` as-is).
- ⚠️ **Identity and credential live in different files, and installing a credential moves only one of
  them.** The email comes from `claude auth status --text`, falling back to `oauthAccount` in
  `~/.claude.json`. `install_claude_credentials` writes the four *credential* stores ([§2](#2-claude-auth))
  and touches neither. So installing a fetched credential swaps the token and leaves the identity
  record naming whatever account was there before — the probe then reads quota through the new token
  and the name off the old record.
- Codex has no such split: its identity is read back out of `auth.json`, the same artifact the install
  writes, so identity cannot drift from the credential. This failure mode is claude-only.
- **The binding that fixes it**: every claude install records the SHA-256 of the access token it wrote
  next to the account that token belongs to (`access_token_fingerprint` in
  `~/.claude/quota-guard/known_auth.json`). `resolve_claude_installed_identity` matches that
  fingerprint against the token now in place, so the reported identity is derived from the credential
  rather than from a record that can go stale. No match means the machine is running a credential the
  guard never installed — its own login — and the CLI's own answer stands.
- **Measured (2026-08-25 → 09-03, `claude-qpt0311@uw.edu`)**: a borrower's guard was served
  `claude-leizhang0121@gmail.com` 90+ times and reported it under `claude-qpt0311@uw.edu` every time —
  same access token (identical `expiresAt` to the millisecond), same quota numbers, wrong account.
  Three consequences, all from that one drift: the dashboard published one account's quota under
  another's id; `qpt0311` looked alive for ten days while its own credential had been dead since
  08-07; and because the guard kept self-reporting the broken account as current, it re-fetched a
  replacement every ~17 minutes for ten days without ever converging.
- **Attribution is the hub's call, not the client's.** Because the client cannot know whose token it
  is running, its `account_id` is a *claim*. Every claude report now also carries
  `access_token_fingerprint` (SHA-256 of the access token, never the token), and the hub keeps
  `auth_pool_token_fingerprints`: every access token it has ever stored, keyed to its account, written
  from the one place all of them pass through (`upsertAuthPoolEntry` -- uploads, central refresh and
  fetch-best's `refresh_current`; what fetch-best serves is that blob with only the RT stripped), and
  again by the probe worker each cycle as it decrypts every pooled blob -- which is how tokens pooled
  before the map existed, still held by borrowers, become resolvable within one cycle of deploy. On
  ingest the hub files the report under the token's account and, when that differs from the claim,
  stamps `usage_summary.identity = {claimed_account_id, resolved_account_id, resolved_by}` on the
  report. An unknown fingerprint is the machine's own login -- the claim stands. This is what makes an
  already-drifted machine correct on its very next report, with no install and no local state.

### Refresh endpoint
- `POST https://platform.claude.com/v1/oauth/token`, `client_id = 9d1c250a-e61b-44d9-88ed-5944d1962f5e`,
  CLI-style User-Agent (`refreshClaudeToken`, [lib/token-refresh.js](lib/token-refresh.js)).
- **Scope**: the credential's own `scopes`, falling back to `user:inference` once if the provider
  rejects them. A rejected refresh does not consume the refresh token, so the narrow retry costs one
  request and cannot orphan the grant. Every refresh logs `{requested_scope, granted_scope,
  expires_in}` so the lifetime a scope buys stays observable rather than inferred.

---

## 3. The refresh-token rotation death spiral

```
Machine/actor A refreshes RT_n  ->  gets RT_{n+1}, RT_n invalidated at provider
Machine/actor B still holds RT_n ->  refreshes RT_n  ->  REJECTED (reuse) -> family revoked
```

Any time **more than one independent custodian** refreshes the same account, they rotate each other
out. Sources of "more than one custodian" observed in this project:
- The same account logged into **multiple machines**, each with a real RT (the original motivation).
- **Multiple pool sessions** of one account (different `session_id`), each a different RT generation —
  the worker refreshing >1 in a run = replay (fixed, [§6](#6-failure-modes--invariants-and-the-fixes)).
- **Two overlapping worker runs** both refreshing the same entry (fixed, [§6](#6-failure-modes--invariants-and-the-fixes)).
- ~~The Claude Desktop app's `host-auth-refresh`~~ **(corrected — NOT a death-spiral source).** The desktop
  app does **not** refresh/rotate the pooled OAuth family (earlier drafts wrongly listed it here; the CLI RT
  refreshes fine with the app open). Its real, *separate* harm was blanking the keychain RT, which used to
  wipe the pooled RT on upload — a different bug, now fixed ([§7](#7-claude-desktop-vs-the-cli)).
- **Repeated CLI re-logins** of the same account, each minting/rotating an OAuth grant and orphaning the previously-pooled copy.
- **A lane the guard cannot see** — a second machine, the Codex desktop app, an IDE extension — still
  holding a real RT on a grant the hub believes it owns alone. This is what makes a personally-owned
  seat die where a service account does not, and it is why the pool's dead entries cluster on one
  plan without that plan being the cause ([§3.7](#37-why-the-pools-dead-accounts-cluster-on-one-plan-open-question-measured-2026-09-07)).

**Refresh is single-use: a *successful* refresh is what consumes the token.** `ok:true` does **not** mean
"the RT is still yours to keep" — it means "that RT was spent, and here is its replacement (the next
generation)." The old RT is invalidated at the provider the instant the new one is issued. So if the caller
doesn't persist the returned RT, **whoever still holds the old generation is now orphaned** (next use →
`authentication_error`). This is the exact knife-edge two custodians cut each other on, and it has nothing
to do with *where* the refresh runs.

**Ruled out — it is NOT a datacenter / cloud-IP / geo binding** (tested 2026-06-17, recorded so nobody
re-chases it). One *valid, current* claude RT was refreshed with identical code/headers from three
environments; only the egress differed:

| Environment | Egress | Refresh a valid RT? |
|---|---|---|
| Residential (owner's Mac) | home IP | ✅ (×3) |
| AWS — Vercel function | `54.236.11.217` | ✅ |
| Azure — GitHub Actions runner | `57.151.137.138` (AS8075 Microsoft) | ✅ |

All three succeed — so the worker's `authentication_error` was **not** its cloud IP being rejected. The
actual cause was a **hub-side bug** (the "two custodians" framing was wrong — there was only ever *one*
refresher, the hub, killing itself):

> **The freshness-gate drop (root cause, fixed `bd96ae0`).** `applyRefreshToBlob` updated claude's
> `expiresAt` but **not** the top-level `auth_last_refresh` mirror (the guard sets that mirror = `expiresAt`,
> [quota_reporters.py:1602](skills/quota-reporter/scripts/quota_reporters.py:1602)). So a centrally-refreshed
> blob carried a rotated RT but an **unchanged `auth_last_refresh`** → `shouldReplaceAuthPoolEntry`
> ([lib/auth-pool.js:314](lib/auth-pool.js:314)) returned `false` (equal, not greater) → `upsertAuthPoolEntry`
> **dropped the write-back**. The hub kept the now-spent `RT_n`, replayed it next cycle → reuse → family
> revoked → `authentication_error`. Confirmed on live data: every claude entry's `auth_last_refresh`
> equalled its `expiresAt` and never advanced across refreshes. **Fix:** the claude branch of
> `applyRefreshToBlob` now bumps `auth_last_refresh = expiresAt` on every refresh (mirroring what codex
> already did for `last_refresh`).

**Why codex was immune:** codex's `applyRefreshToBlob` already bumps its own `last_refresh` on every
refresh, so its write-back was never dropped. (Its ~10-day AT also means it refreshes ~30× less often than
claude's ~8 h AT, so even the latent bug had far fewer chances to fire — but the decisive difference is the
`last_refresh` bump.) This is why the pool was ~half-healthy on codex and **0/3 on claude** before the fix.

*(Aside — the rotating-token "two custodians cut each other" hazard above is still real in general, e.g.
the desktop host-auth refresher ([§7](#7-claude-desktop-vs-the-cli)),
and the `ok:true` cloud tests genuinely burned the owner's keychain RT by consuming it — but that hazard was
**not** what was killing the pool. The freshness-gate drop was.)*

---

## 3.5 Refreshing REVOKES the access tokens already issued (measured 2026-08-28)

Textbook OAuth rotation invalidates the **refresh** token and leaves outstanding access tokens alone
until they expire. **This provider does not.** A successful refresh revokes every access token
previously issued for that grant, immediately.

Measured with a pinned access token re-probed against the read-only `/api/oauth/profile` (no refresh,
no rotation, nothing consumed):

| Time (UTC) | Event | Pinned AT |
|---|---|---|
| 23:01:51 | Claude Code mints the token; `expiresAt` claims **30 days** | — |
| 23:04:06 | probe | **200 alive** |
| 23:14:51 | guard uploads the real RT; `/api/auth/upload` refreshes it to verify (hub records `auth_expires_at` = upload + 8 h) | — |
| 23:19:07 | probe | **401 `OAuth access token has been revoked`** |

Three consequences, all of which had been misread before this was measured:

1. **`expiresAt` is not the lifetime.** The 30-day value is real but almost never reached — the token
   is revoked by the next refresh of the grant long before it expires. Any logic that decides "is this
   token still good?" from `expiresAt` alone (e.g. `fetched_auth_near_expiry`) is reading a number that
   does not describe reality.
2. **Verifying an upload kills the uploader.** `/api/auth/upload` refreshes to verify, which revokes
   the access token the uploading machine is still running on. The response used to carry metadata
   only, so the client then stripped its RT and was left with a revoked AT and a placeholder RT: dead,
   and unable to refresh its way out. The response now returns `refreshed_auth_json` (AT-only, via
   `stripRefreshToken`) and the client installs it **before** stripping.
3. **The 8-hour AT is NOT explained by scope — that hypothesis is falsified.** The obvious story was
   that the hub asked for `user:inference` alone (`expires_in: 28800`) while the CLI's own scope set
   mints 30-day tokens on the same `client_id`. `6e08c8f` made the refresh use the credential's own
   scopes with a narrow fallback. **Deployed 2026-08-28 06:2x UTC; the two uploads that followed still
   produced pool access tokens with a lifetime of exactly 8.00 h.** So either the provider rejects the
   wide scope on a *refresh* grant and the fallback fires every time, or scope does not determine the
   lifetime of a refresh-minted AT at all. The `token_refresh` telemetry
   (`requested_scope` / `granted_scope` / `expires_in`, [lib/token-refresh.js](lib/token-refresh.js))
   distinguishes those two, but it lands in Vercel runtime logs and has not been read yet — **do that
   before touching scope again.** Either way this was never the failure: revocation-on-refresh happens
   at any lifetime.

**The refresh token is more forgiving than the access token.** At 23:19 the local stores held only the
placeholder, yet at 00:39 the machine produced a brand-new AT+RT — a live process refreshed using an
in-memory copy of the RT the hub had already spent at 23:14. So a spent RT is not always hard-invalidated.
Not always accepted either: `refresh_token_rejected` has fired 136 times in the guard log. Treat it as a
race window, not a rule.

---

## 3.6 Why codex never goes dark and claude does: who opens the conversation

Both sources rotate about ten times a day. Codex has had zero outages; claude had two this week, each
ending with its owner logging back in by hand. The difference is not the provider's generosity — it is
**which side initiates the refresh**, and everything else follows from that.

### The mechanism, side by side

| | **Codex** | **Claude** |
|---|---|---|
| Refresh trigger | client's **`id_token`, ~1 h** — a clock | client's `expiresAt`, nominally 30 days |
| Does that clock ring? | every hour, while the AT still has ~10 days | **never** — the token is *revoked*, not expired, so the deadline it watches never arrives |
| Who opens the conversation | **the client**, on schedule | **the hub**, on upload-verify or worker cron |
| Refresh and delivery | the **same request**: `fetch-best` refreshes and hands the result back in one call | separate: the hub refreshes, the client finds out later |
| Exposure window | **zero** | until the client next probes — one guard cycle, or longer |
| Can the client re-mint on its own? | **no** — no super key, so it waits | **yes** — the desktop session key ([§7](#7-claude-desktop-vs-the-cli)) |

### Why zero, and not "one guard cycle"

The intuition that an AT-only codex client must go dark for up to a guard cycle after a central
refresh is right — *if* the hub refreshes on its own. It does not get the chance. Observed
2026-08-30: the client asked at 18:28:10 because its id_token was near expiry, `fetch-best` took the
`refreshed_current` path, and the hub refreshed **inside that request** and returned the result.
Local `last_refresh` and the pool's `auth_last_refresh` match to the millisecond
(`17:40:12.928`) — one operation, not two. The old token dies at the instant the new one lands in the
caller's hands.

A gap can only open when the hub rotates a grant while its user is not looking. Codex's hourly clock
means someone is almost always looking.

### The margin is thinner than it looks, and claude spends it

Codex's trigger fires at 20 minutes left against a 15-minute guard cycle — a five-minute margin, and
only if the run actually happens. A run that dies takes the margin with it, and the likeliest way for
one to die is the **claude** probe: `claude auth status` is slow cold, and per-call retries used to
compound to 120 s (2 calls x 2 attempts x 30 s). claude and codex share one guard process, so a slow
claude probe spends codex's headroom. `CLAUDE_AUTH_STATUS_TOTAL_BUDGET_SECONDS` (60 s) now caps all
of those calls together.

Worth being precise about why codex survives anyway: **not** the five-minute margin, which one lost
run erases. An expired id_token is simply harmless — measured 2026-08-30 with id_token 2.2 minutes
past expiry, a placeholder refresh token, and a valid access token: `/v1/me` returned **200** and
`codex login status` returned **rc=0, "Logged in using ChatGPT"**. The API never sees the id_token
([§1](#1-codex-auth)), and the CLI does not refuse to work without a fresh one. (This contradicts the
older note that a stale id_token makes an AT-only client's own refresh fail; that failure, if it is
real, is not on this path.)

Claude has neither cushion: its trigger reads an `expiresAt` that never arrives, and its access token
going invalid is an immediate 401.

### Refresh on demand, not on a clock

Codex renews hourly because its id_token expires hourly. That cadence turns out to be **more than
the evidence requires**. Measured 2026-08-30 in an isolated `CODEX_HOME`, with an id_token 6 minutes
past expiry, a placeholder refresh token, and a valid access token:

| Operation | Result |
|---|---|
| `/v1/me` (direct API) | **200** |
| `codex login status` | **rc=0**, "Logged in using ChatGPT" |
| `codex exec` — a real inference | **rc=0**, correct reply, **10,870 tokens billed** |

A stale id_token breaks nothing, including the inference path. The API never sees it — its `aud` is
the client, not the API ([§1](#1-codex-auth)). (Bounded claim: 6 minutes of staleness, three
operations. It does not prove an id_token is never needed for anything.)

So the rule this project settles on is **refresh on demand, not on a clock**:

- **Do not** renew pre-emptively on a timer. Every refresh spends a single-use token and revokes the
  access tokens already issued for the grant — a cost paid on every tick, whether or not anything was
  wrong.
- **Do** renew the moment a credential is actually refused. A 401 is the only signal that is never a
  false alarm, and it arrives exactly when renewal is worth its cost.
- The claude client already works this way: an AT-only 401 reports
  `claude access token rejected (at-only; hub holds the RT)`, `needs_fresh_access_token` routes it to
  `refresh_current`, and the hub refreshes in place and hands the result back
  ([§6](#6-failure-modes--invariants-and-the-fixes)). What was missing was not the trigger but the
  hub honouring it — `refresh_current` used to serve without refreshing.
- Codex's hourly cadence is left alone: it costs nothing visible (its client cannot re-mint, so
  rotations start no tug-of-war) and codex has had zero outages. Changing a healthy system to match a
  principle is not worth the risk.

### What claude can and cannot copy

- **Cannot:** the super key. It belongs to the desktop app, and it is why a claude client answers a
  revoked token by minting its own instead of waiting ([§3.5](#35-refreshing-revokes-the-access-tokens-already-issued-measured-2026-08-28)).
- **Cannot:** a longer AT, or the provider's revoke-on-refresh behaviour.
- **Can:** make the client the initiator. Claude has no `id_token`, but it does not need one — the hub
  knows its own rotation schedule, and a client that asks "is the credential I hold still the one you
  are serving?" every cycle costs a digest comparison and consumes nothing. Whoever asks first turns
  refresh-and-deliver into a single atomic step, which is the whole of codex's advantage.

---

## 3.7 Why the pool's dead accounts cluster on one plan (open question, measured 2026-09-07)

Live pool, 2026-09-07 ~19:05Z: codex **Team 6/6 hard-dead**, **Pro 0/12**, **Plus 1/3** (the twelfth
Pro row carries `token_count event was present but missing quota details` — a probe failure, not an
auth one). **This snapshot cannot settle what the plan column means, and an earlier draft of this
section wrongly said it could.** Plan and account type are collinear here: every Team entry is a
person's own seat, every Pro entry is a service account, and there is no Team account nobody logs
into and no Pro account a human uses daily. Both control cells are empty, so the plan effect and the
account-type effect are not separable from a cross-section.

**The revocation machinery is a property of the authorization server, identical for every plan.**
Free/Plus/Pro/Team all present at the same `auth.openai.com/oauth/token` under the same rotation and
reuse detection ([§3](#3-the-refresh-token-rotation-death-spiral)). Non-Team accounts in that same
snapshot died with the identical error strings — `2290472798@qq.com`, `82008420@qq.com`,
`zsll714253147@gmail.com`, `a.lbertjeffr.eyson6700@googlemail.com` (`token_invalidated` / `401
unauthorized`), `mengen.wang@stardust.ai` (**Plus**, `token_invalidated`), and on the other provider
entirely, `claude-yanqiufu@gmail.com` (`authentication_error`). The two self-inflicted incidents in
[§6](#6-failure-modes--invariants-and-the-fixes) (multi-session replay, overlapping worker runs) are
the cleanest evidence: no external custodian was involved at all, and the hub killed plan-agnostic
entries by replaying its own spent token. What that establishes is narrow but solid: **no
Team-specific provider behaviour is *needed* to explain these deaths.** It does not establish that
the plan contributes nothing.

**The strongest evidence against a plan effect is longitudinal, not cross-sectional.** The June-era
pool snapshot (`database-beige-bell.db`, deaths recorded 2026-06-02 → 06-09) has the plans dying at
the same rate:

| Plan | Accounts | Dead | Rate |
|---|---|---|---|
| Team | 13 | 10 | 77% |
| Pro | 4 | 3 | **75%** |
| Plus | 2 | 2 | 100% |

Pro was not immune then, and three of the accounts that were dead in June — `preseenai@gmail.com`,
`guanghuanhou@hotmail.com`, `leizhang0121@gmail.com` — are alive in the September pool because
someone re-onboarded them. **Today's 0/12 is a snapshot with two confounds baked in.** First, the
fixes shipped between those dates (`disabled_refresh_token`, the freshness-gate fix `bd96ae0`, the
empty-RT wipe fix `4b9b49f`, the Phase-4 strip) all protect *machines running the guard*, and no
machine runs a Team seat — the surviving population is exactly the population the fixes reach.
Second, **repair is asymmetric**: a service account has an operational owner and gets re-uploaded, an
employee's seat is left dead. A cross-section therefore measures who gets fixed as much as who dies.

**Over full event history, duration differs sharply between plans and incidence is inconclusive.**
Measured
2026-09-08 over the retained `auth_pool_quota_events` (~30-day span), using `isHardAuthError` as the
predicate and taking each account's plan from its **credential** (`auth_pool_entries.plan_name`, the
id_token claim) rather than from event rows:

| Plan | Accounts | Ever dead | Probes | Episodes | Healthy days (at risk) | Hazard /healthy-day (95% CI) | Time-weighted hard |
|---|---|---|---|---|---|---|---|
| Pro | 12 | 10 | 38,198 | 31 | 314.4 | 0.099 [0.067, 0.140] | 13.4% |
| Team | 6 | 6 | 12,074 | 9 | 49.1 | 0.183 [0.084, 0.348] | **66.0%** |
| Plus | 3 | 3 | 8,043 | 6 | 58.5 | 0.103 [0.038, 0.223] | 29.0% |

> **Trap for anyone writing such a query: `refresh_token_rejected` is the dominant codex death class
> and its string contains none of the words you would grep for.** No `invalid`, no `401`, no `auth`.
> It is 20,482 of the codex events (and 6,552 claude ones) — more than every other hard failure
> combined — so an error-string regex built from the obvious keywords silently undercounts deaths by
> most of them, and makes accounts that died for days read as never having died. Use
> `isHardAuthError` ([lib/auth-status.js](lib/auth-status.js)), which is the predicate the code
> itself decides with; do not re-derive the list.

An *episode* is a contiguous run of hard-auth observations — the unit that matters, because a raw
event count multiplies one death by however many cycles probed it (`jingwei.zou@` shows 101 hard
events from a single episode). The time-weighted column charges each hard observation the gap to the
next observation, so an account probed rarely is not silently discounted; it tracks the probe share
closely, so the simpler column is not badly biased. Capping each gap at one hour — so a probe outage
cannot be charged as continuous death — gives Pro 14.9%, Team 66.4%, Plus 31.1%: the same shape.
Capping *raises* Pro because it shrinks the denominator as well as the numerator, and what it removes
is not distributed evenly. The truncated share of span is almost identical between the two plans —
Pro 18.9%, Team 19.6% — so the difference is not that Pro has more observation gaps; it is **what the
gaps are made of**: only 7.2% of Pro's truncated time was dead against Pro's 13.4% overall, so
removing it takes out a healthier-than-average slice and the ratio climbs, while 64.4% of Team's
truncated time was dead against its 66% overall, which makes the removal nearly neutral. Team is
insensitive to the choice of measure because it is dead most of the time however the window is cut.
Uncapped measures the share of wall-clock spent dead; capped measures the share of observed time.
Both are defensible and neither changes the conclusion.

**Base rate, for anyone waiting on one of these events.** 46 episodes across 30.3 days over the whole
codex pool is ~1.5 a day against ~1,930 probes a day, but that is a calendar rate over a pool where
most accounts were dead much of the time. Only a *currently healthy* account can produce a death
transition, so the forward rate is the current healthy set (12 Pro + 2 Plus, and no Team) multiplied
by each plan's at-risk hazard: **λ ≈ 1.39 per day**, median wait ~12 h. (A first attempt divided the
healthy accounts' episodes by calendar days and got 1.12 — that drops the numerator's dead accounts
without dropping the dead time they contributed to the denominator, and biases the rate low.)

Treating it as Poisson, the probability that `auth_pool_death_events` is still empty after t hours:

| t | 3.5 h | 12 h | 24 h | **48 h** | 72 h |
|---|---|---|---|---|---|
| P(still zero) | 81.7% | 50.1% | 24.9% | **6.2%** | 1.6% |

So a few hours of silence carries no information at all, and even a full day is close to a coin flip.
**Set the "something is wrong with the writer" line at 48 hours** — the 5% tail is at 51.8 h on this
λ and at 41.8 h on the capped-gap variant, so 48 h sits between them — at which point the thing to
check is whether `recordAuthPoolDeathEvent` is being called at all, rather than continuing to wait.
Three caveats: Poisson assumes independent episodes, and deaths here plausibly
cluster (one workspace event can take several seats at once), which makes long silences *more* likely
than the table says and the line if anything conservative; and a `revival` row would also land first
and partly validate the writer, though with `error` and `last_healthy_probe_at` necessarily null.
Third, λ tracks the *current* healthy set and is not a constant: repairing the six dead Team accounts
would return them to the risk set at Team's hazard and push λ toward ~3/day, which would pull the
alarm line in to roughly a day. Recompute it from the healthy set rather than treating 48 h as fixed.

**Incidence: the honest answer is that this data cannot tell.** The point estimate has Team at
0.183 onsets per healthy-day against Pro's 0.099 — a rate ratio of **1.86** — but with only 9 Team
episodes the 95% CI on that ratio is **[0.89, 3.90]**. The lower bound is below 1, so "Team dies more
often" and "every plan dies equally often" are both inside the data. Do not report either as a
finding.

*An earlier revision of this section did report one*, claiming incidence was flat at 0.75–0.81
episodes per thousand probes. **That denominator was wrong.** Probes accumulate during dead time as
well as healthy time, and an account that is already dead cannot die again — its dead time is not
exposure. Team spends ~62% of its probes already dead, so a per-probe rate dilutes exactly the plan
that stays dead longest, manufacturing the flatness it then reported. The at-risk denominator above
(days observed *healthy*) is the correct one; it just does not have the power to settle the question.
Credit to the "Hub quota显示异常" session for the correction. Its own hazards run ~24% higher than
these (Team 0.231, Pro 0.124) because it measures at-risk time with gaps capped at an hour; the rate
*ratio* is identical to two decimals either way (1.87 vs 1.86), which is what matters here.

**What would settle it, and why waiting will not.** At the observed ratio, about 1.5x the current
episode count makes it significant — 14 Team and 46 Pro episodes put the CI lower bound at 1.01. The
15 extra Pro episodes accrue on their own: 12 healthy Pro accounts at 0.099 produce ~1.18 a day, so
about 13 days. **The 5 extra Team episodes never arrive.** All six Team accounts are currently dead,
so their forward hazard contribution is exactly zero — a dead account cannot supply an onset. Repair
them and they return to the risk set at ~1.10 a day, which is 5 episodes in ~4.5 days.

So the question "is Team structurally more fragile" **cannot be answered by waiting**: its
precondition is fixing the Team seats, which is the operational problem the question was asked about.

**Partially resolved 2026-09-08, and the ceiling is now known.** Three seats came back —
`hr@`, `derek@`, `bd@` — and three cannot: `jingwei.zou@`, `xingye.li@`, `guojian.liu@` are
individuals' own accounts that nobody else can re-onboard. Team's forward contribution is therefore
capped at three accounts, ~0.55 episodes a day, putting the 5 additional Team episodes about **9 days
out** rather than the 4.5 a full repair would have given. The pool-wide forward rate rises to
λ ≈ 1.94/day (median wait ~8.6 h), which pulls the writer alarm line in to roughly 30 hours.

That cap is itself worth reading as evidence about the original question. Half the Team population is
unrecoverable not because the credential is fragile but because **nobody but its owner can restore
it** — which is the repair-path asymmetry this section already identifies as the real difference,
showing up as a hard limit on the measurement rather than as a hazard.

**And more data alone would not fix the sampling bias** noted above — that one is structural, not
random. Doubling the sample narrows the interval around a *biased* point estimate, which reads as
significance without being it. Comparable exposure has to be built in: stratify by time-since-recovery,
or measure both plans only over the first N hours after each recovery, so the comparison is "a
freshly repaired Team seat against a freshly repaired Pro account" rather than "Team always just
after repair against Pro during long uneventful stretches." If the Team seats are repaired and start
accruing again, that stratification has to be designed in from the first day — retrofitting it onto
an accumulated pile is what does not work. (Both points from the "Hub quota显示异常" session.)

**Duration is the difference that survives.** Team spends ~66% of the window unusable against Pro's
~13% — a gap far too large to be a sampling artefact, and stable across every denominator either
session tried. That shape still argues against the second-custodian hypothesis as the discriminator:
a custodian rotating the pooled copy would raise the *onset* rate, which is the quantity that turns
out to be indistinguishable. It is the signature of **deaths that are never repaired**, not of
something killing Team accounts more often — the same survivorship point the June snapshot made, now
with the mechanism named. One caveat on the incidence figure that no CI captures: Team's 49 healthy
days are mostly the stretch immediately preceding each death, while Pro contributes long uneventful
stretches, so the two plans' healthy time is not sampled from comparable periods.

Only `leizhang0121@gmail.com` and `ceshi@stardust.ai` never went hard-dead at all. Caveats that
travel with these numbers: the population is restricted to accounts still holding a pooled credential
(so accounts deleted after dying are excluded, and Team is 6 here against 8 counted across all
history); the retention window bounds the span; and `ceshi@` has 565 probes against ~3,000 for the
others, so its clean record is partly low exposure and not evidence that it is the healthiest.

*(An earlier revision of this section reported a coarse "ever hard-dead" table and read it as showing
the plan effect vanishing. The binary is too blunt — it throws away magnitude, which is where the
whole difference lives. Credit to the "Hub quota显示异常" session for the correction; its own figures
differed because its error-string regex omitted `refresh_token_rejected`, which is 20,482 of the
codex events and the dominant death class on every plan.)*

**`codex workspace out of credits` is Team-exclusive but does not predict death.** Seven accounts
have ever reported it and all seven are Team; no Plus, Pro, or Pro Lite account ever has, which
follows from workspace credits being a workspace concept. It looked like the plan-specific mechanism
this section is missing, and it is not: the one Team account that never reported it died too, and
ten Pro accounts died without it. Recorded so the next investigation does not re-chase it.

**The schema is why this was easy to get wrong.** `auth_pool_invalidated_notifications` is a
current-state table, not a death log: an account that is repaired vanishes from it. "Pro does not
die" is precisely the illusion that produces, and answering the question properly needs deaths
recorded as events — with plan, custodian evidence, and time-to-repair — rather than reconstructed
from an old database file.

**The leading hypothesis is that what splits the pool is whether a human is still logged into the account** — leading, not established. Every healthy
entry is a service or role account nobody signs into personally — `professional@`, `solutions@`,
`algorithm@`, `ir@`, `ceshi@`, `starbench@`, plus a handful of gmails dedicated to the pool. Every
dead entry is a personally-owned seat, and the one dead non-Team entry (`mengen.wang@stardust.ai`) is
a personal seat too. Corroborating this from the other side: across 59 reporter heartbeats, **no
machine is running a Team account** — each one was long ago swapped onto a pool service account, so
the pooled Team copy is the only copy the hub can see, and something outside the guard's view is
moving the grant.

**The clock says which something.** Death-after-upload, measured:

| Account | Plan | Uploaded | First invalid | Δ |
|---|---|---|---|---|
| `bd@stardust.ai` | Team | 09-07 01:35:17 | 09-07 02:51:09 | **76 min** |
| `derek@stardust.ai` | Team | 09-06 05:59:27 | 09-06 07:13:06 | **74 min** |
| `mengen.wang@stardust.ai` | Plus | 09-03 05:35:05 | 09-03 06:48:25 | **73 min** |
| `hr@stardust.ai` | Team | 08-30 09:26:29 | 08-30 22:35:18 | 13 h |
| `guojian.liu@`, `xingye.li@`, `jingwei.zou@` | Team | 08-17 | 08-20 / 08-21 | 3–4 d |

Three of them land inside a three-minute band at one id_token cycle. The upload's verification
refresh mints a fresh ~1 h id_token; the codex CLI self-refreshes at 20 minutes remaining
([§3.6](#36-why-codex-never-goes-dark-and-claude-does-who-opens-the-conversation)), so any other
holder of a real RT on that grant fires 40–60 minutes later, and one guard cycle turns that into the
73–76 minutes observed. The 3–4 day group is a different death: those three carry raw-UUID
`session_id`s from a pre-`authsess_` client, and their machines simply stopped reporting.

**Why the upload-verify refresh could not close this, though it looked like it should** — historical
as of 2026-09-15; see the handoff note at the end of this subsection. The instinct is that the hub
should refresh on upload so that it alone holds the live RT. It used to do exactly that
(`sync_current_codex_auth_pool` → hub verification refresh → `install_uploaded_codex_refresh` →
`strip_local_codex_refresh_token`), and it could not deliver sole custody:

1. **The strip only reaches the machine running the guard.** A second laptop, the Codex desktop app,
   an IDE extension, or any machine without the guard keeps its real RT untouched.
2. **Rotation does not evict another holder; it orphans one.** It leaves them on the superseded
   `RT_n`, and their next scheduled refresh replays it — which is the reuse that revokes the family,
   the hub's live `RT_{n+1}` included. The refresh converts a second custodian into a timed one.
3. **A fresh `codex login` mints a different grant entirely**, which no amount of rotating the old
   one touches.

The general rule this restates: the danger of `RT_n` is not that it still works — it cannot be
exchanged for anything — but that it still *exists* somewhere that will present it. Every fix in
[§6](#6-failure-modes--invariants-and-the-fixes) for this failure class eliminates a replay
(one canonical entry per account, serialized worker runs) rather than trying to out-race the other
holder.

<a id="superseded-2026-11-07"></a>
> **Superseded 2026-11-07 — the hub refreshes Codex only after the AT expired.** The 2026-09-15
> `refresh_handoff_state:"pending"` mechanism is removed. A full-RT Codex upload is stored without any
> hub refresh and returns `local_auth_untouched:true`; the hub spends a pooled Codex RT only after the
> pooled AT has expired (`hubRefreshDue`, `lib/refresh-timing.js`). The worker probes Codex with the RT
> stripped, `refresh_current` and the worker refresh only expired entries, and the id_token
> precautionary refresh no longer exists. A live holder renews hourly and re-uploads every 15 minutes,
> so the pooled blob is replaced long before expiry; an expired AT means the holder is gone. Residual
> risk: a live holder whose guard stopped uploading leaves a stale pooled RT, and the first hub refresh
> then revokes the family (the owner re-logs in). The hub ignores `defer_codex_refresh`, which the
> Python client still sends until the separate client plan ships ([SYSTEM_DESIGN §3.5](SYSTEM_DESIGN.md)).
>
> The paragraphs below describe the removed 2026-09-15 handoff and its measurements; they are kept as history.

> This attacks point 2 above at its root: with no rotation on upload, there is no superseded `RT_n`
> for a second custodian to be orphaned on. Points 1 and 3 are untouched — a machine without the guard
> still holds whatever it holds, and a fresh `codex login` still mints a different grant.
>
> **Not yet demonstrated by the data, and do not read the current quiet as proof.** At
> 2026-09-15T21:16Z the pool had gone 11.6 h without a death against a pre-fix rate of 10.25/day
> (`auth_pool_death_events`, 62 deaths over 6.05 days). Poisson would call that a 0.7 % event, and
> that is the wrong test twice over: deaths cluster, and **a 28.8 h quiet stretch had already occurred
> on the old code**, ending at the last pre-fix death. Rollout is also partial — of 20 reporters
> heartbeating in the preceding three hours, **14 were still on `877452f` and only 6 on `8486ba7`**,
> i.e. roughly 30 % of the fleet was running the deferred-rotation path at all. The measurement that
> would count is the rotation→death interval collapsing at the short end: pre-fix, 5 of the 13 deaths
> with a usable `hub_last_refresh_at` fell within 90 minutes of a rotation (median 223 min).

**The one genuinely Team-flavoured amplifier:** shared role mailboxes that sit on Team seats (`bd@`,
`hr@`) get `codex login` run against them by several people, so their custodians rotate each other
out without any of them doing anything wrong.

**Not established.** Whether the plan contributes anything at all, on top of the custodian effect.
Which non-guard lane is doing the refreshing — desktop app, IDE extension, or a second machine
([§7](#7-claude-desktop-vs-the-cli) covers the two-lane shape) — is inference from the timing, not
measurement; confirming it means comparing grant generations, which needs the stored blobs.
Team-workspace admin revocation, SSO session policy, and seat churn remain untested as contributing
causes; nothing here points at them, and nothing rules them out.

**First real classification (2026-09-09), and it shows the rule above is too coarse.**
`auth_pool_death_events` recorded its first death 33 hours after the table went live:

```
preseenai@gmail.com   Pro
  last_healthy_probe_at   2026-09-09T07:01:45Z
  hub_last_refresh_at     2026-09-09T07:17:00.986Z
  observed_at             2026-09-09T08:28:47Z    auth invalidated (token_invalidated)
  central_refresh_verdict rejected  (401)
```

All four fields populated, which closes the question of whether the writer passes them through. By the
rule stated above the hub's refresh falls **inside** the healthy→dead interval, so the death is
*unattributable*. That verdict is unsatisfying on inspection: the 07:17 refresh **succeeded** — it is
what set `auth_last_refresh` — and a successful refresh hands back a live token. It cannot be what
killed the grant. What killed it is whatever spent that generation before the hub's next attempt,
which came back 401 seventy-one minutes later.

**Seventy-one minutes is the id_token signature from earlier in this section** (bd@ 76, derek@ 74,
mengen.wang@ 73 — there measured from upload, here from the hub's own rotation). And this one is a
**Pro** account, which is one more observation that the mechanism is not plan-bound.

**Corrected rule (2026-09-15).** Two things were wrong with the one above, and both are properties of
the column rather than of the data.

First, `hub_last_refresh_at` does not mean "the hub refreshed at T". It is the blob's `last_refresh`,
which the hub's central refresh writes **and a client's captured refresh also writes** — so it reads
"the grant's last known rotation, by whoever performed it". Second, a timestamp in that column is
itself proof the rotation **succeeded**: only a successful refresh advances it. A successful rotation
hands back a live token, so it cannot be what killed the grant it just renewed.

Put together, the branches are:

| Observation | Reading |
|---|---|
| Rotation inside `[last_healthy, observed]`, and the death's own `central_refresh_verdict` is `rejected` | **External.** The rotation succeeded; something spent that generation before the hub's next attempt, which was then refused. |
| Rotation inside the interval, verdict `not_attempted` | Unresolved — the grant rotated and died with the hub never testing it. |
| Rotation **before** `last_healthy` | **External.** Nothing touched the grant during the window in which it died. |

The two Team deaths that finally arrived both fall in the third row — `derek@` 2026-09-13T07:30 and
`bd@` 2026-09-14T02:49, at 560 and 621 minutes past their last rotation. Neither carries the 71–76
minute signature; across the whole pre-fix log only 5 of the 13 deaths with a usable rotation time sat
inside 90 minutes (median 223). Both predate the handoff change below, so neither tests it.

**The column is codex-only.** `auth_last_refresh` on a claude row mirrors `claudeAiOauth.expiresAt` —
an expiry, in the future — so recording it as a rotation made every claude interval negative. 52 of
the first 77 rows carried such a value; they are now null, which is the truth, and the writer records
the field only for codex.

**First evidence on the deferred-rotation build (2026-09-23), corrected the same day.** Since `367a0a8`
(2026-09-15T09:38Z) the death log holds 19 codex deaths. Login-to-death gaps run from 0.9 h to 197.6 h
with quartiles 3.1 / 10.6 / 16.7 h — too scattered for one fixed server-side lifetime, which would
cluster. `central_refresh_verdict = not_attempted` on nine of them means only that the hub made no
*central* refresh; it does **not** mean the hub left the grant alone (see below). Thirteen of the 19
were first observed by a client's report and six by the hub worker.

The clean single case is `derek@stardust.ai`, and the account has exactly one human holder, on one
machine (`MacBook-Air-10.local`). A blob with `last_refresh` 2026-09-21T14:17:03 was stored at 14:17:04.
For the next 45 hours the entry's `auth_last_refresh` never moved; the first central refresh, at
2026-09-23T11:27, was refused 401 `token_invalidated`.

**What is established about that window:**

- *This machine's Codex did not rotate it.* `~/.codex/logs_2.sqlite`, target
  `codex_login::auth::manager`, logs every refresh at INFO. 09-21T14:00Z–09-23T12:00Z holds 16 lines,
  all `Skipping auth reload due to account id mismatch` — the running app-server is on a different
  account than `auth.json`, so it neither reloads nor rotates this one. A known-active window in the
  same log (09-21T09:00Z–10:30Z) shows six refresh attempts, so the instrument does see them.
  `scripts/codex_local_auth_events.py` reproduces both readings, read-only with tokens masked.
- *It cannot have been a login on this machine either.* `~/.codex/log/codex-login.log` records no
  login between 09-15T07:33Z and 09-23T22:53Z, so the `last_refresh` at 14:17:03 was not minted by
  `codex login` here. What produced it is **not established**, and neither is whether the entry was
  `pending` at that moment: the hub keeps only the current handoff state, not its history.
- *The hub was not idle.* It probed the entry about three times an hour from 15:23Z onward — 66
  minutes after the write, which is the worker's own skip-recently-updated window — through the real
  Codex CLI running against the stored blob (`probe_codex`, `capture_refreshed_auth=True`). That is
  only possible when the entry is **not** pending: all fifteen currently-pending entries show zero worker
  events since their upload. A refresh inside a probe would be written back and advance
  `auth_last_refresh`; it did not move, so none is indicated — but the write-back is stripped from the
  stored report, so this is inference and not a reading.
- *The hub rotates a borrowed grant about hourly when it is not pending.* `derek@` was served 22
  distinct blobs to `yifei@yifei-docker-console` between 09-20T02:37Z and 09-21T14:17Z, one about every
  63 minutes, each `refreshed_current` (`ensureCodexIdTokenFresh` renews the ~1 h id_token by rotating
  the grant). That grant survived more than 21 hours of hub-only hourly rotation. The blob that later
  died then sat **unrotated for 45 hours** — no borrower fetched it after 14:17:04.

Read together, the two spans are the interesting fact: the grant lived while the hub kept spending it
every hour, and died after a long stretch in which nobody did. That is compatible with a
refresh-token **idle expiry** on the provider side, and with nothing else in the data so far. It is a
hypothesis: the scattered short-gap deaths in the log (0.9 h, 1.1 h, 1.2 h, 2.5 h) cannot be idleness,
so at least two mechanisms are at work, and idle expiry would account for the 39–46 h cluster
(`yanqiufu@` 39.3 h, `derek@` 45.2 h, `solutions@` 46.0 h) at best.

Narrower facts, recorded so nobody re-derives them:

- The AT-only placeholder RT (`rt.1.` + 32 × `A`) is refused with **HTTP 400
  `invalid_refresh_token_ciphertext_too_short`**, not the 401 "Your session has ended" the Mac logged at
  09:43 and 09:56 on 09-21. Those attempts carried a real-shaped token of an ended session.
- The upload path is not what blocks a rotated token reaching the hub:
  `codex_rotating_upload_preflight` always allows an upload, and `upsertAuthPoolEntry` accepts a newer
  blob while an entry is `pending`.
- `sync_current_codex_auth_pool` returns `local_auth_is_at_only` before the generation-change branch
  (3,823 guard cycles on this machine); that only ever skips a file holding nothing to upload.
- Being `pending` proves nothing about the refresh token. Entries pending for up to 186 hours read
  healthy because only their access tokens are being exercised; a dead RT surfaces only when the hub
  first tries to spend it after the handoff completes.

**Deliberately no guard change.** Uploading rotated tokens more eagerly fixes a channel the local log
says was never used for this grant. The unresolved question is whether the provider expires an
unused refresh token, and what wrote the 14:17:03 blob.

**The instrument, shipped 2026-09-24.** The first proposal here — record when each RT was last
*exercised* — turned out to be redundant: a successful codex refresh rotates the RT and bumps the blob's
`last_refresh`, so `hub_last_refresh_at` in the death log already *is* the RT's idle age (the
0.9 h–197.6 h spread above is that number). What was actually missing was the provider's reason.
`postRefresh` kept only `refresh http 401`, discarding the error body, so "unused too long"
(`refresh_token_expired`), "someone else spent it" (`refresh_token_reused`) and "the session was ended"
(`refresh_token_invalidated`) were indistinguishable. The code is now read (identifier characters
only), logged with every refresh, stored on each death as `refresh_error_code`, and every server-side
refresh is appended to `auth_pool_refresh_attempts` with the RT's age at the moment it was presented
([SYSTEM_DESIGN §12.1](SYSTEM_DESIGN.md)). Rotations that happen inside the worker's own probe are
surfaced as `usage_summary.codex_probe_refresh`, closing the last place the hub could have spent a grant
without leaving a mark.

What to read when the next death lands: `refresh_token_expired` at a long idle age supports provider-side
idle expiry; `refresh_token_reused` says another holder spent the generation and, since the local log
rules this machine out, points at the hub's own probe or a route that was not instrumented;
`refresh_token_invalidated` says the session itself was ended. Nothing recorded so far distinguishes them,
so treat the idle-expiry reading above as unconfirmed until one of these codes appears.

**First refusal codes (2026-09-24), from the hub itself.** They could not be read from a laptop, and the
reason is worth keeping: Vercel marks `TIGRIS_STORAGE_SECRET_ACCESS_KEY` as a sensitive variable, so
`vercel env pull` returns it as the empty string — the pulled file and the local `.env.local` are
identical and both blank — and every blob read from a laptop fails with "the request signature we
calculated does not match". It is not a stale credential. The worker's GitHub Actions run has the real
secret, so `scripts/refresh_refusal_codes.mjs` runs there through a manual-only workflow.

Three tokens were presented, once each: `jingwei.zou@`, `xingye.li@`, `guojian.liu@`, the August Team
seats. All three answered **HTTP 401 `refresh_token_invalidated`** — not `refresh_token_expired`, not
`refresh_token_reused`. The provider's word for that class is a token that was revoked or whose session
was ended. Read it carefully:

- It is what the provider says 38 days later. A token whose family was revoked after a reuse would
  plausibly answer the same way afterwards, so `invalidated` does not by itself exclude an earlier
  reuse; it excludes the provider calling these tokens *expired*.
- These are not the derek@ case. All three were stored within three hours of each other on 08-17, before
  the deferred-rotation build, while the hub was rotating borrowed grants about hourly — none of them sat
  idle. They say nothing for or against idle expiry of an unused token, and derek@'s own dead token was
  replaced by a re-login before the instrument existed, so that question is still open.
- n = 3, one cohort, one plan.

The script selects tokens with care because "the latest report says refused" is not "the stored token
was refused": `mergeLatestReport` keeps a rejection sticky, so it outlives the token it described.
`hr@` and `projects@` were re-logged-in, uploaded and `pending` beside a report still saying refused;
presenting either would have rotated a live token and discarded the new one. It requires the refusal to postdate the stored blob. (Its first run also used a
`startsWith("rt.1.")` test for the AT-only placeholder — but a real refresh token begins `rt.1.` too, so
it skipped all five and tested nothing; it now uses `isStrippedRefreshToken`.)

The attempt log took its first production rows the same day, from two routes: `fetch_best` recording the
hub's own hourly rotation of a borrowed grant (`mingkaixu115@gmail.com`, three rows, idle 0.0 d each),
and `diagnostic`.

**The measurement that would settle it** is not more of this one. It is a per-death record of
**whether the grant's generation advanced, and who advanced it**:

- generation advanced, and a machine reports holding a real RT on that grant → second custodian, the
  hypothesis above, plan-agnostic;
- generation advanced with no known holder → an unobserved lane;
- **generation never advanced and the credential died anyway** → nobody refreshed it, and that is the
  one signature that would implicate something plan- or workspace-side.

The hub could not tell these apart at all when this section was written, which was the actual gap.
`auth_pool_death_events` ([SYSTEM_DESIGN §12.1](SYSTEM_DESIGN.md)) now records each death and revival
with the hub's own last refresh, the last healthy probe, and the central-refresh verdict beside it —
enough for the first cut (**hub-caused vs external**) and for time-to-repair, which is what removes
the survivorship confound above. It does **not** yet separate a foreign refresh from a foreign
revocation, and that is the one distinction this section's question turns on.

Until the log has depth, read this section's plan table as a description of one snapshot, not as a
finding.

---

## 4. `disabled_refresh_token` mode (centralized refresh + AT-only distribution)

Admin kill-switch flag (dashboard toggle, `ADMIN_EMAIL`-gated). When ON, the hub becomes the **sole
refresher**:

1. **Serve AT-only.** `fetch-best` runs `stripRefreshToken` ([lib/fetch-best.js](lib/fetch-best.js)) before serving:
   the real RT is replaced with a placeholder of the right shape. Borrowers can use the access token but
   cannot rotate the shared RT.
   - **Placeholder RTs:** codex `"rt.1." + "A"*32`; claude `"disabled-by-hub-refresh-token"`.
2. **Reject stripped-RT uploads.** `isStrippedRefreshToken` ([lib/fetch-best.js](lib/fetch-best.js)) detects those
   placeholders; `upsertAuthPoolEntry` rejects any upload carrying one, so a borrower can't overwrite the
   real shared RT with its useless placeholder.
3. **Owner goes AT-only too (Phase-4 strip).** After a client uploads its real RT and the upload response
   says `disabled_refresh_token: true`, the guard overwrites its **own** local RT with the placeholder
   (`strip_local_{codex,claude}_refresh_token`) and marks state `fetched_from_auth_pool`. From then on it
   relies on the hub for fresh ATs and never re-uploads (a stripped blob → `local_auth_is_at_only`).
4. **Hub refreshes centrally** ([§5](#5-hub-central-refresh-the-worker)); clients pull fresh ATs via `refresh_current`.

Default OFF → deploys are inert until an admin flips it.

---

### Access-token-only uploads are supply, not poison (2026-09-05)

The strip-guards (`isStrippedRefreshToken` server-side, `auth_json_is_stripped` client-side) were built
because a placeholder/empty RT once reached the RT field and wiped the real pooled RT. They over-shot:
they refused the whole blob, so a machine holding the only *live* access token of an account whose
pooled RT is dead -- a borrower, or an AT-only owner whose desktop re-minted a fresh 30-day token --
could never get it into the pool, and the account died with a perfectly usable token in circulation.

Now an AT-only claude upload is **merged** (`mergeStrippedAccessToken`, [lib/fetch-best.js](lib/fetch-best.js)):
the pooled blob keeps its RT, owner, and owner's machine verbatim and only takes the access token +
`expiresAt` (and the `auth_last_refresh` mirror, or the freshness gate drops the write) -- and only when
the incoming token outlives the pooled one (`stripped_access_token_not_newer` otherwise; an account with
no pooled entry is still refused with `stripped_refresh_token`) **and the hub does not already know that
token as another account's** (`stripped_access_token_belongs_to_another_account`). That last check is the
lesson of the first hours in production: a machine whose identity record still named a dead account
uploaded the live token it actually ran -- another account's -- and the merge filed that token under the
dead name, which then read as available with someone else's quota. The blob says whose account; the
fingerprint map says whose token; when they disagree the hub wins. An unknown token is accepted, because
borrowers only ever hold pooled (known) tokens -- an unknown one is a fresh mint on the owner's machine. The RT field is never written by this
path, which is the whole of the original guard's intent. Codex is excluded: every codex client refreshes
hourly, so an AT-only codex upload is never fresher than the pool. Client side, the guard now uploads its
AT-only claude credential and pins `state_source` back to `fetched_from_auth_pool` afterwards -- an
AT-only machine is a participant, whatever the upload path would otherwise record.

## 5. Hub central refresh (the worker)

`scripts/probe_auth_pool_worker.mjs`, GitHub Actions cron (~15 min nominal, jittery — sometimes
35 min, occasionally 1–2 h).

- **Unified proactive refresh, T-1h.** `refreshEntryIfNeeded(authJson, entry, source, …)` refreshes any
  entry whose `accessTokenMsUntilExpiry <= REFRESH_THRESHOLD_MS (1 h)`, for **both** claude and codex
  (one threshold, no per-source special-casing). On dead-RT accounts the attempt is correctly rejected
  (harmless); on a live near-expiry account it rotates + writes the new tokens back to the pool.
- **Lazy probe.** Each run skips the cloud probe for an entry that was re-uploaded within
  `PROBE_STALE_MS (1 h)` — **but only when the prior report was healthy** (`status ok`). A
  previously-errored, just-re-uploaded entry (a recovery) is always re-probed promptly so a stale error
  clears. Brand-new entries (no prior report) are always probed for a baseline.
- The **probe** (quota measurement) is per canonical entry; only the **refresh** is selective.

---

### Cadence and retention

One hourly GitHub Actions job runs **8 cycles, 20 min apart** (2h40 of coverage, so dropped cron events
do not open a gap); a cycle probes all ~26 entries in 1-2 minutes. Twenty minutes is the slowest cadence
that still gives the claude T-1h proactive-refresh window three chances -- the previous 12 was never a
freshness choice, only a workaround for unreliable scheduling. `auth_pool_quota_events` is a rolling
record (the dashboard reads 24h; verdicts live in `auth_pool_quota_latest`) and is pruned to **30 days**
by the daily `quota-events-retention` cron.

### Version telemetry and the write-path floor

`client_version` is a string somebody has to remember to bump (nobody did for the identity fix, so
2.1.0 meant nothing). Every heartbeat now also carries `client_sha`, the commit the self-updater
actually applied -- `reporter_probe_heartbeats.client_sha` answers "which code does this machine run".

`MIN_REPORTER_CLIENT_VERSION` **tracks the shipped client exactly** (2.4.0): whatever version a
commit's reporter is, that is what the hub demands, and a test binds the two so the pair moves
together. A client *newer* than the hub is allowed through -- both halves of a release reach
production seconds apart and an exact-match gate would take the fleet down over a race with itself.

The floor is enforced on all three paths, all gated on `PHASE_REPORTER_GATE_AT`:

| Path | Refusal | Why this shape |
|---|---|---|
| `/api/auth/fetch-best` | `reason: reporter_upgrade_required`, no auth served | A stale client must not draw on the pool |
| `/api/auth/quota` | quota numbers ignored, **heartbeat still kept** | The heartbeat is how the machine is seen at all |
| `/api/token-usage` | **HTTP 426**, batch stays pending | Not 400 (client discards) and not 200 (client acknowledges a batch that was never stored) -- both lose real usage over a condition that clears itself on the next run |

Since 2.5.0 the floor also decides whose history can be repaired at all. A machine kept on an older
client is one whose months of wrong numbers nobody can correct, because the raw logs that hold the
truth are on that machine and only its own reporter can apply them
([SYSTEM_DESIGN.md §16.4](SYSTEM_DESIGN.md)).

A refusal nobody acts on repeats every fifteen minutes forever, so the refusal drives the client:
`enforce_hub_upgrade_demand` ([quota_guard.py](skills/quota-reporter/scripts/quota_guard.py)) reads the
reason or the notice off any hub response, runs the self-updater with `force=True` (the recorded sha
claimed the machine was current and the hub has just proved otherwise), and raises a desktop
notification if the update itself fails -- at that point the machine cannot fix itself and the only
person who can is sitting in front of it.

### Whether the updater works is itself telemetry

The self-updater's outcome is persisted (`last_ok`, `last_error`, `last_checked_at` in
`~/.agents/auth/quota-reporter-self-update.json`) and carried on every heartbeat. Before this, the
result was computed before the guard ran and thrown away: a machine whose updater had been failing
for weeks was indistinguishable from one that was simply current, and the field that would have told
them apart lived in the very version it had not taken. `self_update_ok` is deliberately **tri-state**
-- `null` means "too old to say", which is not the same claim as `false`, and collapsing them would
mark every pre-2.4.0 machine as broken and bury the ones that are.

## 6. Failure modes & invariants (and the fixes)

| Failure | Cause | Fix |
|---|---|---|
| **Multi-session replay** | One account had N pool sessions (different RT generations); the worker refreshed >1 in a run → reuse → family revoked | **Single entry per account**: `dedupeEntriesByAccount` (per-run, refresh only the canonical/freshest), `upsertAuthPoolEntry` delete-other-sessions on upload, one-shot `collapseAuthPoolSessions()` |
| **Overlapping-run replay** | Two worker runs (cron + manual dispatch) each snapshot the pool at start and both refresh the same RT → reuse → revoked | GitHub Actions **`concurrency` group** on `probe-auth-pool.yml` (`cancel-in-progress: false`) → runs serialize, next starts on a fresh snapshot |
| **Replacement silently ineffective on macOS** | Claude replacement install wrote `~/.claude/.credentials.json` only; macOS reads keychain-first → write shadowed → "replaced" every cycle | Claude replacement now writes **keychain-first** (file fallback), mirroring the repair path |
| **Replacement STILL silently ineffective** | The keychain-first fix was one layer short: modern Claude Code keeps its OAuth record in the encrypted **token cache**, which `read_claude_oauth_credentials` reads FIRST — so a keychain+file install is shadowed by the cache. The guard wrote the token cache in **zero** places, so every fetched AT was discarded on arrival | `install_claude_credentials` writes the cache, keychain and file, then **reads back** and reports `shadowed_by_<store>` when the install did not take |
| **Uploader left holding a revoked AT** | `/api/auth/upload` refreshes to verify, revoking the uploader's own access token ([§3.5](#35-refreshing-revokes-the-access-tokens-already-issued-measured-2026-08-28)); the response returned metadata only, then the client stripped its RT | Upload returns `refreshed_auth_json` (AT-only); the client installs it **before** the strip |
| **One transient 401 killed a working account** | An AT-only client that got a 401 reported `claude auth invalid (authentication_error)` — hard invalidation. But it holds a placeholder RT, so it can never reach the `transient_error` branch that was supposed to spare it: every 401 looked terminal. Observed 2026-08-28 08:11 — the entry was marked dead and refused to borrowers while the very same token returned 200 on both `/api/oauth/profile` and `/api/oauth/usage` | An AT-only client now reports `claude access token rejected (at-only; hub holds the RT)`, which is **not** a hard-invalidation string. It routes to `refresh_current` — a fresh AT for the same account from the hub, the only party holding a real RT and therefore the only one that can prove death (via `auth_rejected`) |
| **A month-dead credential kept being handed out** | The worker presented `claude-qpt0311@uw.edu`'s pooled RT every ~13 min and was refused every time (`400 auth_rejected`), but a client kept reporting the account `ok` — that machine runs a credential it never re-uploaded, so its health says nothing about the pooled blob. Last-write-wins let the client overwrite the verdict every cycle: pooled AT 726 h expired, entry green, still offered to borrowers. (Separately, `reportAuthRefreshMs` ran `Date.parse` on claude's **ms-epoch** `auth_last_refresh` → `NaN`, so the staleness guard was dead code for every claude report; fixing that alone would have made the masking permanent instead of intermittent) | `reportAuthRefreshMs` accepts both formats; central-refresh rejections are exempt from the staleness guard; and a standing rejection is now lifted **only** by proof about the pooled blob — a verified upload or a successful central refresh — never by a client's own healthy probe |
| **Deferred into an outage** | `refresh_current` declines a *different* account so a healthy machine is never swapped onto a borrowed credential — its comment justifies this with "its AT still has life". Routing a rejected AT-only token into `refresh_current` made that premise false: the hub could not refresh the dead entry in place, the guard declined the borrowed one, and every cycle deferred identically. Measured 2026-08-29: near-expiry fired correctly at T-20 min, nothing refreshed, the token died at 00:19 and the machine sat on a **401 for 80 minutes** before anything escalated — then briefly installed a pool credential that had itself expired 733 h earlier | `current_auth_cannot_wait` breaks the deferral when the token was refused or has under one guard cycle (15 min) of life left. A borrowed credential beats going dark; the churn guard still holds while the token is merely near expiry |
| **A second grant kept re-minting** | The strip filtered on the hub's `client_id`, but the same account carried another OAuth grant (`a473d7bb`, scopes `user:inference user:profile user:sessions:claude_code`) whose refresh token was never touched. Claude.app used it to re-mint a full 30-day credential within minutes of every strip — 9-10 rotations in two hours — and each rotation revoked the access token the hub was serving to borrowers. Restarting the app only cleared the in-memory copy; the other grant on disk brought it straight back | Membership is now the **capability**, not the id: `claude_cache_entry_can_mint_inference` selects the hub's client plus any grant carrying `user:inference`. Measured after the change: **0 re-mints and 0 rotations across 60 samples** spanning a full guard cycle. Grants with no inference scope belong to other desktop features and are deliberately spared |
| **A slow CLI call lost the whole run** | `claude auth status` is slow cold and fast warm — 10.66s then 1.43s then 0.57s, measured back to back — and occasionally exceeds any fixed ceiling; raising the timeout 10s → 30s still lost. `--text` had no timeout handling at all, so it raised out of `probe_claude` as an opaque `claude probe failed`, discarding the answer the first call had already given. Either way the guard reports `probe_unavailable`, makes no rotation decision, and the account's quota shows **stale** on the dashboard | `run_claude_auth_status_command` retries once — the warm path has never been slow — and a `--text` timeout now degrades to the existing `claude auth email unavailable` route instead of exploding |
| **Verifying an upload started the loop it was meant to guard against** | `/api/auth/upload` proved every uploaded credential by refreshing it. That revokes the access tokens already issued for the grant, so each upload killed the uploader's own token; the desktop app re-minted from its session key, the guard uploaded that, and the new refresh token needed verifying — ten rotations a day, each one revoking the pooled token borrowers were holding | Claude uploads are verified by **probing** the access token (`probeClaudeAccessToken`), which consumes nothing. Codex full-RT uploads are stored without any hub refresh and return `local_auth_untouched`, so the local guard strips its disk RT without spending the grant; the hub refreshes a pooled Codex RT only after the AT expired (2026-11-07; the interim `defer_codex_refresh` handoff is removed and the flag is ignored) |
| **A month-dead credential came back as `ok`** | The sticky-rejection rule lived inside one merge branch and read the marker off the PREVIOUS report, so it only held while consecutive reports carried it. One report that neither rejects nor clears — a skipped worker probe, say — erased the evidence, and the next client `ok` sailed past. `claude-qpt0311@uw.edu` returned to `status: ok` on 2026-08-31 with a pooled access token **782 hours expired**, re-entering rotation and resetting its owner's invalidation clock | The verdict is carried at the **outer edge** of `mergeLatestReport`, after whichever branch ran, and the evidence is re-attached each time so the next merge can still see it. Neutral reports can no longer break the chain; only a verified upload or a successful central refresh lifts it |
| **Strip only cosmetic** | The strip rewrote the single highest-scored token-cache entry; sibling entries for the same client id kept real RTs, and a write returning `True` was taken as proof | `strip_claude_token_cache_refresh_tokens` strips **every** hub-client entry; `claude_stores_with_real_refresh_token` read-back gates the `fetched_from_auth_pool` claim and reports `strip_not_sticking` |
| **Healthy account swapped to a borrowed one** | In `refresh_current` mode (healthy, just needs an AT) the hub fell through to a *different* account when it couldn't refresh in place; the guard installed it → churn + "switched to X" toasts | Guard **declines a different-account replacement in `refresh_current` mode** (`kept_current_refresh_deferred`) — only same-account refreshes are accepted; genuinely quota-low/dead accounts still fail over via the `source_needs_replacement` path |
| **Owner dead-locked on a stale copy** | `refresh_current` returned the owner's own stale AT | Server checks `accessTokenMsUntilExpiry > 5 min`; otherwise falls through to a real replacement (for genuinely dead accounts) |

Hard-invalidation error strings (RT-class death; needs owner re-login):
`auth invalidated (token_invalidated)`, `auth failed (401 unauthorized)`,
`claude auth invalid (authentication_error)`, `claude auth email unavailable`,
`refresh_token_rejected`. The set lives in `AUTH_INVALIDATION_ERRORS`
([lib/auth-status.js](lib/auth-status.js)) and `is_hard_invalidated` (guard) and must stay in sync.

**Deliberately NOT in that set:** `claude access token rejected (at-only; hub holds the RT)`. Only a
party holding **the pooled credential** has evidence of RT-class death. Its 401 means "get me a fresh
access token", never "this account is dead" — it routes to `refresh_current` instead. Hard
invalidation from a client is reserved for `auth_rejected`, where a real RT was actually presented and
refused.

The test for that is **provenance, not possession** (`claude_client_owns_the_pooled_credential`):
`state_source == "owner_local"` means this credential is ours and unreplaced, so a rejection here
really is a rejection of what the pool serves. `fetched_from_auth_pool` means we are a participant,
and what we hold may be a token the hub served *or one the desktop app minted for itself from its
session key* — a different grant entirely.

The literal it then compared against, `owner_local`, was never written by any code path (the sync
path writes `uploaded_to_auth_pool` / `unchanged_local_auth` for an accepted own credential), so
`claude_client_owns_the_pooled_credential()` was False on every machine and this rule was inert from the
day it shipped -- an owner whose own credential died could only ever say "I am a participant, hand me a
fresh token". Fixed 2026-09-05: ownership is those two states; `fetched_from_auth_pool`,
`repair_auth_from_auth_pool`, `server_kept_newer_auth` (the pool holds a *newer* credential than ours)
and `free_plan_excluded` are not.

The first version of this rule asked "do I have a real refresh token?" and got the converse wrong:
holding a real RT does not make it the pool's RT, and on claude the app mints its own routinely.
Observed 2026-08-30 18:43 — a participant machine holding an app-minted RT took a 401 and marked the
entry `claude auth invalid (authentication_error)` while the pooled credential was fine (+7.75 h),
refusing borrowers until it self-healed.

Abuse-class errors (a *different* risk unique to shared-AT mode — provider pushback): `429`, `403`,
rate-limit / suspend / ban / abuse. Watched separately (`lib/abuse-errors.js`, `assess_health.mjs` exit 3).

### Access token and refresh token are two facts, not one status (2026-09-05)

`status`/`error` used to conflate them: a rejected central refresh produced a synthetic
`status=error, error=refresh_token_rejected` report and the worker did not even probe the access token,
so an account whose pooled RT had died read as dead while borrowers were still working on its 30-day
access token. Now:

- the worker always probes the access token; a rejected central refresh rides on the report as
  `usage_summary.central_refresh` **evidence**, never as the status
  ([scripts/probe_auth_pool_worker.mjs](scripts/probe_auth_pool_worker.mjs));
- `refreshValidityFromReport` reads that evidence first ([lib/auth-status.js](lib/auth-status.js)), so
  `refresh_validity.status` is the RT verdict and `refresh_validity.deadline` is the AT's expiry — when the
  account really dies;
- `mergeLatestReport` keeps the verdict sticky by carrying the evidence, and lets `status` follow the
  latest probe ([lib/reports.js](lib/reports.js));
- the archive clock (`ineligibleForMs`) and `unavailableReason` require **both** tokens gone — RT
  rejected/invalidated AND access token unusable (refused when used, expired, or with no expiry on
  record) — and the 48h runs from whichever died last;
- `pickBestAuthPoolCandidate` stops disqualifying accounts for a dead RT and instead skips entries whose
  access token has expired ([lib/auth-pool.js](lib/auth-pool.js));
- the invalidation record (owner mail) still follows the RT verdict alone — re-login is the cure and the
  owner should hear about it while the account is still usable.

### The invalidation clock is part of the verdict, not a separate opinion

`first_invalidated_at` (`auth_pool_invalidated_notifications`) is the *only* input to two rules: the
48 h archive threshold and the 24 h owner-notification threshold. It therefore has to be written from
the **merged** verdict, exactly like `status`/`error` — never from the report that happened to arrive
last. Deciding it from the incoming report re-opened the sticky-rejection hole one layer below
`mergeLatestReport`: every unrelated client `ok` DELETED the row and the next rejection recreated it
with a fresh timestamp, so both clocks restarted every few minutes. A credential dead for weeks stayed
permanently "just invalidated" — never archived, owner never mailed. Regression:
[tests/invalidation-clock-db.test.mjs](tests/invalidation-clock-db.test.mjs).

---

## 7. Claude Desktop vs the CLI

**OAuth-only automatic Desktop login was tested on 2026-10-21, version 3.1623.1.** A valid CLI
bearer returned 200 for profile/account and the native API-mode models probe, but the standard
Desktop authorization endpoint returned 403: `This endpoint does not accept OAuth access tokens.`
An installed V2 cache still left the App at its sign-in form. See the
[investigation and limits of this conclusion](docs/claude-desktop-login-investigation.md), including
the distinction between API-mode inference credentials and a standard claude.ai account login.

Claude and Codex have separate CLI and desktop-app lanes. The quota guard manages both CLI/pool lanes
while leaving desktop-app state and unmanaged process lifecycle alone.

| Lane | Carrier | Credential type | Managed by |
|---|---|---|---|
| **Claude CLI / pool** | keychain `Claude Code-credentials` (+ `~/.claude/.credentials.json` fallback) | **OAuth** (accessToken + rotating refreshToken) | terminal CLI **and the quota guard** |
| **Claude Desktop** | claude.ai **session cookie** (`sessionKey`) in `~/Library/Application Support/Claude/Cookies`, encrypted by keychain `Claude Safe Storage` | claude.ai **web session** — **not** OAuth | Claude Desktop only |
| **Codex CLI / pool** | `~/.codex/auth.json` | **OAuth** (access_token + rotating refresh_token) | Codex CLI **and the quota guard** |
| **Codex.app** | `~/Library/Application Support/Codex/{Cookies, Local/Session Storage}`, encrypted by keychain `Codex Safe Storage` | app web session — separate from `auth.json` | `Codex.app` only |

A running desktop app owns its own state. The hub no longer keeps a pending handoff for it: the hub
touches a pooled Codex RT only after its AT expired. The client guard's restart logic (fresh explicit
idle snapshot before a managed restart or exact unmanaged-listener retirement) stays until the separate
client plan ships; active, unknown, stale, or missing activity evidence never authorizes a stop.

**The Desktop *UI cookie* is independent of the CLI OAuth** (verified):
- Moving Desktop's `Local Storage`/leveldb aside and relaunching did **not** log Desktop out → the
  Desktop UI credential is a cookie in `Cookies`, not leveldb. *(leveldb holds only app/UI state.)*
- `claude logout` (CLI) removed the keychain `claudeAiOauth` block + deleted the file, but **Desktop
  stayed logged in** → the CLI OAuth and the Desktop *cookie* don't touch each other.

**The Desktop's real harm to the pool is mundane — it blanks the keychain RT, it does NOT "revoke the OAuth
family".** A Claude Code session spawned by the desktop app carries `CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH=1`
/ `CLAUDE_CODE_OAUTH_SCOPES=user:inference` and runs on a host-injected token. While it's running, the
desktop app **periodically rewrites the CLI keychain credential (`Claude Code-credentials`)
access-token-only — `refreshToken=""`, accessToken present.** It does **not** rotate or revoke the pooled
CLI refresh-token family — verified: the CLI RT refreshes fine from residential, AWS, and Azure with the app
open ([§3](#3-the-refresh-token-rotation-death-spiral)). (Earlier drafts of this doc claimed the
host-auth-refresh "shared and rotated the same family" and killed the pooled copy — that was **wrong**.)

### The bug this caused (fixed `4b9b49f`) — and why a desktop-used account IS poolable now
With the keychain blanked, the guard read `refreshToken=""` and uploaded it. The strip-guards
(`isStrippedRefreshToken` server-side, `auth_json_is_stripped` guard-side) only matched the literal
placeholder `"disabled-by-hub-refresh-token"` — **not empty/absent** — so the empty RT was accepted and
**overwrote the real pooled RT with `""`**, leaving the hub no token to refresh centrally → the account died
`authentication_error` at AT expiry → auto-relogin re-seeded → the desktop blanked it again → endless cycle.
**Fix:** both strip-guards now treat empty/whitespace/absent as "no usable RT" and reject the upload, so a
desktop AT-only write can never reach the pool. Confirmed end-to-end (an empty-RT upload is now
`rejected (stripped_refresh_token)`, the real pooled RT preserved).

**Current rule: a desktop-used claude account IS poolable.** `claude login` (CLI) once to put a real RT in
the keychain; the guard uploads it, the hub refreshes it centrally, and the desktop's subsequent AT-only
blanks are rejected. The earlier "do NOT pool a desktop-used account" rule rested on the wrong
"second refresher" mechanism and is **obsolete**.

> **History (so future readers don't re-derive it the hard way):** `leizhang0121@gmail.com` kept dying
> RT-class, and we chased a string of wrong causes before finding it. Ruled out: multi-session replay
> (fixed by single-entry), overlapping worker runs (concurrency group), leveldb, "repeated re-logins",
> **datacenter-IP binding** (refuted — a valid RT refreshes from residential, AWS, and Azure alike), and
> the **"Desktop host-auth-refresh revokes the OAuth family"** theory (refuted — the CLI RT refreshes fine
> with the app open). Two *real* bugs were behind it: **(A)** the hub dropping its own rotated RT and
> replaying the spent one (`auth_last_refresh` not advancing, [§6](#6-failure-modes--invariants-and-the-fixes), fixed
> `bd96ae0`), and **(B)** the **empty-RT wipe** above — the desktop blanks the keychain RT and the
> strip-guards let the empty value overwrite the real pooled RT (fixed `4b9b49f`). (B) was what kept
> leizhang specifically dying after (A) was fixed. The evidence that cracked it: the pooled blob literally
> had `refreshToken=""` with `isStrippedRefreshToken=false`.

### Who actually holds the credential (the codex `app-server` analogue)

The OAuth token cache lives in **Claude.app's own config** ([§2](#2-claude-auth)), and every Claude Code
session on the machine runs as a child of the Claude.app process:

```
PID 20350  /Applications/Claude.app/Contents/MacOS/Claude       (observed up 1d3h)
   └─ claude --output-format stream-json ...                    (ppid 20350)
```

So Claude.app is the claude-side counterpart of codex's app-server daemon. Codex exposes
`codex app-server daemon restart`, but Desktop-owned app-servers are not necessarily registered with
that daemon. The quota guard therefore treats a changed local Codex RT/AT generation as proof that
the app-server has moved to the new account (client-side only; the hub keeps no handoff state). If the generation did not change, it requires a fresh explicit idle snapshot, then uses the
managed restart or retires only exact unmanaged listener PIDs. Claude still has no equivalent daemon
restart, so its separate idle restart policy remains unchanged.

This matters because a running process keeps its refresh token in memory. A strip rewrites the stores,
not the process — observed: a real RT was back in the cache **10 s** after a verified strip, because the
hub's refresh had revoked the app's access token and its next call hit a 401. The re-mint is
**401-triggered, not timed**: once the upload hands the fresh AT back ([§3.5](#35-refreshing-revokes-the-access-tokens-already-issued-measured-2026-08-28)),
the app never sees the 401 and the machine stays AT-only.

> **Reopened:** [§3](#3-the-refresh-token-rotation-death-spiral) struck out "the Claude Desktop app's
> `host-auth-refresh`" as *not* a death-spiral source. That correction no longer holds: the OAuth token
> cache lives in the desktop app's config and is rewritten while it runs. Whether the writer is the
> desktop app itself or a CLI session it hosts is unresolved — both sit in the same process tree and
> both survive a strip — but "the desktop app is unrelated" is withdrawn.

---

## 8. Quota probing (how each source is measured)

**Claude, cloud worker (2026-09-05):** quota is read from `GET /api/oauth/usage` with the pooled access
token ([lib/claude-usage.js](lib/claude-usage.js)) -- the endpoint Claude Code itself reads, the body the
guard has parsed since it existed (`five_hour` / `seven_day`, `utilization` already a percentage,
`resets_at` ISO). A 401 there is also the one answer that means the token is dead, so it replaces the
separate `/api/oauth/profile` liveness check. The previous source, scraping "Current session: N% used"
out of `claude -p /usage`, was not a contract: CLI 2.1.260 prints a usage-behaviour breakdown with no
window lines on some runs, and 10 of 36 probes of a healthy account came back "no usage windows" and
flipped its row to error. Plan B (driving the interactive UI, `PROBE_CLAUDE_MODE=tui`) is a deliberate
switch, never an automatic fallback -- it costs an inference turn and registers a session against the
pooled account. A throttled or unreachable endpoint yields a soft error with no windows; the merge keeps
the previous reading.

- **Codex** — run `codex exec` against the auth blob and read the latest `token_count` rollout event's
  `rate_limits` (`primary` → 5h, `secondary` → 1week). The worker probe
  (`scripts/probe_codex_auth_blob.py`) sets `capture_refreshed_auth=True` so the CLI **self-refreshes**
  during the probe and the worker captures the before/after diff (`refresh_capture`) and writes the
  refreshed blob back. Probing runs in an isolated `CODEX_HOME` with provider env vars (`OPENAI_API_KEY`,
  `OPENAI_BASE_URL`, …) **blocklisted**, so a stray shell key can't mislabel a different provider's quota.
- **Claude** — windows come from the rate-limit data Claude Code emits **only after the first API
  response in a session**:
  - **Local guard (passive):** reads the statusline snapshot `~/.claude/statusline-rate-limits.json`,
    populated by your normal Claude Code usage via the installed `statusLine` hook; falls back to a live
    `GET https://api.anthropic.com/api/oauth/usage` probe (windows from response **headers**), guarded by
    an 1800s backoff.
  - **Worker (active):** `scripts/probe_claude_auth_blob.py` runs `claude -p /usage` in a temp `HOME`
    built from the blob and parses the plaintext windows it prints (~1.5s, exit 0, **no inference turn
    and no session registered against the pooled account**). The statusline is irrelevant here: the
    worker asks the CLI for the numbers instead of provoking an API response to populate a snapshot.
    - A **rejected access token cannot be seen from that output** — the CLI still exits 0 and prints its
      header, just without the window lines. So the worker calls `probeClaudeAccessToken`
      (`GET /api/oauth/profile`) first and maps a **401** to `claude auth invalid (authentication_error)`;
      only a 401, never a 5xx or a network error, retires a credential.
    - **Plan B** (`--mode tui`, or `PROBE_CLAUDE_MODE=tui`): the original `pexpect` driver that walks the
      interactive `/usage` page and scrapes the statusline snapshot it generates. Kept intact for the day
      `claude -p /usage` changes shape or disappears; it costs one real inference turn per probe and
      registers a session on a runner that is about to be destroyed.
  - `model_context_window` is always `null` for Claude.
- ⚠️ A custom-provider session (`ANTHROPIC_BASE_URL` gateway / host-managed Desktop) emits **no
  subscription `rate_limits`**, so the statusline shows `rate_limits: null` and the guard reports
  `quota_unavailable`. Unknown quota is **not** treated as low (`remaining_percent < 0 → not replaced`).

---

## 9. Key code map

| Concern | Location |
|---|---|
| AT-expiry decode (claude `expiresAt`, codex access_token JWT) | `accessTokenMsUntilExpiry` — [lib/token-refresh.js](lib/token-refresh.js) |
| Provider refresh calls + classification (400/401 = RT dead) | `refreshClaudeToken` / `refreshCodexToken` / `postRefresh` — [lib/token-refresh.js](lib/token-refresh.js) |
| Apply a refresh result back into a blob | `applyRefreshToBlob` — [lib/token-refresh.js](lib/token-refresh.js) |
| Strip / detect placeholder RTs | `stripRefreshToken` / `isStrippedRefreshToken` — [lib/fetch-best.js](lib/fetch-best.js) |
| Strip every local store + read-back | `strip_claude_token_cache_refresh_tokens` / `claude_stores_with_real_refresh_token` — [quota_reporters.py](skills/quota-reporter/scripts/quota_reporters.py) |
| Install a credential into every store + read-back | `install_claude_credentials` — [quota_reporters.py](skills/quota-reporter/scripts/quota_reporters.py) |
| Hand the refreshed AT back to the uploader | `refreshed_auth_json` — [api/auth/upload.js](api/auth/upload.js) / `install_uploaded_claude_refresh` (client) |
| Derive pool identity (account_id, email, digest, expiry) | `deriveAuthPoolEntry` — [lib/auth-pool.js](lib/auth-pool.js) |
| Worker proactive refresh + lazy probe | `refreshEntryIfNeeded` / `probeSkipReason` — [scripts/probe_auth_pool_worker.mjs](scripts/probe_auth_pool_worker.mjs) |
| Single-entry-per-account collapse | `dedupeEntriesByAccount` (worker) + `upsertAuthPoolEntry` / `collapseAuthPoolSessions` — [lib/db.js](lib/db.js) |
| Local read/write of claude creds (keychain-first) | `read_claude_oauth_credentials` / `write_claude_keychain_credentials` — [quota_reporters.py](skills/quota-reporter/scripts/quota_reporters.py) |
| Client rotation/refresh decisions | `maybe_replace_{codex,claude}_auth` / `fetched_auth_near_expiry` — [quota_guard.py](skills/quota-reporter/scripts/quota_guard.py) |
| Phase-4 local strip | `strip_local_{codex,claude}_refresh_token` — [quota_reporters.py](skills/quota-reporter/scripts/quota_reporters.py) |
