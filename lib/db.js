import crypto from "node:crypto";
import { createClient } from "@libsql/client";
import { decryptAuthJson, deriveAuthPoolEntry, encryptAuthJson, normalizeTimestamp, pickBestAuthPoolCandidate, shouldReplaceAuthPoolEntry } from "./auth-pool.js";
import { CODEX_QUOTA_ONLY_PHASE_AT } from "./quota-only-evidence.js";
import { authBlobKey, authBlobStorageConfigured, writeAuthBlob } from "./auth-blob-storage.js";
import { adminEmails, normalizeEmail, signTokenPayload, tokenHash, verifyTokenPayload } from "./company-auth.js";
import { mergeLatestReport, sanitizeReport } from "./reports.js";
import { accessTokenFingerprint, isStrippedRefreshToken, mergeStrippedAccessToken } from "./fetch-best.js";
import { isHardAuthError } from "./auth-status.js";
import { isAuthInvalidationError, refreshValidityFromReport } from "./auth-status.js";
import { MODEL_COST_SQL } from "./premium-ratio.js";
import {
  SCARCITY_BURN_WINDOW_DAYS,
  SCARCITY_HORIZON_DAYS,
  UNLOCK_POINTS_SQL,
  WEEKLY_BURN_SQL,
  fairShareFromState,
  projectScarcity,
  scarcityFromState,
} from "./pool-scarcity.js";
import { PREMIUM_MODEL_IDS } from "./model-tiers.js";
import {
  TOKEN_USAGE_BREAKDOWN_LIMIT,
  TOKEN_USAGE_COUNTERS,
  TOKEN_USAGE_TREND_LIMIT,
} from "./token-usage.js";

const client = createClient({
  url: process.env.TURSO_DATABASE_URL,
  authToken: process.env.TURSO_AUTH_TOKEN,
  fetch: fetchDatabase,
});

export function fetchDatabase(request) {
  // Probes leave the database idle while waiting for a provider. Turso can close that socket;
  // reusing it then fails with UND_ERR_SOCKET. End each HTTP connection after its response rather
  // than retrying a statement whose write may already have reached the database.
  const headers = new Headers(request.headers);
  headers.set("Connection", "close");
  return fetch(request, { headers });
}

let schemaReady;

async function migrateAuthPoolEntriesTableShape() {
  const pkResult = await client.execute(`PRAGMA table_info(auth_pool_entries)`);
  const columns = new Map(pkResult.rows.map((row) => [row.name, row]));
  const pkCols = pkResult.rows
    .filter((row) => row.pk > 0)
    .sort((left, right) => Number(left.pk) - Number(right.pk))
    .map((row) => row.name);

  const encryptedColumnsAreNullable = ["encrypted_auth_json", "iv", "auth_tag"].every(
    (name) => columns.has(name) && Number(columns.get(name).notnull || 0) === 0
  );
  if (
    pkCols.join(", ") === "source, account_id, session_id" &&
    columns.has("auth_blob_key") &&
    encryptedColumnsAreNullable
  ) {
    return;
  }

  await client.batch([
    `ALTER TABLE auth_pool_entries RENAME TO auth_pool_entries_old_pk`,
    `
      CREATE TABLE auth_pool_entries (
        source TEXT NOT NULL,
        account_id TEXT NOT NULL,
        session_id TEXT NOT NULL DEFAULT '',
        email TEXT,
        name TEXT,
        plan_name TEXT,
        auth_last_refresh TEXT,
        auth_expires_at TEXT,
        has_refresh_token INTEGER,
        digest TEXT NOT NULL,
        uploader_email TEXT,
        reporter_name TEXT,
        hostname TEXT,
        checked_out_by TEXT,
        uploaded_at TEXT NOT NULL,
        encrypted_auth_json TEXT,
        iv TEXT,
        auth_tag TEXT,
        auth_blob_key TEXT,
        PRIMARY KEY (source, account_id, session_id)
      )
    `,
    `
      INSERT INTO auth_pool_entries (
        source, account_id, session_id, email, name, plan_name, auth_last_refresh, auth_expires_at, has_refresh_token, digest,
        uploader_email, reporter_name, hostname, checked_out_by, uploaded_at, encrypted_auth_json, iv, auth_tag, auth_blob_key
      )
      SELECT
        source, account_id, COALESCE(session_id, ''), email, name, plan_name, auth_last_refresh, auth_expires_at, has_refresh_token, digest,
        uploader_email, reporter_name, hostname, checked_out_by, uploaded_at, encrypted_auth_json, iv, auth_tag, auth_blob_key
      FROM auth_pool_entries_old_pk
    `,
    `DROP TABLE auth_pool_entries_old_pk`,
  ]);
}

function rowToReport(row) {
  const payload = row.payload_json ? JSON.parse(row.payload_json) : {};
  const capturedAt = (windowName) => payload.windows?.[windowName]?.captured_at || row.reported_at;
  return {
    source: row.source,
    hostname: row.hostname,
    reporter_name: row.reporter_name,
    reported_at: row.reported_at,
    account_id: row.account_id,
    email: row.email,
    name: row.name,
    plan_name: row.plan_name,
    auth_path: row.auth_path,
    auth_last_refresh: row.auth_last_refresh,
    status: row.status,
    error: row.error,
    model_context_window: row.model_context_window,
    usage_summary: payload.usage_summary || null,
    report_origin: payload.report_origin || (payload.usage_summary?.probe_source === "github_actions_worker" ? "worker" : "unknown"),
    windows_stale: Boolean(payload.windows_stale),
    exhausted_until: payload.exhausted_until || null,
    windows: {
      "5h": row.five_h_remaining_percent === null && row.five_h_reset_at === null && row.five_h_used_percent === null
        ? null
        : {
            used_percent: row.five_h_used_percent === null ? null : Number(row.five_h_used_percent),
            remaining_percent: row.five_h_remaining_percent === null ? null : Number(row.five_h_remaining_percent),
            reset_at: row.five_h_reset_at,
            captured_at: capturedAt("5h"),
          },
      "1week": row.one_week_remaining_percent === null && row.one_week_reset_at === null && row.one_week_used_percent === null
        ? null
        : {
            used_percent: row.one_week_used_percent === null ? null : Number(row.one_week_used_percent),
            remaining_percent: row.one_week_remaining_percent === null ? null : Number(row.one_week_remaining_percent),
            reset_at: row.one_week_reset_at,
            captured_at: capturedAt("1week"),
          },
    },
  };
}

function serializeReport(report) {
  const fiveHour = report.windows["5h"];
  const oneWeek = report.windows["1week"];

  return {
    args: [
      report.source,
      report.account_id,
      report.hostname,
      report.reporter_name,
      report.reported_at,
      report.email,
      report.name,
      report.plan_name,
      report.auth_path,
      report.auth_last_refresh,
      report.status,
      report.error,
      report.model_context_window,
      fiveHour?.used_percent ?? null,
      fiveHour?.remaining_percent ?? null,
      fiveHour?.reset_at ?? null,
      oneWeek?.used_percent ?? null,
      oneWeek?.remaining_percent ?? null,
      oneWeek?.reset_at ?? null,
      JSON.stringify(report),
    ],
    eventArgs: [
      crypto.randomUUID(),
      report.source,
      report.hostname,
      report.reporter_name,
      report.reported_at,
      report.account_id,
      report.email,
      report.name,
      report.plan_name,
      report.auth_path,
      report.auth_last_refresh,
      report.status,
      report.error,
      report.model_context_window,
      fiveHour?.used_percent ?? null,
      fiveHour?.remaining_percent ?? null,
      fiveHour?.reset_at ?? null,
      oneWeek?.used_percent ?? null,
      oneWeek?.remaining_percent ?? null,
      oneWeek?.reset_at ?? null,
      JSON.stringify(report),
    ],
  };
}

function canonicalEventTimestamp(value) {
  const timestampMs = Date.parse(String(value));
  if (!Number.isFinite(timestampMs)) throw new TypeError("reported_at must be a valid timestamp");
  return new Date(timestampMs).toISOString();
}

// The invalidation record is the REFRESH token's death certificate: it drives the owner notification
// (re-login is the only cure) and, together with the access token's own expiry, the archive clock.
// It follows the refresh verdict alone -- an account whose RT is dead but whose access token still
// works keeps its record open while its row stays usable.
function refreshTokenRejected(report) {
  return refreshValidityFromReport(report) === "rejected";
}

function insertAuthPoolQuotaEventStatement(report) {
  const { eventArgs } = serializeReport(report);
  eventArgs[4] = canonicalEventTimestamp(report.reported_at);
  return {
    sql: `
      INSERT INTO auth_pool_quota_events (
        id, source, hostname, reporter_name, reported_at, account_id, email, name, plan_name, auth_path,
        auth_last_refresh, status, error, model_context_window,
        five_h_used_percent, five_h_remaining_percent, five_h_reset_at,
        one_week_used_percent, one_week_remaining_percent, one_week_reset_at, payload_json
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    `,
    args: eventArgs,
  };
}

function assignmentKey(primary, secondary) {
  return String(primary || secondary || "").trim();
}

function dashboardRevisionUpdate(updatedAt = new Date().toISOString(), extraWhere = "", args = []) {
  return {
    sql: `UPDATE dashboard_revision
          SET revision = revision + 1, updated_at = ?
          WHERE singleton = 1${extraWhere}`,
    args: [String(updatedAt), ...args],
  };
}

function upsertReporterAssignmentStatement(report) {
  const reporterKey = assignmentKey(report.reporter_name, report.hostname);
  if (!reporterKey) {
    return null;
  }
  return {
    sql: `
      INSERT INTO auth_pool_reporter_assignments (
        source, reporter_key, hostname, reporter_name, reported_at, account_id
      ) VALUES (?, ?, ?, ?, ?, ?)
      ON CONFLICT(source, reporter_key) DO UPDATE SET
        hostname = excluded.hostname,
        reporter_name = excluded.reporter_name,
        reported_at = excluded.reported_at,
        account_id = excluded.account_id
      WHERE excluded.reported_at >= auth_pool_reporter_assignments.reported_at
    `,
    args: [
      report.source,
      reporterKey,
      report.hostname,
      report.reporter_name,
      report.reported_at,
      report.account_id,
    ],
  };
}

export async function upsertAuthPoolQuota(report) {
  await ensureSchema();
  const incoming = sanitizeReport(report);
  const existingResult = await client.execute({
    sql: `
      SELECT
        source,
        hostname,
        reporter_name,
        reported_at,
        account_id,
        email,
        name,
        plan_name,
        auth_path,
        auth_last_refresh,
        status,
        error,
        model_context_window,
        five_h_used_percent,
        five_h_remaining_percent,
        five_h_reset_at,
        one_week_used_percent,
        one_week_remaining_percent,
        one_week_reset_at,
        payload_json
      FROM auth_pool_quota_latest
      WHERE source = ? AND account_id = ?
    `,
    args: [incoming.source, incoming.account_id],
  });
  const previous = existingResult.rows[0] ? rowToReport(existingResult.rows[0]) : null;
  const merged = mergeLatestReport(previous, incoming);
  // Transitions are recorded HERE, not in the worker, because this is the one place all three
  // ingest paths meet -- api/auth/upload.js, lib/quota-ingest.js (client reports) and the worker.
  // Recording it in the worker missed every client-observed transition, and revivals are almost
  // always client-observed: an owner re-onboards and their own machine reports ok. That lost
  // time-to-repair, which is the measurement the table exists for. Measured 2026-09-08: bd@ and
  // derek@ both revived from a client at 02:00Z/02:04Z and left no row.
  //
  // Decided from the MERGED verdict for the same reason the invalidation clock below is: a client's
  // healthy probe does not lift a sticky central-refresh rejection, and the event log must agree
  // with the state it describes.
  await recordAuthPoolDeathTransition(previous, merged);
  const { args } = serializeReport(merged);
  const reporterAssignment = upsertReporterAssignmentStatement(incoming);
  // The invalidation clock follows the MERGED verdict, not the report that just arrived.
  //
  // A central-refresh rejection is sticky by design (mergeLatestReport): a client's own healthy
  // probe says nothing about the pooled credential, so it cannot lift the verdict. Deciding this
  // statement from `incoming` re-opened exactly that hole one layer down — every unrelated "ok"
  // DELETED the invalidation record, and the next rejection recreated it with a fresh timestamp.
  // The 48h archive clock and the 24h owner-notification clock both restarted on every such flip,
  // so a credential that had been dead for weeks stayed "just invalidated" forever and its owner
  // was never told. Measured on claude-qpt0311@uw.edu: record created 21:32, deleted 21:46,
  // recreated minutes later, for ten days.
  const invalidationStatement = refreshTokenRejected(merged)
    ? {
        sql: `
          INSERT INTO auth_pool_invalidated_notifications (
            source, account_id, first_invalidated_at, last_notified_at, last_error
          ) VALUES (?, ?, ?, NULL, ?)
          ON CONFLICT(source, account_id) DO UPDATE SET last_error = excluded.last_error
        `,
        args: [merged.source, merged.account_id, merged.reported_at, merged.error],
      }
    : {
        sql: `DELETE FROM auth_pool_invalidated_notifications WHERE source = ? AND account_id = ?`,
        args: [merged.source, merged.account_id],
      };
  await client.batch([
    insertAuthPoolQuotaEventStatement(incoming),
    ...(reporterAssignment ? [reporterAssignment] : []),
    {
    sql: `
      INSERT INTO auth_pool_quota_latest (
        source, account_id, hostname, reporter_name, reported_at, email, name, plan_name, auth_path,
        auth_last_refresh, status, error, model_context_window,
        five_h_used_percent, five_h_remaining_percent, five_h_reset_at,
        one_week_used_percent, one_week_remaining_percent, one_week_reset_at, payload_json
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
      ON CONFLICT(source, account_id) DO UPDATE SET
        hostname = excluded.hostname,
        reporter_name = excluded.reporter_name,
        reported_at = excluded.reported_at,
        email = excluded.email,
        name = excluded.name,
        plan_name = excluded.plan_name,
        auth_path = excluded.auth_path,
        auth_last_refresh = excluded.auth_last_refresh,
        status = excluded.status,
        error = excluded.error,
        model_context_window = excluded.model_context_window,
        five_h_used_percent = excluded.five_h_used_percent,
        five_h_remaining_percent = excluded.five_h_remaining_percent,
        five_h_reset_at = excluded.five_h_reset_at,
        one_week_used_percent = excluded.one_week_used_percent,
        one_week_remaining_percent = excluded.one_week_remaining_percent,
        one_week_reset_at = excluded.one_week_reset_at,
        payload_json = excluded.payload_json
    `,
    args,
    },
    invalidationStatement,
    dashboardRevisionUpdate(incoming.reported_at),
  ]);
}

export function dbConfigured() {
  return Boolean(process.env.TURSO_DATABASE_URL && process.env.TURSO_AUTH_TOKEN);
}

export async function ensureSchema() {
  if (!schemaReady) {
    // A rejected promise cached here would poison the whole instance: every later call awaits the
    // same failure, so one transient error during startup takes a serverless container out for its
    // entire life while its neighbours serve fine. Clearing the handle on failure makes the next
    // caller retry instead, which matters most for the migrations below -- concurrently warm
    // instances can race each other through a table rebuild, and the loser must be able to recover.
    schemaReady = migrateIfChanged().catch((error) => {
      schemaReady = undefined;
      throw error;
    });
  }
  await schemaReady;
}

// Serverless instances start often, and each one used to send the whole migration -- 67 round trips
// -- before its first query. That was most of this project's Active CPU and got the team paused
// (2026-11-24, SYSTEM_DESIGN §4.1). So a database records which migration code last completed on it,
// and a cold instance asks one question. The fingerprint is taken from the source of the migration
// functions rather than a hand-kept version number, which could be forgotten. Anything the migration
// calls has to be listed here.
function schemaFingerprint() {
  const code = [migrateSchema, migrateAuthPoolEntriesTableShape, detailTableIsKeyedByInstallation, hasColumn, addColumn, dropColumn];
  return crypto.createHash("sha256").update(code.join("\n")).digest("hex");
}

async function migrateIfChanged() {
  const fingerprint = schemaFingerprint();
  const [, stored] = await client.batch([
    `CREATE TABLE IF NOT EXISTS schema_version (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), fingerprint TEXT NOT NULL)`,
    `SELECT fingerprint FROM schema_version WHERE singleton = 1`,
  ]);
  if (stored.rows[0]?.fingerprint === fingerprint) return;
  await migrateSchema();
  await client.execute({
    sql: `
      INSERT INTO schema_version (singleton, fingerprint) VALUES (1, ?)
      ON CONFLICT(singleton) DO UPDATE SET fingerprint = excluded.fingerprint
    `,
    args: [fingerprint],
  });
}

// SQLite has no ADD/DROP COLUMN IF [NOT] EXISTS, so the table is asked first. Any failure of the
// ALTER itself reaches the caller: swallowing it would record a migration that did not happen. Two
// instances migrating at once can both see the column missing; the loser fails that one request and
// finds it done on the next.
async function hasColumn(table, column) {
  const result = await client.execute(`PRAGMA table_info(${table})`);
  return result.rows.some((row) => row.name === column);
}

async function addColumn(table, column, type) {
  if (!(await hasColumn(table, column))) await client.execute(`ALTER TABLE ${table} ADD COLUMN ${column} ${type}`);
}

async function dropColumn(table, column) {
  if (await hasColumn(table, column)) await client.execute(`ALTER TABLE ${table} DROP COLUMN ${column}`);
}

async function detailTableIsKeyedByInstallation() {
  const existing = await client.execute(
    `SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'token_usage_15m'`,
  );
  return String(existing.rows[0]?.sql || "").includes("installation_id");
}

async function migrateSchema() {
  {
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_pool_entries (
          source TEXT NOT NULL,
          account_id TEXT NOT NULL,
          session_id TEXT NOT NULL DEFAULT '',
          email TEXT,
          name TEXT,
          plan_name TEXT,
          auth_last_refresh TEXT,
          auth_expires_at TEXT,
          has_refresh_token INTEGER,
          digest TEXT NOT NULL,
          uploader_email TEXT,
          reporter_name TEXT,
          hostname TEXT,
          checked_out_by TEXT,
          uploaded_at TEXT NOT NULL,
          encrypted_auth_json TEXT,
          iv TEXT,
          auth_tag TEXT,
          auth_blob_key TEXT,
          PRIMARY KEY (source, account_id, session_id)
        )
      `);
      // Migrate existing tables that may not have session_id or checked_out_by
      for (const col of ['session_id', 'checked_out_by', 'auth_expires_at', 'auth_blob_key']) {
        await addColumn("auth_pool_entries", col, "TEXT");
      }
      await addColumn("auth_pool_entries", "has_refresh_token", "INTEGER");
      // Backfill NULL session_id to '' for entries from before the column existed
      await client.execute(`UPDATE auth_pool_entries SET session_id = '' WHERE session_id IS NULL`);
      await migrateAuthPoolEntriesTableShape();
      await dropColumn("auth_pool_entries", "refresh_handoff_state");
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_pool_quota_latest (
          source TEXT NOT NULL,
          account_id TEXT NOT NULL,
          hostname TEXT NOT NULL,
          reporter_name TEXT NOT NULL,
          reported_at TEXT NOT NULL,
          email TEXT,
          name TEXT,
          plan_name TEXT,
          auth_path TEXT,
          auth_last_refresh TEXT,
          status TEXT NOT NULL,
          error TEXT,
          model_context_window INTEGER,
          five_h_used_percent REAL,
          five_h_remaining_percent REAL,
          five_h_reset_at TEXT,
          one_week_used_percent REAL,
          one_week_remaining_percent REAL,
          one_week_reset_at TEXT,
          payload_json TEXT NOT NULL,
          PRIMARY KEY (source, account_id)
        )
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_pool_quota_events (
          id TEXT PRIMARY KEY,
          source TEXT NOT NULL,
          hostname TEXT NOT NULL,
          reporter_name TEXT NOT NULL,
          reported_at TEXT NOT NULL,
          account_id TEXT NOT NULL,
          email TEXT,
          name TEXT,
          plan_name TEXT,
          auth_path TEXT,
          auth_last_refresh TEXT,
          status TEXT NOT NULL,
          error TEXT,
          model_context_window INTEGER,
          five_h_used_percent REAL,
          five_h_remaining_percent REAL,
          five_h_reset_at TEXT,
          one_week_used_percent REAL,
          one_week_remaining_percent REAL,
          one_week_reset_at TEXT,
          payload_json TEXT NOT NULL
        )
      `);
      await client.execute(`
        CREATE INDEX IF NOT EXISTS auth_pool_quota_events_account_reported_at_idx
          ON auth_pool_quota_events (source, account_id, reported_at DESC)
      `);
      await client.execute(`
        CREATE INDEX IF NOT EXISTS auth_pool_quota_events_reported_at_idx
          ON auth_pool_quota_events (reported_at DESC)
      `);
      await client.execute(`
        CREATE INDEX IF NOT EXISTS auth_pool_quota_latest_source_reported_at_idx
          ON auth_pool_quota_latest (source, reported_at DESC)
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS token_usage_batch_receipts (
          hub_user_email TEXT NOT NULL,
          installation_id TEXT NOT NULL,
          batch_id TEXT NOT NULL,
          payload_digest TEXT NOT NULL,
          received_at TEXT NOT NULL,
          applied_at TEXT,
          apply_marker TEXT,
          PRIMARY KEY (hub_user_email, installation_id, batch_id)
        )
      `);
      await client.execute(`
        CREATE INDEX IF NOT EXISTS token_usage_batch_receipts_received_idx
          ON token_usage_batch_receipts (received_at)
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS token_usage_15m (
          hub_user_email TEXT NOT NULL,
          installation_id TEXT NOT NULL,
          provider TEXT NOT NULL,
          model_account_id TEXT NOT NULL,
          model_id TEXT NOT NULL,
          bucket_start TEXT NOT NULL,
          input_tokens INTEGER NOT NULL,
          output_tokens INTEGER NOT NULL,
          cache_read_tokens INTEGER NOT NULL,
          cache_write_tokens INTEGER NOT NULL,
          reasoning_tokens INTEGER NOT NULL,
          total_tokens INTEGER NOT NULL,
          updated_at TEXT NOT NULL,
          PRIMARY KEY (hub_user_email, installation_id, provider, model_account_id, model_id, bucket_start)
        )
      `);
      // installation_id is in the KEY, not merely stored, and that is the whole point: without it
      // every machine reporting under one hub user writes into the same row, so a machine can add
      // to a bucket but can never correct it. That is what made the contaminated history
      // unrepairable from the machines that hold the only copy of the truth -- one machine's number
      // is a floor for a shared bucket, never the whole of it. With the grain at the machine, a
      // reporter can replace its own contribution and leave everyone else's alone.
      //
      // SQLite cannot change a primary key in place, so a database created before this rebuilds
      // once. Pre-existing rows carry installation_id = '' -- reported when machines were not
      // distinguishable, and therefore not attributable to any of them. A repair pass clears those
      // for its user's window along with its own rows, because the blob cannot be split and leaving
      // it would double-count against the attributed rows replacing it.
      if (!(await detailTableIsKeyedByInstallation())) {
        // Written to survive losing the race. Serverless instances warm independently, so two can
        // arrive here together: one drops the table the other is still copying from. Every step
        // tolerates having already been taken, and the whole thing is re-checked at the end -- if
        // somebody else finished it, that is success, not an error to poison the instance with.
        await client.execute(`
          CREATE TABLE IF NOT EXISTS token_usage_15m_rebuilt (
            hub_user_email TEXT NOT NULL,
            installation_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            model_account_id TEXT NOT NULL,
            model_id TEXT NOT NULL,
            bucket_start TEXT NOT NULL,
            input_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL,
            cache_read_tokens INTEGER NOT NULL,
            cache_write_tokens INTEGER NOT NULL,
            reasoning_tokens INTEGER NOT NULL,
            total_tokens INTEGER NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (hub_user_email, installation_id, provider, model_account_id, model_id, bucket_start)
          )
        `);
        try {
          await client.execute(`
            INSERT OR IGNORE INTO token_usage_15m_rebuilt
            SELECT hub_user_email, '', provider, model_account_id, model_id, bucket_start,
                   input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                   reasoning_tokens, total_tokens, updated_at
            FROM token_usage_15m
          `);
          await client.execute(`DROP TABLE IF EXISTS token_usage_15m`);
          await client.execute(`ALTER TABLE token_usage_15m_rebuilt RENAME TO token_usage_15m`);
        } catch (error) {
          // Losing the race looks like a failure from here -- the table we were copying from is
          // gone, or the name we were renaming to is taken -- but the work is done and the data is
          // in place. Only a table that is still not keyed by installation is a real failure.
          if (!(await detailTableIsKeyedByInstallation())) {
            throw error;
          }
        }
      }
      await client.execute(`
        CREATE INDEX IF NOT EXISTS token_usage_15m_time_idx
          ON token_usage_15m (bucket_start, hub_user_email, provider, model_account_id, model_id)
      `);
      // The primary key leads with the user and ends with bucket_start, so a user's window cannot be
      // a range seek on it: the planner reads every row that user ever wrote and filters by time.
      // This pairs the two columns fetchPolicyInputs asks for.
      await client.execute(`
        CREATE INDEX IF NOT EXISTS token_usage_15m_user_time_idx
          ON token_usage_15m (hub_user_email, bucket_start)
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS token_usage_daily (
          hub_user_email TEXT NOT NULL,
          provider TEXT NOT NULL,
          model_account_id TEXT NOT NULL,
          model_id TEXT NOT NULL,
          day_start TEXT NOT NULL,
          input_tokens INTEGER NOT NULL,
          output_tokens INTEGER NOT NULL,
          cache_read_tokens INTEGER NOT NULL,
          cache_write_tokens INTEGER NOT NULL,
          reasoning_tokens INTEGER NOT NULL,
          total_tokens INTEGER NOT NULL,
          updated_at TEXT NOT NULL,
          PRIMARY KEY (hub_user_email, provider, model_account_id, model_id, day_start)
        )
      `);
      await client.execute(`
        CREATE INDEX IF NOT EXISTS token_usage_daily_time_idx
          ON token_usage_daily (day_start, hub_user_email, provider, model_account_id, model_id)
      `);
      // One row per Claude message, keyed on a SHA-256 of the provider's message id -- globally,
      // because a message happened once however many machines hold a copy of it. The Claude desktop
      // app mirrors a remote session into the laptop's transcripts byte for byte, so the laptop and
      // the remote host both report it; only a key on the message itself lets the hub count it
      // once. The row stays with whoever reported it first (installation, account, bucket), and the
      // token_usage_15m Claude rows are sums over this table rather than increments of their own.
      await client.execute(`
        CREATE TABLE IF NOT EXISTS token_usage_claude_messages (
          message_key TEXT PRIMARY KEY,
          hub_user_email TEXT NOT NULL,
          installation_id TEXT NOT NULL,
          model_account_id TEXT NOT NULL,
          model_id TEXT NOT NULL,
          bucket_start TEXT NOT NULL,
          input_tokens INTEGER NOT NULL,
          output_tokens INTEGER NOT NULL,
          cache_read_tokens INTEGER NOT NULL,
          cache_write_tokens INTEGER NOT NULL,
          total_tokens INTEGER NOT NULL,
          updated_at TEXT NOT NULL
        )
      `);
      await client.execute(`
        CREATE INDEX IF NOT EXISTS token_usage_claude_messages_owner_idx
          ON token_usage_claude_messages (hub_user_email, installation_id, model_account_id, model_id, bucket_start)
      `);
      await client.execute(`
        CREATE INDEX IF NOT EXISTS token_usage_claude_messages_time_idx
          ON token_usage_claude_messages (bucket_start)
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS token_usage_reporter_state (
          hub_user_email TEXT PRIMARY KEY,
          last_reported_at TEXT NOT NULL
        )
      `);
      await addColumn("token_usage_reporter_state", "client_version", "TEXT");
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_users (
          email TEXT PRIMARY KEY,
          created_at TEXT NOT NULL,
          last_token_issued_at TEXT NOT NULL
        )
      `);
      // Disabled is a standing, not a deletion: the person's tokens stay in auth_api_tokens, so an
      // admin who disabled the wrong colleague re-enables them and every client works again with no
      // reissue round-trip. Access is cut at the one place every request authenticates.
      await addColumn("auth_users", "disabled_at", "TEXT");
      await addColumn("auth_users", "disabled_by", "TEXT");
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_api_tokens (
          token_hash TEXT PRIMARY KEY,
          email TEXT NOT NULL,
          created_at TEXT NOT NULL,
          last_used_at TEXT NOT NULL
        )
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_pool_fetch_log (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          fetched_at TEXT NOT NULL,
          requester_email TEXT NOT NULL,
          requester_id TEXT,
          source TEXT NOT NULL,
          served_account_id TEXT,
          served_email TEXT,
          served_uploader_email TEXT,
          served_digest TEXT,
          current_account_id TEXT,
          current_five_h_remaining REAL,
          current_one_week_remaining REAL,
          reason TEXT NOT NULL
        )
      `);
      await client.execute(`
        CREATE INDEX IF NOT EXISTS auth_pool_fetch_log_fetched_at_idx
          ON auth_pool_fetch_log (fetched_at DESC)
      `);
      await addColumn("auth_pool_fetch_log", "requester_id", "TEXT");
      await client.execute(`
        CREATE INDEX IF NOT EXISTS auth_pool_entries_source_uploader_idx
          ON auth_pool_entries (source, uploader_email, uploaded_at DESC)
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_pool_requester_assignments (
          source TEXT NOT NULL,
          requester_key TEXT NOT NULL,
          fetched_at TEXT NOT NULL,
          requester_email TEXT NOT NULL,
          requester_id TEXT,
          served_account_id TEXT,
          served_email TEXT,
          served_uploader_email TEXT,
          served_digest TEXT,
          current_account_id TEXT,
          current_five_h_remaining REAL,
          current_one_week_remaining REAL,
          active_account_id TEXT,
          reason TEXT NOT NULL,
          PRIMARY KEY (source, requester_key)
        )
      `);
      await client.execute(`
        CREATE INDEX IF NOT EXISTS auth_pool_requester_assignments_active_idx
          ON auth_pool_requester_assignments (source, fetched_at DESC, active_account_id)
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_pool_reporter_assignments (
          source TEXT NOT NULL,
          reporter_key TEXT NOT NULL,
          hostname TEXT NOT NULL,
          reporter_name TEXT NOT NULL,
          reported_at TEXT NOT NULL,
          account_id TEXT NOT NULL,
          PRIMARY KEY (source, reporter_key)
        )
      `);
      await client.execute(`
        CREATE INDEX IF NOT EXISTS auth_pool_reporter_assignments_active_idx
          ON auth_pool_reporter_assignments (source, reported_at DESC, account_id)
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_pool_user_fetch_stats (
          requester_email TEXT PRIMARY KEY,
          fetch_count INTEGER NOT NULL,
          last_fetched_at TEXT NOT NULL
        )
      `);
      // A cooldown begins on the first refused request, not on the previous successful serve. It is
      // separate state so retries can preserve the original start and a completed serve can clear
      // the cycle without erasing audit history.
      await addColumn("auth_pool_user_fetch_stats", "cooldown_started_at", "TEXT");
      // The version the FETCH request carried, which is what the reporter gate judges. Recording it
      // only from usage batches would leave every non-reporting client invisible -- exactly the
      // population the gate exists for, and the one an uptake check needs to see before it fires.
      await addColumn("auth_pool_user_fetch_stats", "client_version", "TEXT");
      // Separate from the cooldown cycle. The reporting-debt clock must
      // start only when the pool hands over NEW capacity; charging refreshes would run up a debt on
      // an idle user who cannot repay it without working.
      await addColumn("auth_pool_user_fetch_stats", "last_new_account_at", "TEXT");
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_pool_invalidated_notifications (
          source TEXT NOT NULL,
          account_id TEXT NOT NULL,
          first_invalidated_at TEXT NOT NULL,
          last_notified_at TEXT,
          last_error TEXT,
          PRIMARY KEY (source, account_id)
        )
      `);
      // Deaths as events, not as state. The table above holds only the CURRENT invalidation, so an
      // account someone re-onboards disappears from it entirely — which is how a cross-section of the
      // pool came to read "Pro accounts do not die" when the June-era snapshot had Pro dying at 75%
      // against Team's 77% (AUTH_TOKENS §3.7). This one never forgets, and it carries the join the hub
      // could not previously make: whether the hub had itself rotated the grant before the credential
      // died. Never pruned — the longitudinal view is the entire point.
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_pool_death_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          source TEXT NOT NULL,
          account_id TEXT NOT NULL,
          event TEXT NOT NULL,
          observed_at TEXT NOT NULL,
          plan_name TEXT,
          error TEXT,
          hub_last_refresh_at TEXT,
          last_healthy_probe_at TEXT,
          central_refresh_verdict TEXT
        )
      `);
      await client.execute(`
        CREATE INDEX IF NOT EXISTS auth_pool_death_events_account
        ON auth_pool_death_events (source, account_id, id)
      `);
      // Why the provider refused the refresh token, in its own words (refresh_token_expired /
      // _reused / _invalidated), so a death can be told apart as "unused too long" versus "someone
      // else spent it" versus "the session was ended". Added after the table shipped, hence ALTER.
      await addColumn("auth_pool_death_events", "refresh_error_code", "TEXT");
      // One row per refresh that actually reached the provider, from every server-side route
      // (worker, fetch-best, upload). Append-only and never pruned, for the same reason as the death
      // log: the question it answers is longitudinal. rt_age_seconds is how long the RT had been
      // unused when it was presented -- codex only, null elsewhere (see refreshTokenAgeSeconds).
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_pool_refresh_attempts (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          source TEXT NOT NULL,
          account_id TEXT NOT NULL,
          attempted_at TEXT NOT NULL,
          path TEXT,
          ok INTEGER NOT NULL,
          http_status INTEGER,
          provider_error_code TEXT,
          rt_age_seconds INTEGER
        )
      `);
      await client.execute(`
        CREATE INDEX IF NOT EXISTS auth_pool_refresh_attempts_account
        ON auth_pool_refresh_attempts (source, account_id, id)
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS feature_flags (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL,
          updated_at TEXT,
          updated_by TEXT
        )
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_pool_upload_exclusions (
          source TEXT NOT NULL,
          account_id TEXT NOT NULL,
          owner_email TEXT NOT NULL,
          created_at TEXT NOT NULL,
          PRIMARY KEY (source, account_id)
        )
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_pool_owner_only_accounts (
          source TEXT NOT NULL,
          account_id TEXT NOT NULL,
          owner_email TEXT NOT NULL,
          PRIMARY KEY (source, account_id)
        )
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_admins (
          email TEXT PRIMARY KEY,
          role TEXT NOT NULL,
          added_at TEXT,
          added_by TEXT
        )
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS pool_health_snapshots (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          captured_at TEXT NOT NULL,
          source TEXT NOT NULL,
          total INTEGER NOT NULL,
          ok_count INTEGER NOT NULL,
          hard_dead_count INTEGER NOT NULL,
          other_err_count INTEGER NOT NULL,
          central_refresh_attempted INTEGER NOT NULL DEFAULT 0,
          central_refresh_ok INTEGER NOT NULL DEFAULT 0,
          central_refresh_rejected INTEGER NOT NULL DEFAULT 0
        )
      `);
      await addColumn("pool_health_snapshots", "skipped_count", "INTEGER NOT NULL DEFAULT 0");
      await client.execute(`
        CREATE INDEX IF NOT EXISTS idx_pool_health_captured_at
        ON pool_health_snapshots (captured_at DESC)
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS pool_scarcity_state (
          source TEXT PRIMARY KEY,
          computed_at TEXT NOT NULL,
          burn_points_per_day REAL NOT NULL,
          available_points REAL NOT NULL,
          demand_points REAL NOT NULL,
          runway_days REAL,
          horizon_days INTEGER NOT NULL,
          scarce INTEGER NOT NULL
        )
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS reporter_probe_heartbeats (
          source TEXT NOT NULL,
          reporter_key TEXT NOT NULL,
          hostname TEXT,
          reporter_name TEXT,
          hub_user_email TEXT,
          last_run_at TEXT NOT NULL,
          status TEXT NOT NULL,
          error TEXT,
          account_id TEXT,
          client_version TEXT,
          client_sha TEXT,
          self_update_ok INTEGER,
          self_update_checked_at TEXT,
          self_update_error TEXT,
          consecutive_failures INTEGER NOT NULL DEFAULT 0,
          last_ok_at TEXT,
          PRIMARY KEY (source, reporter_key)
        )
      `);
      // ... and databases created before the column existed get it here, AFTER the table is known to
      // exist. client_version is a hand-maintained string nobody bumps reliably; the self-updater's
      // applied SHA is the fact.
      await addColumn("reporter_probe_heartbeats", "client_sha", "TEXT");
      // Whether the self-updater that keeps client_version and client_sha current is working. A
      // machine stuck on an old version and a machine nobody has bumped look identical without
      // these, and the reason it is stuck otherwise stays in a JSON file on that laptop.
      await addColumn("reporter_probe_heartbeats", "self_update_ok", "INTEGER");
      await addColumn("reporter_probe_heartbeats", "self_update_checked_at", "TEXT");
      await addColumn("reporter_probe_heartbeats", "self_update_error", "TEXT");
      // Which codex quota bucket this reporter last read. Readings from any bucket but the plan's
      // are refused before the event log, so this column is the only place a client-side observation
      // of one survives -- and the only way a newly introduced metered id becomes visible.
      await addColumn("reporter_probe_heartbeats", "meter_limit_id", "TEXT");
      // Why a reporter cannot name its own account (client-built, secret-free JSON). Overwritten on
      // every run, so a recovered machine's row clears itself.
      await addColumn("reporter_probe_heartbeats", "diagnostics_json", "TEXT");
      // Why a reporter's scheduler is missing and would not reinstall (client-built JSON). Overwritten
      // on every run like diagnostics_json, so a repaired machine's row clears itself.
      await addColumn("reporter_probe_heartbeats", "scheduler_json", "TEXT");
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_pool_token_fingerprints (
          source TEXT NOT NULL,
          fingerprint TEXT NOT NULL,
          account_id TEXT NOT NULL,
          recorded_at TEXT NOT NULL,
          PRIMARY KEY (source, fingerprint)
        )
      `);
      // A provider consumes an RT on refresh. This table serializes every hub refresh path per
      // credential generation, without storing the RT itself: the HMAC fingerprint is only useful
      // while a short lease is active and cannot be used to reconstruct the credential.
      await client.execute(`
        CREATE TABLE IF NOT EXISTS auth_pool_refresh_leases (
          source TEXT NOT NULL,
          account_id TEXT NOT NULL,
          refresh_token_fingerprint TEXT NOT NULL,
          lease_id TEXT NOT NULL,
          claimed_at TEXT NOT NULL,
          expires_at TEXT NOT NULL,
          PRIMARY KEY (source, account_id)
        )
      `);
      await client.execute(`
        CREATE TABLE IF NOT EXISTS dashboard_revision (
          singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
          revision INTEGER NOT NULL,
          updated_at TEXT NOT NULL
        )
      `);
      await client.execute(`
        INSERT OR IGNORE INTO dashboard_revision (singleton, revision, updated_at)
        VALUES (1, 0, '')
      `);
  }
}

function tokenUsagePayloadDigest({ installationId, batchId, rows, messages }) {
  const canonicalRows = rows
    .map((row) => ({
      bucket_start: row.bucket_start,
      provider: row.provider,
      model_account_id: row.model_account_id,
      model_id: row.model_id,
      input_tokens: row.input_tokens,
      output_tokens: row.output_tokens,
      cache_read_tokens: row.cache_read_tokens,
      cache_write_tokens: row.cache_write_tokens,
      reasoning_tokens: row.reasoning_tokens,
      total_tokens: row.total_tokens,
    }))
    .sort((left, right) => JSON.stringify(left).localeCompare(JSON.stringify(right)));
  const canonicalMessages = messages
    .map((message) => ({
      message_key: message.message_key,
      bucket_start: message.bucket_start,
      model_account_id: message.model_account_id,
      model_id: message.model_id,
      input_tokens: message.input_tokens,
      output_tokens: message.output_tokens,
      cache_read_tokens: message.cache_read_tokens,
      cache_write_tokens: message.cache_write_tokens,
      total_tokens: message.total_tokens,
    }))
    .sort((left, right) => left.message_key.localeCompare(right.message_key));
  return crypto.createHash("sha256").update(JSON.stringify({
    installation_id: installationId,
    batch_id: batchId,
    rows: canonicalRows,
    // Only present when there are messages, so a rows-only batch keeps the digest it always had and
    // a retry that straddles a deploy is still recognised as the same batch.
    ...(canonicalMessages.length ? { messages: canonicalMessages } : {}),
  })).digest("hex");
}

export async function ingestTokenUsageBatch({
  hubUserEmail,
  installationId,
  batchId,
  rows,
  messages = [],
  clientVersion = null,
  receivedAt = new Date().toISOString(),
  replaceFrom = null,
}) {
  await ensureSchema();
  const normalizedEmail = normalizeEmail(hubUserEmail);
  const normalizedInstallationId = String(installationId);
  const normalizedBatchId = String(batchId);
  const normalizedRows = Array.from(rows || []);
  const normalizedMessages = Array.from(messages || []);
  const payloadDigest = tokenUsagePayloadDigest({
    installationId: normalizedInstallationId,
    batchId: normalizedBatchId,
    rows: normalizedRows,
    messages: normalizedMessages,
  });
  const attemptMarker = crypto.randomUUID();
  const identityArgs = [normalizedEmail, normalizedInstallationId, normalizedBatchId];
  const receiptGuardArgs = [...identityArgs, payloadDigest];
  const statements = [{
    sql: `
      INSERT INTO token_usage_batch_receipts (
        hub_user_email, installation_id, batch_id, payload_digest,
        received_at, applied_at, apply_marker
      ) VALUES (?, ?, ?, ?, ?, NULL, NULL)
      ON CONFLICT(hub_user_email, installation_id, batch_id) DO NOTHING
    `,
    args: [...identityArgs, payloadDigest, receivedAt],
  }];

  // A repair batch opens by clearing what it is about to replace, in the same transaction and
  // behind the same receipt guard as the rows themselves -- so a batch that is retried does not
  // clear twice, and a batch that never applies does not clear at all.
  //
  // Two deletes, because there are two kinds of row to displace. This machine's own rows are its
  // to correct. The installation_id = '' rows are what everyone reported before the grain was per
  // machine: an undifferentiated blob that cannot be split, cannot be attributed, and would
  // double-count against the attributed rows arriving now. Clearing them costs the contribution of
  // any machine that never repairs, and that is the price of a number that can be trusted -- the
  // blob is exactly the data we know to be wrong.
  if (replaceFrom) {
    for (const owner of [normalizedInstallationId, ""]) {
      statements.push({
        sql: `
          DELETE FROM token_usage_15m
          WHERE hub_user_email = ? AND installation_id = ? AND bucket_start >= ?
            AND EXISTS (
              SELECT 1 FROM token_usage_batch_receipts
              WHERE hub_user_email = ? AND installation_id = ? AND batch_id = ?
                AND payload_digest = ? AND applied_at IS NULL
            )
        `,
        args: [normalizedEmail, owner, String(replaceFrom), ...receiptGuardArgs],
      });
    }
    // And the Claude messages this machine was first to report in the window: it is about to send
    // them again, and a message still on file would be taken as already counted.
    statements.push({
      sql: `
        DELETE FROM token_usage_claude_messages
        WHERE hub_user_email = ? AND installation_id = ? AND bucket_start >= ?
          AND EXISTS (
            SELECT 1 FROM token_usage_batch_receipts
            WHERE hub_user_email = ? AND installation_id = ? AND batch_id = ?
              AND payload_digest = ? AND applied_at IS NULL
          )
      `,
      args: [normalizedEmail, normalizedInstallationId, String(replaceFrom), ...receiptGuardArgs],
    });
  }

  for (const row of normalizedRows) {
    statements.push({
      sql: `
        INSERT INTO token_usage_15m (
          hub_user_email, installation_id, provider, model_account_id, model_id, bucket_start,
          input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
          reasoning_tokens, total_tokens, updated_at
        )
        SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        WHERE EXISTS (
          SELECT 1 FROM token_usage_batch_receipts
          WHERE hub_user_email = ? AND installation_id = ? AND batch_id = ?
            AND payload_digest = ? AND applied_at IS NULL
        )
        ON CONFLICT(hub_user_email, installation_id, provider, model_account_id, model_id, bucket_start)
        DO UPDATE SET
          input_tokens = token_usage_15m.input_tokens + excluded.input_tokens,
          output_tokens = token_usage_15m.output_tokens + excluded.output_tokens,
          cache_read_tokens = token_usage_15m.cache_read_tokens + excluded.cache_read_tokens,
          cache_write_tokens = token_usage_15m.cache_write_tokens + excluded.cache_write_tokens,
          reasoning_tokens = token_usage_15m.reasoning_tokens + excluded.reasoning_tokens,
          total_tokens = token_usage_15m.total_tokens + excluded.total_tokens,
          updated_at = excluded.updated_at
      `,
      args: [
        normalizedEmail,
        normalizedInstallationId,
        row.provider,
        row.model_account_id,
        row.model_id,
        row.bucket_start,
        row.input_tokens,
        row.output_tokens,
        row.cache_read_tokens,
        row.cache_write_tokens,
        row.reasoning_tokens,
        row.total_tokens,
        receivedAt,
        ...receiptGuardArgs,
      ],
    });
  }

  // A message already on file keeps its owner and takes the larger of each counter: a mirror can
  // lag its original mid-stream, so whichever copy is fuller wins, and only once.
  for (const message of normalizedMessages) {
    statements.push({
      sql: `
        INSERT INTO token_usage_claude_messages (
          message_key, hub_user_email, installation_id, model_account_id, model_id, bucket_start,
          input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, total_tokens, updated_at
        )
        SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        WHERE EXISTS (
          SELECT 1 FROM token_usage_batch_receipts
          WHERE hub_user_email = ? AND installation_id = ? AND batch_id = ?
            AND payload_digest = ? AND applied_at IS NULL
        )
        ON CONFLICT(message_key) DO UPDATE SET
          input_tokens = MAX(token_usage_claude_messages.input_tokens, excluded.input_tokens),
          output_tokens = MAX(token_usage_claude_messages.output_tokens, excluded.output_tokens),
          cache_read_tokens = MAX(token_usage_claude_messages.cache_read_tokens, excluded.cache_read_tokens),
          cache_write_tokens = MAX(token_usage_claude_messages.cache_write_tokens, excluded.cache_write_tokens),
          total_tokens = MAX(token_usage_claude_messages.input_tokens, excluded.input_tokens)
            + MAX(token_usage_claude_messages.output_tokens, excluded.output_tokens),
          updated_at = excluded.updated_at
      `,
      args: [
        message.message_key, normalizedEmail, normalizedInstallationId, message.model_account_id,
        message.model_id, message.bucket_start, message.input_tokens, message.output_tokens,
        message.cache_read_tokens, message.cache_write_tokens, message.total_tokens, receivedAt,
        ...receiptGuardArgs,
      ],
    });
  }
  // Then every Claude row those messages belong to is recomputed from the message table -- the rows
  // of whoever owns each message, which is not necessarily the machine sending this batch. Replace,
  // not add: the message table is the only source for these rows.
  if (normalizedMessages.length) {
    const keys = normalizedMessages.map((message) => message.message_key);
    statements.push({
      sql: `
        INSERT INTO token_usage_15m (
          hub_user_email, installation_id, provider, model_account_id, model_id, bucket_start,
          input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
          reasoning_tokens, total_tokens, updated_at
        )
        SELECT m.hub_user_email, m.installation_id, 'claude', m.model_account_id, m.model_id, m.bucket_start,
               SUM(m.input_tokens), SUM(m.output_tokens), SUM(m.cache_read_tokens), SUM(m.cache_write_tokens),
               0, SUM(m.total_tokens), ?
        FROM token_usage_claude_messages m
        JOIN (
          SELECT DISTINCT hub_user_email, installation_id, model_account_id, model_id, bucket_start
          FROM token_usage_claude_messages
          WHERE message_key IN (${keys.map(() => "?").join(", ")})
        ) touched USING (hub_user_email, installation_id, model_account_id, model_id, bucket_start)
        WHERE EXISTS (
          SELECT 1 FROM token_usage_batch_receipts
          WHERE hub_user_email = ? AND installation_id = ? AND batch_id = ?
            AND payload_digest = ? AND applied_at IS NULL
        )
        GROUP BY m.hub_user_email, m.installation_id, m.model_account_id, m.model_id, m.bucket_start
        ON CONFLICT(hub_user_email, installation_id, provider, model_account_id, model_id, bucket_start)
        DO UPDATE SET
          input_tokens = excluded.input_tokens,
          output_tokens = excluded.output_tokens,
          cache_read_tokens = excluded.cache_read_tokens,
          cache_write_tokens = excluded.cache_write_tokens,
          reasoning_tokens = excluded.reasoning_tokens,
          total_tokens = excluded.total_tokens,
          updated_at = excluded.updated_at
      `,
      args: [receivedAt, ...keys, ...receiptGuardArgs],
    });
  }

  statements.push({
    sql: `
      INSERT INTO token_usage_reporter_state (hub_user_email, last_reported_at, client_version)
      SELECT ?, ?, ?
      WHERE EXISTS (
        SELECT 1 FROM token_usage_batch_receipts
        WHERE hub_user_email = ? AND installation_id = ? AND batch_id = ?
          AND payload_digest = ? AND applied_at IS NULL
      )
      ON CONFLICT(hub_user_email) DO UPDATE SET
        last_reported_at = CASE
          WHEN excluded.last_reported_at > token_usage_reporter_state.last_reported_at
            THEN excluded.last_reported_at
          ELSE token_usage_reporter_state.last_reported_at
        END,
        client_version = COALESCE(excluded.client_version, token_usage_reporter_state.client_version)
    `,
    args: [normalizedEmail, receivedAt, clientVersion ? String(clientVersion) : null, ...receiptGuardArgs],
  });
  statements.push({
    sql: `
      UPDATE token_usage_batch_receipts
      SET applied_at = ?, apply_marker = ?
      WHERE hub_user_email = ? AND installation_id = ? AND batch_id = ?
        AND payload_digest = ? AND applied_at IS NULL
    `,
    args: [receivedAt, attemptMarker, ...receiptGuardArgs],
  });
  statements.push({
    sql: `
      SELECT payload_digest, received_at, applied_at, apply_marker
      FROM token_usage_batch_receipts
      WHERE hub_user_email = ? AND installation_id = ? AND batch_id = ?
    `,
    args: identityArgs,
  });

  const results = await client.batch(statements, "write");
  const receipt = results.at(-1)?.rows?.[0];
  if (!receipt || receipt.payload_digest !== payloadDigest) {
    const error = new Error("token usage batch identity already has another payload");
    error.code = "token_usage_batch_conflict";
    throw error;
  }
  return {
    applied: receipt.apply_marker === attemptMarker,
    received_at: receipt.received_at,
    applied_at: receipt.applied_at,
  };
}

function numericTokenUsageRow(row, extraKeys = []) {
  const normalized = {};
  for (const key of extraKeys) normalized[key] = row[key] ?? null;
  for (const counter of TOKEN_USAGE_COUNTERS) normalized[counter] = Number(row[counter] || 0);
  // Money, not a counter: a fraction of a dollar, and the only figure on the page that is
  // comparable across providers and models. It is priced in SQL by the same MODEL_COST_SQL the
  // fetch gate spends -- see queryTokenUsage -- so what a reader sees is what the gate acted on.
  normalized.cost_usd = Number(row.cost_usd || 0);
  return normalized;
}

// How wide a range each bucket can cover before its own row count becomes the problem. A quarter
// hour over two days is 192 buckets; an hour over two weeks is 336; a day over the full 90-day
// detail window is 90. Multiply by the number of series on the chart and every case stays inside
// the trend budget for any group count anyone actually runs.
const TREND_GRANULARITY_LIMITS = [
  ["15m", 2 * 24 * 60 * 60 * 1000],
  ["hour", 21 * 24 * 60 * 60 * 1000],
];

export function trendGranularityFor({ start, end, granularity }) {
  const span = Date.parse(end) - Date.parse(start);
  if (!Number.isFinite(span)) return granularity;
  const cap = TREND_GRANULARITY_LIMITS.find(([unit]) => unit === granularity)?.[1];
  // Only ever coarsens. Asking for days over an hour-wide range is a strange request but an
  // answerable one, and quietly making it finer would be answering a different question.
  return cap === undefined || span <= cap
    ? granularity
    : (granularity === "15m" && span <= TREND_GRANULARITY_LIMITS[1][1] ? "hour" : "day");
}

export async function queryTokenUsage({
  start,
  end,
  granularity,
  groupBy,
  metric,
  hubUsers = [],
  providers = [],
  modelAccounts = [],
  models = [],
}) {
  // The trend is capped at TOKEN_USAGE_TREND_LIMIT rows, and a row is one bucket per series -- so
  // a range wide enough at a fine bucket used to be refused outright with "narrow the time range".
  // Refusing to draw is the worst answer available: the question ("what did the last month look
  // like?") is a perfectly good one, and it is the BUCKET that has to give, not the range. So the
  // trend coarsens itself to fit and the response says which bucket it actually used. Totals and
  // the breakdown are unaffected -- they never had a per-bucket row to blow the budget with.
  const trendGranularity = trendGranularityFor({ start, end, granularity });
  const bucketExpression = {
    "15m": "bucket_start",
    hour: "substr(bucket_start, 1, 13) || ':00:00.000Z'",
    day: "substr(bucket_start, 1, 10) || 'T00:00:00.000Z'",
  }[trendGranularity];
  const groupColumn = {
    hub_user: "hub_user_email",
    provider: "provider",
    model_account: "model_account_id",
    model: "model_id",
  }[groupBy];
  if (!bucketExpression || !groupColumn || !metric) {
    throw new TypeError("token usage query must be validated before database access");
  }

  const filterDefinitions = [
    ["hub_user_email", hubUsers],
    ["provider", providers],
    ["model_account_id", modelAccounts],
    ["model_id", models],
  ];
  const buildRange = (timeColumn) => {
    const clauses = [`${timeColumn} >= ?`, `${timeColumn} < ?`];
    const args = [start, end];
    for (const [column, values] of filterDefinitions) {
      if (!values.length) continue;
      clauses.push(`${column} IN (${values.map(() => "?").join(", ")})`);
      args.push(...values);
    }
    return { clauses: clauses.join(" AND "), args };
  };
  const detailRange = buildRange("bucket_start");
  const selectedColumns = `
    hub_user_email, provider, model_account_id, model_id, bucket_start,
    input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
    reasoning_tokens, total_tokens
  `;
  let usageSource;
  let usageArgs;
  if (granularity === "day") {
    const dailyRange = buildRange("day_start");
    usageSource = `
      SELECT
        hub_user_email, provider, model_account_id, model_id, day_start AS bucket_start,
        input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
        reasoning_tokens, total_tokens
      FROM token_usage_daily
      WHERE ${dailyRange.clauses}
      UNION ALL
      SELECT ${selectedColumns}
      FROM token_usage_15m
      WHERE ${detailRange.clauses}
    `;
    usageArgs = [...dailyRange.args, ...detailRange.args];
  } else {
    usageSource = `
      SELECT ${selectedColumns}
      FROM token_usage_15m
      WHERE ${detailRange.clauses}
    `;
    usageArgs = detailRange.args;
  }
  const counterSums = TOKEN_USAGE_COUNTERS
    .map((counter) => `COALESCE(SUM(${counter}), 0) AS ${counter}`)
    .join(",\n");
  // The same expression the demand-share gate sums (fetchPolicyInputs). Tokens alone cannot answer
  // "what did this cost the pool": an hour of cache replay on Luna and an hour of Opus output are
  // three orders of magnitude apart, and a model nobody pays for -- an own-key DeepSeek, a
  // self-hosted Qwen -- prices at zero here exactly as it does in the gate. Sharing one expression
  // is what stops the page and the gate from reporting two different shares of the same week.
  const costSum = `COALESCE(SUM(${MODEL_COST_SQL}), 0) AS cost_usd`;

  const results = await client.batch([{
    sql: `
      WITH usage AS (${usageSource})
      SELECT ${counterSums}, ${costSum}
      FROM usage
    `,
    args: usageArgs,
  }, {
    sql: `
      WITH usage AS (${usageSource})
      SELECT
        ${bucketExpression} AS bucket_start,
        ${groupColumn} AS group_value,
        ${counterSums},
        ${costSum}
      FROM usage
      GROUP BY 1, 2
      ORDER BY 1 ASC, 2 ASC
      LIMIT ?
    `,
    args: [...usageArgs, TOKEN_USAGE_TREND_LIMIT + 1],
  }, {
    sql: `
      WITH usage AS (${usageSource})
      SELECT
        hub_user_email, provider, model_account_id, model_id,
        ${counterSums},
        ${costSum}
      FROM usage
      GROUP BY hub_user_email, provider, model_account_id, model_id
      ORDER BY total_tokens DESC, hub_user_email ASC, provider ASC, model_account_id ASC, model_id ASC
      LIMIT ?
    `,
    args: [...usageArgs, TOKEN_USAGE_BREAKDOWN_LIMIT + 1],
  }, {
    sql: `
      SELECT users.email AS hub_user_email, state.last_reported_at
      FROM auth_users AS users
      LEFT JOIN token_usage_reporter_state AS state
        ON state.hub_user_email = users.email
      ORDER BY users.email ASC
    `,
    args: [],
  }], "read");

  const trendRows = results[1].rows;
  const breakdownRows = results[2].rows;
  if (trendRows.length > TOKEN_USAGE_TREND_LIMIT || breakdownRows.length > TOKEN_USAGE_BREAKDOWN_LIMIT) {
    const error = new Error("token usage query result is too broad");
    error.code = "query_too_broad";
    throw error;
  }
  return {
    totals: numericTokenUsageRow(results[0].rows[0] || {}),
    // Named so the page can say what it is drawing. A chart at a bucket the reader did not choose
    // and is not told about is a chart that quietly lies about its own resolution.
    trend_granularity: trendGranularity,
    trend: trendRows.map((row) => numericTokenUsageRow(row, ["bucket_start", "group_value"])),
    breakdown: breakdownRows.map((row) => numericTokenUsageRow(row, [
      "hub_user_email",
      "provider",
      "model_account_id",
      "model_id",
    ])),
    reporters: results[3].rows.map((row) => ({
      hub_user_email: row.hub_user_email,
      last_reported_at: row.last_reported_at || null,
    })),
  };
}

export async function compactTokenUsage({
  before,
  maxDays = 7,
  receiptBefore = before,
}) {
  await ensureSchema();
  const boundedMaxDays = Math.max(1, Math.min(Number(maxDays) || 7, 7));
  const selected = await client.execute({
    sql: `
      SELECT DISTINCT substr(bucket_start, 1, 10) AS day
      FROM token_usage_15m
      WHERE bucket_start < ?
      ORDER BY day ASC
      LIMIT ?
    `,
    args: [before, boundedMaxDays],
  });
  const days = selected.rows.map((row) => String(row.day));
  let detailRowsRemoved = 0;
  let dailyRowsAffected = 0;

  for (const day of days) {
    const dayStart = `${day}T00:00:00.000Z`;
    const dayEnd = new Date(new Date(dayStart).getTime() + 24 * 60 * 60 * 1000).toISOString();
    const updatedAt = new Date().toISOString();
    const results = await client.batch([{
      sql: `
        INSERT INTO token_usage_daily (
          hub_user_email, provider, model_account_id, model_id, day_start,
          input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
          reasoning_tokens, total_tokens, updated_at
        )
        SELECT
          hub_user_email, provider, model_account_id, model_id,
          substr(bucket_start, 1, 10) || 'T00:00:00.000Z',
          SUM(input_tokens), SUM(output_tokens), SUM(cache_read_tokens), SUM(cache_write_tokens),
          SUM(reasoning_tokens), SUM(total_tokens), ?
        FROM token_usage_15m
        WHERE bucket_start >= ? AND bucket_start < ? AND bucket_start < ?
        GROUP BY hub_user_email, provider, model_account_id, model_id, substr(bucket_start, 1, 10)
        ON CONFLICT(hub_user_email, provider, model_account_id, model_id, day_start)
        DO UPDATE SET
          input_tokens = token_usage_daily.input_tokens + excluded.input_tokens,
          output_tokens = token_usage_daily.output_tokens + excluded.output_tokens,
          cache_read_tokens = token_usage_daily.cache_read_tokens + excluded.cache_read_tokens,
          cache_write_tokens = token_usage_daily.cache_write_tokens + excluded.cache_write_tokens,
          reasoning_tokens = token_usage_daily.reasoning_tokens + excluded.reasoning_tokens,
          total_tokens = token_usage_daily.total_tokens + excluded.total_tokens,
          updated_at = excluded.updated_at
      `,
      args: [updatedAt, dayStart, dayEnd, before],
    }, {
      sql: `
        DELETE FROM token_usage_15m
        WHERE bucket_start >= ? AND bucket_start < ? AND bucket_start < ?
      `,
      args: [dayStart, dayEnd, before],
    }, {
      // Past the detail window a message can no longer be re-reported (the ingest window is the
      // same 90 days), so its record has nothing left to deduplicate against.
      sql: `
        DELETE FROM token_usage_claude_messages
        WHERE bucket_start >= ? AND bucket_start < ? AND bucket_start < ?
      `,
      args: [dayStart, dayEnd, before],
    }], "write");
    dailyRowsAffected += Number(results[0].rowsAffected || 0);
    detailRowsRemoved += Number(results[1].rowsAffected || 0);
  }

  const receiptResult = await client.execute({
    sql: `
      DELETE FROM token_usage_batch_receipts
      WHERE rowid IN (
        SELECT rowid FROM token_usage_batch_receipts
        WHERE received_at < ?
        ORDER BY received_at ASC
        LIMIT 1000
      )
    `,
    args: [receiptBefore],
  });
  return {
    days,
    detail_rows_removed: detailRowsRemoved,
    daily_rows_affected: dailyRowsAffected,
    receipts_removed: Number(receiptResult.rowsAffected || 0),
  };
}

export async function dashboardRevision() {
  await ensureSchema();
  const result = await client.execute({
    sql: "SELECT revision, updated_at FROM dashboard_revision WHERE singleton = 1",
    args: [],
  });
  return {
    revision: Number(result.rows[0]?.revision || 0),
    updated_at: result.rows[0]?.updated_at || null,
  };
}

export async function bumpDashboardRevision(updatedAt = new Date().toISOString()) {
  await ensureSchema();
  await client.execute(dashboardRevisionUpdate(updatedAt));
  return dashboardRevision();
}

// Accounts whose owner has chosen that nothing about them reaches the hub: credential, quota,
// heartbeat identity, token usage. The owner still borrows from the pool like anyone else.
// Keyed by account, not by uploader, because the same person may hold the account on several
// machines and each machine must reach the same decision.
export async function uploadExcludedAccountIds(source) {
  await ensureSchema();
  const result = await client.execute({
    sql: `SELECT account_id FROM auth_pool_upload_exclusions WHERE source = ?`,
    args: [String(source)],
  });
  return new Set(result.rows.map((row) => String(row.account_id)));
}

// What a client may learn: its own user's exclusions only. The list holds personal mailboxes, and
// every member holds a token that can ask for it.
export async function uploadExclusionsOwnedBy(ownerEmail) {
  await ensureSchema();
  const result = await client.execute({
    sql: `SELECT source, account_id FROM auth_pool_upload_exclusions WHERE owner_email = ? ORDER BY source, account_id`,
    args: [normalizeEmail(ownerEmail)],
  });
  return result.rows.map((row) => ({ source: String(row.source), account_id: String(row.account_id) }));
}

export async function ownerOnlyAccountsOwnedBy(ownerEmail) {
  await ensureSchema();
  const result = await client.execute({
    sql: `SELECT source, account_id FROM auth_pool_owner_only_accounts WHERE owner_email = ? ORDER BY source, account_id`,
    args: [normalizeEmail(ownerEmail)],
  });
  return result.rows.map(({ source, account_id }) => ({ source, account_id }));
}

export async function canUseAuthPoolAccount(source, accountId, requesterEmail) {
  await ensureSchema();
  const result = await client.execute({
    sql: `SELECT 1 FROM auth_pool_owner_only_accounts
          WHERE source = ? AND account_id = ? AND owner_email != ?`,
    args: [source, accountId, normalizeEmail(requesterEmail)],
  });
  return result.rows.length === 0;
}

export async function getFeatureFlag(key, fallback = false) {
  await ensureSchema();
  const result = await client.execute({
    sql: `SELECT value FROM feature_flags WHERE key = ?`,
    args: [String(key)],
  });
  const row = result.rows[0];
  if (!row) {
    return fallback;
  }
  return row.value === "true" || row.value === "1";
}

export async function setFeatureFlag(key, value, updatedBy = null) {
  await ensureSchema();
  const normalizedKey = String(key);
  const normalizedValue = value ? "true" : "false";
  const updatedAt = new Date().toISOString();
  await client.batch([{
    sql: `
      INSERT INTO feature_flags (key, value, updated_at, updated_by)
      VALUES (?, ?, ?, ?)
      ON CONFLICT(key) DO UPDATE SET
        value = excluded.value,
        updated_at = excluded.updated_at,
        updated_by = excluded.updated_by
      WHERE feature_flags.value IS NOT excluded.value
    `,
    args: [normalizedKey, normalizedValue, updatedAt, updatedBy],
  }, dashboardRevisionUpdate(updatedAt, " AND changes() > 0")]);
  return { key: normalizedKey, value: Boolean(value) };
}

// Admins are configuration, not deployment: they live in auth_admins so the dashboard can show
// the list and the owner can change it without a redeploy. Exactly one row carries role 'owner' —
// the person who set the service up — and ownership never moves through this API.
//
// Seeding runs once, on the first read of an empty table. ADMIN_EMAIL (the pre-database
// mechanism) wins so a live deployment keeps its admins, with the first listed becoming owner;
// without it, the earliest-created auth user — the first person to set the service up — becomes
// owner. A brand-new database with no users yet simply stays empty until one exists.
async function seedAdminsIfEmpty() {
  const existing = await client.execute(`SELECT COUNT(*) AS n FROM auth_admins`);
  if (Number(existing.rows[0]?.n || 0) > 0) return;
  let seeds = adminEmails().map((email, index) => ({ email, role: index === 0 ? "owner" : "admin" }));
  if (!seeds.length) {
    const first = await client.execute(`SELECT email FROM auth_users ORDER BY created_at ASC, email ASC LIMIT 1`);
    if (!first.rows[0]) return;
    seeds = [{ email: normalizeEmail(first.rows[0].email), role: "owner" }];
  }
  const seededAt = new Date().toISOString();
  await client.batch(seeds.map((seed) => ({
    sql: `INSERT INTO auth_admins (email, role, added_at, added_by) VALUES (?, ?, ?, 'seed') ON CONFLICT(email) DO NOTHING`,
    args: [seed.email, seed.role, seededAt],
  })));
}

export async function listAdmins() {
  await ensureSchema();
  await seedAdminsIfEmpty();
  const result = await client.execute(`
    SELECT email, role, added_at, added_by FROM auth_admins
    ORDER BY CASE role WHEN 'owner' THEN 0 ELSE 1 END, added_at ASC, email ASC
  `);
  return result.rows.map((row) => ({
    email: row.email,
    role: row.role,
    added_at: row.added_at,
    added_by: row.added_by,
  }));
}

export async function adminRole(email) {
  await ensureSchema();
  await seedAdminsIfEmpty();
  const result = await client.execute({
    sql: `SELECT role FROM auth_admins WHERE email = ?`,
    args: [normalizeEmail(email)],
  });
  return result.rows[0] ? String(result.rows[0].role) : null;
}

export async function addAdmin({ email, addedBy = null }) {
  await ensureSchema();
  const addedAt = new Date().toISOString();
  await client.batch([{
    sql: `INSERT INTO auth_admins (email, role, added_at, added_by) VALUES (?, 'admin', ?, ?) ON CONFLICT(email) DO NOTHING`,
    args: [normalizeEmail(email), addedAt, addedBy],
  }, dashboardRevisionUpdate(addedAt, " AND changes() > 0")]);
}

export async function removeAdmin(email) {
  await ensureSchema();
  // role guard in SQL: the owner row is not removable, whatever the caller believed it was.
  await client.batch([{
    sql: `DELETE FROM auth_admins WHERE email = ? AND role != 'owner'`,
    args: [normalizeEmail(email)],
  }, dashboardRevisionUpdate(new Date().toISOString(), " AND changes() > 0")]);
}

export async function allFeatureFlags() {
  await ensureSchema();
  const result = await client.execute(`SELECT key, value, updated_at, updated_by FROM feature_flags`);
  const flags = {};
  for (const row of result.rows) {
    flags[row.key] = row.value === "true" || row.value === "1";
  }
  return flags;
}

export async function recordPoolHealthSnapshot(snapshot) {
  await ensureSchema();
  const capturedAt = snapshot.captured_at || new Date().toISOString();
  await client.batch([{
    sql: `
      INSERT INTO pool_health_snapshots (
        captured_at, source, total, ok_count, hard_dead_count, other_err_count, skipped_count,
        central_refresh_attempted, central_refresh_ok, central_refresh_rejected
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    `,
    args: [
      capturedAt,
      String(snapshot.source),
      Number(snapshot.total || 0),
      Number(snapshot.ok_count || 0),
      Number(snapshot.hard_dead_count || 0),
      Number(snapshot.other_err_count || 0),
      Number(snapshot.skipped_count || 0),
      Number(snapshot.central_refresh_attempted || 0),
      Number(snapshot.central_refresh_ok || 0),
      Number(snapshot.central_refresh_rejected || 0),
    ],
  }, dashboardRevisionUpdate(capturedAt)]);
}

export async function poolHealthSnapshots({ limit = 96 } = {}) {
  await ensureSchema();
  const result = await client.execute({
    sql: `
      SELECT captured_at, source, total, ok_count, hard_dead_count, other_err_count, skipped_count,
             central_refresh_attempted, central_refresh_ok, central_refresh_rejected
      FROM pool_health_snapshots
      ORDER BY captured_at DESC
      LIMIT ?
    `,
    args: [Number(limit)],
  });
  return result.rows
    .map((row) => ({
      captured_at: row.captured_at,
      source: row.source,
      total: Number(row.total),
      ok_count: Number(row.ok_count),
      hard_dead_count: Number(row.hard_dead_count),
      other_err_count: Number(row.other_err_count),
      skipped_count: Number(row.skipped_count),
      central_refresh_attempted: Number(row.central_refresh_attempted),
      central_refresh_ok: Number(row.central_refresh_ok),
      central_refresh_rejected: Number(row.central_refresh_rejected),
    }))
    .reverse();
}

// How long a machine may stay silent before its row is forgotten. Long enough that a laptop left in a
// drawer over a holiday still shows as silent when it wakes; short enough that rows abandoned by a
// hostname change stop describing a fault that was fixed days ago.
const HEARTBEAT_RETENTION_MS = 14 * 24 * 60 * 60 * 1000;

// A machine is its installation id when it sent one, scoped to the user so nobody can write another
// user's row by presenting their id. Older clients send none and keep the user@hostname key they
// always had, which changes whenever their network does.
function heartbeatReporterKey(heartbeat) {
  const installationId = String(heartbeat.reporter_id || "").trim();
  if (installationId && heartbeat.hub_user_email) {
    return `${heartbeat.hub_user_email}#${installationId}`;
  }
  return assignmentKey(heartbeat.reporter_name, heartbeat.hostname);
}

// One row per (source, reporter) recording the outcome of that machine's last guard run. Written on
// EVERY run, including the runs whose quota payload is unreportable -- that is the entire point: it
// is what separates "machine is offline" from "guard is running but the probe keeps failing".
export async function upsertReporterProbeHeartbeat(heartbeat) {
  await ensureSchema();
  const source = String(heartbeat.source);
  const reporterKey = heartbeatReporterKey(heartbeat);
  if (!reporterKey) {
    return { ok: false, reason: "missing_reporter_key" };
  }
  const lastRunAt = heartbeat.last_run_at || new Date().toISOString();
  const failed = heartbeat.status === "error";
  // Only a change the dashboard actually renders bumps the revision. Every reporter heartbeats every
  // 15 minutes; bumping on each one would force every open dashboard to refetch for a row whose
  // visible state did not move. Transitions (ok -> error, account switch, first-ever heartbeat) do
  // bump, so a machine that starts failing shows up without waiting for anything else to change.
  const revisionGuard = dashboardRevisionUpdate(
    lastRunAt,
    ` AND (
        EXISTS (
          SELECT 1 FROM reporter_probe_heartbeats
          WHERE source = ? AND reporter_key = ?
            AND (status IS NOT ? OR account_id IS NOT ?)
        )
        OR NOT EXISTS (
          SELECT 1 FROM reporter_probe_heartbeats WHERE source = ? AND reporter_key = ?
        )
      )`,
    [source, reporterKey, String(heartbeat.status), heartbeat.account_id || null, source, reporterKey],
  );
  const retentionCutoff = new Date(Date.parse(lastRunAt) - HEARTBEAT_RETENTION_MS).toISOString();
  await client.batch([revisionGuard, {
    sql: `DELETE FROM reporter_probe_heartbeats WHERE last_run_at < ?`,
    args: [retentionCutoff],
  }, {
    sql: `
      INSERT INTO reporter_probe_heartbeats (
        source, reporter_key, hostname, reporter_name, hub_user_email, last_run_at,
        status, error, account_id, client_version, client_sha,
        self_update_ok, self_update_checked_at, self_update_error, meter_limit_id, diagnostics_json,
        scheduler_json, consecutive_failures, last_ok_at
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
      ON CONFLICT(source, reporter_key) DO UPDATE SET
        hostname = excluded.hostname,
        reporter_name = excluded.reporter_name,
        hub_user_email = excluded.hub_user_email,
        last_run_at = excluded.last_run_at,
        status = excluded.status,
        error = excluded.error,
        account_id = excluded.account_id,
        client_version = excluded.client_version,
        client_sha = excluded.client_sha,
        self_update_ok = excluded.self_update_ok,
        self_update_checked_at = excluded.self_update_checked_at,
        self_update_error = excluded.self_update_error,
        meter_limit_id = excluded.meter_limit_id,
        diagnostics_json = excluded.diagnostics_json,
        scheduler_json = excluded.scheduler_json,
        consecutive_failures = CASE
          WHEN excluded.status = 'error' THEN reporter_probe_heartbeats.consecutive_failures + 1
          ELSE 0
        END,
        last_ok_at = CASE
          WHEN excluded.status = 'error' THEN reporter_probe_heartbeats.last_ok_at
          ELSE excluded.last_run_at
        END
      WHERE excluded.last_run_at >= reporter_probe_heartbeats.last_run_at
    `,
    args: [
      source,
      reporterKey,
      heartbeat.hostname || null,
      heartbeat.reporter_name || null,
      heartbeat.hub_user_email || null,
      lastRunAt,
      String(heartbeat.status),
      heartbeat.error || null,
      heartbeat.account_id || null,
      heartbeat.client_version || null,
      heartbeat.client_sha || null,
      heartbeat.self_update_ok === null || heartbeat.self_update_ok === undefined
        ? null
        : (heartbeat.self_update_ok ? 1 : 0),
      heartbeat.self_update_checked_at || null,
      heartbeat.self_update_error || null,
      heartbeat.meter_limit_id || null,
      heartbeat.diagnostics_json || null,
      heartbeat.scheduler_json || null,
      failed ? 1 : 0,
      failed ? null : lastRunAt,
    ],
  }]);
  return { ok: true, source, reporter_key: reporterKey };
}

export async function reporterProbeHeartbeats({ limit = 200 } = {}) {
  await ensureSchema();
  const result = await client.execute({
    sql: `
      SELECT source, reporter_key, hostname, reporter_name, hub_user_email, last_run_at,
             status, error, account_id, client_version, client_sha,
             self_update_ok, self_update_checked_at, self_update_error,
             consecutive_failures, last_ok_at
      FROM reporter_probe_heartbeats
      ORDER BY last_run_at DESC
      LIMIT ?
    `,
    args: [Number(limit)],
  });
  return result.rows.map((row) => ({
    source: row.source,
    reporter_key: row.reporter_key,
    hostname: row.hostname,
    reporter_name: row.reporter_name,
    hub_user_email: row.hub_user_email,
    last_run_at: row.last_run_at,
    status: row.status,
    error: row.error,
    account_id: row.account_id,
    client_version: row.client_version,
    client_sha: row.client_sha || null,
    self_update_ok: row.self_update_ok === null || row.self_update_ok === undefined
      ? null
      : Boolean(Number(row.self_update_ok)),
    self_update_checked_at: row.self_update_checked_at || null,
    self_update_error: row.self_update_error || null,
    consecutive_failures: Number(row.consecutive_failures || 0),
    last_ok_at: row.last_ok_at,
  }));
}

// Every access token the hub has ever held, keyed to the account it belongs to. A token belongs to
// exactly one account for its whole life, so the first record wins and nothing is ever deleted: an
// older token stays in circulation on borrowers' machines long after the pool has rotated past it,
// and a report from one of them must still resolve.
export async function recordAuthPoolTokenFingerprint(source, authJson, accountId) {
  await ensureSchema();
  const fingerprint = accessTokenFingerprint(authJson, source);
  if (!fingerprint) {
    return;
  }
  await client.execute({
    sql: `
      INSERT INTO auth_pool_token_fingerprints (source, fingerprint, account_id, recorded_at)
      VALUES (?, ?, ?, ?)
      ON CONFLICT(source, fingerprint) DO NOTHING
    `,
    args: [String(source), fingerprint, String(accountId), new Date().toISOString()],
  });
}

export async function authPoolTokenOwner(source, fingerprint) {
  await ensureSchema();
  const result = await client.execute({
    sql: `SELECT account_id FROM auth_pool_token_fingerprints WHERE source = ? AND fingerprint = ?`,
    args: [String(source), String(fingerprint)],
  });
  return result.rows[0] ? { account_id: result.rows[0].account_id } : null;
}

// The access token the pool holds for an account now: the one most recently recorded for it. Every
// write of the pooled blob -- upload, hub refresh, AT-only merge -- records its token, so the newest
// record is the current generation and every older one has been superseded.
export async function authPoolCurrentTokenFingerprint(source, accountId) {
  await ensureSchema();
  const result = await client.execute({
    sql: `
      SELECT fingerprint FROM auth_pool_token_fingerprints
      WHERE source = ? AND account_id = ?
      ORDER BY recorded_at DESC, rowid DESC
      LIMIT 1
    `,
    args: [String(source), String(accountId)],
  });
  return result.rows[0] ? String(result.rows[0].fingerprint) : null;
}

// Claim a short, account-wide refresh lease. SQLite's conditional UPSERT is the lock: only an
// absent or expired row can become ours, so upload, fetch-best and the worker cannot concurrently
// present the same provider RT. Callers must release after their attempt; expiry is the crash-safe
// escape hatch for an interrupted serverless invocation.
export async function claimAuthPoolRefreshLease({
  source,
  accountId,
  refreshTokenFingerprint,
  leaseId,
  now = new Date(),
  leaseMs = 2 * 60 * 1000,
}) {
  await ensureSchema();
  const claimedAt = new Date(now).toISOString();
  const expiresAt = new Date(new Date(now).getTime() + leaseMs).toISOString();
  const result = await client.execute({
    sql: `
      INSERT INTO auth_pool_refresh_leases (
        source, account_id, refresh_token_fingerprint, lease_id, claimed_at, expires_at
      ) VALUES (?, ?, ?, ?, ?, ?)
      ON CONFLICT(source, account_id) DO UPDATE SET
        refresh_token_fingerprint = excluded.refresh_token_fingerprint,
        lease_id = excluded.lease_id,
        claimed_at = excluded.claimed_at,
        expires_at = excluded.expires_at
      WHERE auth_pool_refresh_leases.expires_at <= excluded.claimed_at
      RETURNING lease_id
    `,
    args: [String(source), String(accountId), String(refreshTokenFingerprint), String(leaseId), claimedAt, expiresAt],
  });
  return result.rows[0]?.lease_id === String(leaseId)
    ? { claimed: true, reason: null }
    : { claimed: false, reason: "refresh_in_progress" };
}

export async function releaseAuthPoolRefreshLease({ source, accountId, leaseId }) {
  await ensureSchema();
  await client.execute({
    sql: `DELETE FROM auth_pool_refresh_leases WHERE source = ? AND account_id = ? AND lease_id = ?`,
    args: [String(source), String(accountId), String(leaseId)],
  });
}

// Resolve an access-token-only upload against the entry the pool already holds for that account.
// Returns the pooled blob carrying the newer access token, or the reason it was not taken.
async function mergeStrippedUploadIntoPooledEntry(rawEntry) {
  const source = String(rawEntry.source);
  // deriveAuthPoolEntry validates by throwing. A stripped blob that is not even a well-formed pool
  // blob has nothing to merge and is refused the way every stripped blob used to be.
  let incoming;
  try {
    incoming = deriveAuthPoolEntry(source, rawEntry.auth_json, rawEntry);
  } catch {
    return { auth_json: null, reason: "stripped_refresh_token" };
  }
  // The blob names an account; the token may belong to another. A borrower whose identity record has
  // drifted uploads the token it runs under the name it believes -- that is exactly how a live token
  // of one account was merged into a dead account's entry on 2026-09-05 and served under its name.
  // The hub issued the token and knows whose it is: a known fingerprint that maps elsewhere is refused.
  // An unknown token is accepted -- borrowers only ever hold pooled (known) tokens, so an unknown
  // access token is a fresh mint on the owner's own machine.
  const fingerprint = accessTokenFingerprint(rawEntry.auth_json, source);
  const owner = fingerprint ? await authPoolTokenOwner(source, fingerprint) : null;
  if (owner && owner.account_id !== incoming.account_id) {
    return { auth_json: null, reason: "stripped_access_token_belongs_to_another_account" };
  }
  const existing = await authPoolEntry(source, incoming.account_id);
  if (!existing) {
    return { auth_json: null, reason: "stripped_refresh_token" };
  }
  const storedAuthJson = await decryptAuthJson(existing);
  const mergedAuthJson = mergeStrippedAccessToken(storedAuthJson, rawEntry.auth_json, source);
  if (!mergedAuthJson) {
    return { auth_json: null, reason: "stripped_access_token_not_newer" };
  }
  return { auth_json: mergedAuthJson, reason: null, entry: existing };
}

export async function upsertAuthPoolEntry(rawEntry) {
  await ensureSchema();
  // Whether the UPLOADER handed over a real refresh token. Read here, before the strip guard below
  // rewrites rawEntry with the pooled blob (which carries the stored RT and would always answer
  // "yes"), and not from derived.has_refresh_token (the placeholder is a non-empty string, so that
  // flag answers "yes" for an access-token-only upload). Only a genuine refresh token may override
  // the replacement rule for an incumbent the provider has already refused.
  const incomingHasRealRefreshToken = !isStrippedRefreshToken(rawEntry.auth_json, rawEntry.source);
  // Never let a stripped (placeholder-RT) blob overwrite a real shared refresh token: a
  // borrower running in disabled_refresh_token mode would otherwise upload its AT-only copy
  // and poison the pool entry (the hub would lose the RT it needs to refresh centrally).
  // Reject it outright; the existing real-RT entry stays untouched.
  if (isStrippedRefreshToken(rawEntry.auth_json, rawEntry.source)) {
    // An access-token-only blob is still supply when its token outlives the pooled one: a borrower
    // or an AT-only owner whose desktop re-minted a fresh 30-day token holds the only live copy of
    // an account whose pooled RT may be dead. Merge that token into the stored blob and keep the
    // stored refresh token exactly as it is -- the wipe this guard was built against (4b9b49f) came
    // from letting a placeholder RT reach the RT field, and the merge never writes that field.
    const merged = await mergeStrippedUploadIntoPooledEntry(rawEntry);
    if (!merged.auth_json) {
      return { rejected: true, reason: merged.reason, deduplicated: true };
    }
    // A token top-up, not a new upload: whoever sent it (a borrower, as often as not) does not become
    // the account's uploader, and the owner's machine stays on the entry -- the same rule the hub's
    // own refresh_current write-back follows.
    rawEntry = {
      ...rawEntry,
      auth_json: merged.auth_json,
      uploader_email: merged.entry.uploader_email || null,
      reporter_name: merged.entry.reporter_name || null,
      hostname: merged.entry.hostname || null,
    };
  }
  const derived = deriveAuthPoolEntry(rawEntry.source, rawEntry.auth_json, rawEntry);
  // Record the token before deciding whether this blob replaces the stored entry: "token T belongs
  // to account X" is true either way. This single hook covers every token the hub can hand out --
  // uploads, the worker's central refresh and fetch-best's refresh_current all land here, and what
  // fetch-best serves is the stored blob with only the refresh token stripped, access token intact.
  await recordAuthPoolTokenFingerprint(derived.source, rawEntry.auth_json, derived.account_id);
  const sessionId = String(derived.session_id || rawEntry.session_id || '');
  const incomingUploaderEmail = rawEntry.uploader_email ? normalizeEmail(rawEntry.uploader_email) : null;

  const accountOwnerResult = await client.execute({
    sql: `
      SELECT uploader_email
      FROM auth_pool_entries
      WHERE source = ? AND account_id = ? AND uploader_email IS NOT NULL AND uploader_email != ''
      ORDER BY uploaded_at ASC
      LIMIT 1
    `,
    args: [derived.source, derived.account_id],
  });
  // `uploader_email` means the authenticated Hub user who most recently uploaded
  // this credential. Internal refresh writes do not carry an uploader and retain the
  // last real uploader instead of inventing one from the provider account identity.
  const accountUploaderEmail = incomingUploaderEmail || accountOwnerResult.rows[0]?.uploader_email || null;

  const existingResult = await client.execute({
    sql: `
      SELECT
        e.source,
        e.account_id,
        e.session_id,
        e.email,
        e.name,
        e.plan_name,
        e.auth_last_refresh,
        e.auth_expires_at,
        e.has_refresh_token,
        e.digest,
        e.uploader_email,
        e.reporter_name,
        e.hostname,
        e.uploaded_at,
        -- Whether the worker has already presented THIS pooled refresh token and been refused.
        -- json_extract over payload_json for the same reason HEALTHY_POOL_ENTRY_SQL uses it: the
        -- sanitized report is the record, and no column carries the verdict for a live entry
        -- (auth_pool_death_events stores it only at a hard-dead transition).
        json_extract(q.payload_json, '$.usage_summary.central_refresh.auth_rejected')
          AS existing_refresh_rejected
      FROM auth_pool_entries e
      LEFT JOIN auth_pool_quota_latest q
        ON e.source = q.source AND e.account_id = q.account_id
      WHERE e.source = ? AND e.account_id = ? AND e.session_id = ?
    `,
    args: [derived.source, derived.account_id, sessionId],
  });
  const existingRow = existingResult.rows[0]
    ? {
        source: existingResult.rows[0].source,
        account_id: existingResult.rows[0].account_id,
        session_id: existingResult.rows[0].session_id,
        email: existingResult.rows[0].email,
        name: existingResult.rows[0].name,
        plan_name: existingResult.rows[0].plan_name,
        auth_last_refresh: existingResult.rows[0].auth_last_refresh,
        auth_expires_at: existingResult.rows[0].auth_expires_at,
        has_refresh_token: existingResult.rows[0].has_refresh_token === null ? null : Boolean(existingResult.rows[0].has_refresh_token),
        digest: existingResult.rows[0].digest,
        uploader_email: existingResult.rows[0].uploader_email,
        reporter_name: existingResult.rows[0].reporter_name,
        hostname: existingResult.rows[0].hostname,
        uploaded_at: existingResult.rows[0].uploaded_at,
      }
    : null;
  const effectiveUploaderEmail = accountUploaderEmail;
  // SQLite renders a JSON true as 1; an absent report or an absent verdict reads null -> not rejected.
  const existingRefreshRejected = existingResult.rows[0]?.existing_refresh_rejected === 1
    || existingResult.rows[0]?.existing_refresh_rejected === true;
  if (!shouldReplaceAuthPoolEntry(existingRow, derived, { existingRefreshRejected, incomingHasRealRefreshToken })) {
    const uploaderChanged = effectiveUploaderEmail !== null && effectiveUploaderEmail !== existingRow.uploader_email;
    const reporterChanged = derived.reporter_name !== null && derived.reporter_name !== existingRow.reporter_name;
    const hostnameChanged = derived.hostname !== null && derived.hostname !== existingRow.hostname;
    const refreshCapabilityChanged = existingRow.has_refresh_token === null;
    if (uploaderChanged || reporterChanged || hostnameChanged || refreshCapabilityChanged) {
      const repairedAt = new Date().toISOString();
      const nextUploader = effectiveUploaderEmail || existingRow.uploader_email;
      const nextReporter = derived.reporter_name || existingRow.reporter_name;
      const nextHostname = derived.hostname || existingRow.hostname;
      await client.batch([
        dashboardRevisionUpdate(
          repairedAt,
          ` AND EXISTS (
              SELECT 1 FROM auth_pool_entries
              WHERE source = ? AND account_id = ? AND session_id = ?
                AND (has_refresh_token IS NULL OR uploader_email IS NOT ? OR reporter_name IS NOT ? OR hostname IS NOT ?)
            )`,
          [existingRow.source, existingRow.account_id, existingRow.session_id, nextUploader, nextReporter, nextHostname],
        ), {
        sql: `UPDATE auth_pool_entries
              SET has_refresh_token = COALESCE(has_refresh_token, ?),
                  uploader_email = ?, reporter_name = ?, hostname = ?, uploaded_at = ?
              WHERE source = ? AND account_id = ? AND session_id = ?
                AND (has_refresh_token IS NULL OR uploader_email IS NOT ? OR reporter_name IS NOT ? OR hostname IS NOT ?)`,
        args: [
          derived.has_refresh_token ? 1 : 0,
          nextUploader,
          nextReporter,
          nextHostname,
          repairedAt,
          existingRow.source,
          existingRow.account_id,
          existingRow.session_id,
          nextUploader,
          nextReporter,
          nextHostname,
        ],
      }]);
      existingRow.has_refresh_token = derived.has_refresh_token;
      existingRow.uploader_email = nextUploader;
      existingRow.reporter_name = nextReporter;
      existingRow.hostname = nextHostname;
      existingRow.uploaded_at = repairedAt;
    }
    return {
      source: existingRow.source,
      account_id: existingRow.account_id,
      session_id: existingRow.session_id,
      email: existingRow.email,
      name: existingRow.name,
      plan_name: existingRow.plan_name,
      auth_last_refresh: existingRow.auth_last_refresh,
      auth_expires_at: existingRow.auth_expires_at,
      has_refresh_token: existingRow.has_refresh_token,
      digest: existingRow.digest,
      uploader_email: existingRow.uploader_email || effectiveUploaderEmail,
      reporter_name: existingRow.reporter_name,
      hostname: existingRow.hostname,
      uploaded_at: existingRow.uploaded_at,
      deduplicated: true,
    };
  }
  const encrypted = encryptAuthJson(derived.auth_json);
  let encryptedAuthJson = encrypted.encrypted_auth_json;
  let iv = encrypted.iv;
  let authTag = encrypted.auth_tag;
  let blobKey = null;
  if (authBlobStorageConfigured()) {
    blobKey = authBlobKey({
      source: derived.source,
      accountId: derived.account_id,
      sessionId,
      digest: derived.digest,
    });
    await writeAuthBlob(blobKey, encrypted);
    encryptedAuthJson = null;
    iv = null;
    authTag = null;
  }
  const uploadedAt = new Date().toISOString();

  // Collapse each account to a single entry. Same account = same (source, account_id) regardless
  // of session_id; quota is account-level so extra sessions add no value, only stale rows that
  // pollute `latest` and make refresh_current ambiguous. Also purge legacy same-email/diff-account
  // rows (old UUID-based account_ids). Done before INSERT so the fresh row survives.
  const cleanupStatements = [{
    sql: `DELETE FROM auth_pool_entries WHERE source = ? AND account_id = ? AND session_id IS NOT ?`,
    args: [derived.source, derived.account_id, sessionId],
  }];
  if (derived.email) {
    cleanupStatements.push({
      sql: `DELETE FROM auth_pool_entries WHERE source = ? AND email = ? AND account_id != ?`,
      args: [derived.source, derived.email, derived.account_id],
    });
    cleanupStatements.push({
      sql: `DELETE FROM auth_pool_quota_latest WHERE source = ? AND email = ? AND account_id != ?`,
      args: [derived.source, derived.email, derived.account_id],
    });
  }

  await client.batch([...cleanupStatements, {
    sql: `
      INSERT INTO auth_pool_entries (
        source, account_id, session_id, email, name, plan_name, auth_last_refresh, auth_expires_at, has_refresh_token, digest, uploader_email,
        reporter_name, hostname, uploaded_at, encrypted_auth_json, iv, auth_tag, auth_blob_key
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
      ON CONFLICT(source, account_id, session_id) DO UPDATE SET
        email = excluded.email,
        name = excluded.name,
        plan_name = excluded.plan_name,
        auth_last_refresh = excluded.auth_last_refresh,
        auth_expires_at = excluded.auth_expires_at,
        has_refresh_token = excluded.has_refresh_token,
        digest = excluded.digest,
        uploader_email = excluded.uploader_email,
        reporter_name = excluded.reporter_name,
        hostname = excluded.hostname,
        uploaded_at = excluded.uploaded_at,
        encrypted_auth_json = excluded.encrypted_auth_json,
        iv = excluded.iv,
        auth_tag = excluded.auth_tag,
        auth_blob_key = excluded.auth_blob_key
    `,
    args: [
      derived.source,
      derived.account_id,
      sessionId,
      derived.email,
      derived.name,
      derived.plan_name,
      derived.auth_last_refresh,
      derived.auth_expires_at,
      derived.has_refresh_token ? 1 : 0,
      derived.digest,
      effectiveUploaderEmail,
      derived.reporter_name,
      derived.hostname,
      uploadedAt,
      encryptedAuthJson,
      iv,
      authTag,
      blobKey,
    ],
  }, dashboardRevisionUpdate(uploadedAt)]);

  return {
    source: derived.source,
    account_id: derived.account_id,
    session_id: sessionId,
    email: derived.email,
    name: derived.name,
    plan_name: derived.plan_name,
    auth_last_refresh: derived.auth_last_refresh,
    auth_expires_at: derived.auth_expires_at,
    has_refresh_token: derived.has_refresh_token,
    digest: derived.digest,
    uploader_email: effectiveUploaderEmail,
    reporter_name: derived.reporter_name,
    hostname: derived.hostname,
    uploaded_at: uploadedAt,
    deduplicated: false,
  };
}

// One-shot cleanup for already-accumulated multi-session rows: keep only the newest uploaded_at
// per (source, account_id), delete the rest. Returns the number of rows removed.
export async function collapseAuthPoolSessions() {
  await ensureSchema();
  const duplicateRows = `
    SELECT rowid FROM (
      SELECT rowid,
             ROW_NUMBER() OVER (PARTITION BY source, account_id ORDER BY uploaded_at DESC, rowid DESC) AS rn
      FROM auth_pool_entries
    ) WHERE rn > 1
  `;
  const results = await client.batch([
    dashboardRevisionUpdate(new Date().toISOString(), ` AND EXISTS (${duplicateRows})`),
    `DELETE FROM auth_pool_entries WHERE rowid IN (${duplicateRows})`,
  ]);
  const result = results[1];
  return Number(result.rowsAffected || 0);
}

export async function authPoolEntries() {
  await ensureSchema();
  const result = await client.execute(`
    SELECT
      source,
      account_id,
      session_id,
      email,
      name,
      plan_name,
      auth_last_refresh,
      auth_expires_at,
      has_refresh_token,
      digest,
      uploader_email,
      reporter_name,
      hostname,
      uploaded_at,
      encrypted_auth_json,
      iv,
      auth_tag,
      auth_blob_key
    FROM auth_pool_entries
    ORDER BY uploaded_at DESC
  `);
  return result.rows.map((row) => ({
    source: row.source,
    account_id: row.account_id,
    session_id: row.session_id || "",
    email: row.email,
    name: row.name,
    plan_name: row.plan_name,
    auth_last_refresh: row.auth_last_refresh,
    auth_expires_at: row.auth_expires_at,
    has_refresh_token: row.has_refresh_token === null ? null : Boolean(row.has_refresh_token),
    digest: row.digest,
    uploader_email: row.uploader_email,
    reporter_name: row.reporter_name,
    hostname: row.hostname,
    uploaded_at: row.uploaded_at,
    encrypted_auth_json: row.encrypted_auth_json,
    iv: row.iv,
    auth_tag: row.auth_tag,
    auth_blob_key: row.auth_blob_key,
  }));
}

export async function authPoolEntrySummaries({ source = null } = {}) {
  await ensureSchema();
  const sql = `
    SELECT
      source,
      account_id,
      session_id,
      email,
      name,
      plan_name,
      auth_last_refresh,
      auth_expires_at,
      has_refresh_token,
      digest,
      uploader_email,
      reporter_name,
      hostname,
      uploaded_at
    FROM auth_pool_entries
    ${source ? "WHERE source = ?" : ""}
    ORDER BY uploaded_at DESC
  `;
  const result = source
    ? await client.execute({ sql, args: [String(source)] })
    : await client.execute(sql);
  return result.rows.map((row) => ({
    source: row.source,
    account_id: row.account_id,
    session_id: row.session_id || "",
    email: row.email,
    name: row.name,
    plan_name: row.plan_name,
    auth_last_refresh: row.auth_last_refresh,
    auth_expires_at: row.auth_expires_at,
    has_refresh_token: row.has_refresh_token === null ? null : Boolean(row.has_refresh_token),
    digest: row.digest,
    uploader_email: row.uploader_email,
    reporter_name: row.reporter_name,
    hostname: row.hostname,
    uploaded_at: row.uploaded_at,
  }));
}

export async function authPoolEntry(source, accountId, sessionId = null) {
  await ensureSchema();
  const result = await client.execute({
    sql: sessionId
      ? `
      SELECT
        source,
        account_id,
        session_id,
        email,
        name,
        plan_name,
        auth_last_refresh,
        digest,
        uploader_email,
        reporter_name,
        hostname,
        uploaded_at,
        encrypted_auth_json,
        iv,
        auth_tag,
        auth_blob_key
      FROM auth_pool_entries
      WHERE source = ? AND account_id = ? AND session_id = ?
    `
      : `
      SELECT
        source,
        account_id,
        session_id,
        email,
        name,
        plan_name,
        auth_last_refresh,
        digest,
        uploader_email,
        reporter_name,
        hostname,
        uploaded_at,
        encrypted_auth_json,
        iv,
        auth_tag,
        auth_blob_key
      FROM auth_pool_entries
      WHERE source = ? AND account_id = ?
      ORDER BY uploaded_at DESC
      LIMIT 1
    `,
    args: sessionId ? [source, accountId, sessionId] : [source, accountId],
  });
  const row = result.rows[0];
  if (!row) {
    return null;
  }
  return {
    source: row.source,
    account_id: row.account_id,
    session_id: row.session_id || "",
    email: row.email,
    name: row.name,
    plan_name: row.plan_name,
    auth_last_refresh: row.auth_last_refresh,
    auth_expires_at: row.auth_expires_at,
    digest: row.digest,
    uploader_email: row.uploader_email,
    reporter_name: row.reporter_name,
    hostname: row.hostname,
    uploaded_at: row.uploaded_at,
    encrypted_auth_json: row.encrypted_auth_json,
    iv: row.iv,
    auth_tag: row.auth_tag,
    auth_blob_key: row.auth_blob_key,
  };
}

export async function deleteAuthPoolEntry({ source, accountId, sessionId = null }) {
  await ensureSchema();
  const normalizedSource = String(source);
  const normalizedAccountId = String(accountId);
  const normalizedSessionId = sessionId ? String(sessionId) : null;
  const existing = await authPoolEntry(normalizedSource, normalizedAccountId, normalizedSessionId);
  const entryWhere = normalizedSessionId
    ? { sql: `DELETE FROM auth_pool_entries WHERE source = ? AND account_id = ? AND session_id = ?`,
        args: [normalizedSource, normalizedAccountId, normalizedSessionId] }
    : { sql: `DELETE FROM auth_pool_entries WHERE source = ? AND account_id = ?`,
        args: [normalizedSource, normalizedAccountId] };
  await client.batch([
    dashboardRevisionUpdate(new Date().toISOString(), ` AND (
      EXISTS (SELECT 1 FROM auth_pool_entries WHERE source = ? AND account_id = ?)
      OR EXISTS (SELECT 1 FROM auth_pool_quota_latest WHERE source = ? AND account_id = ?)
      OR EXISTS (SELECT 1 FROM auth_pool_invalidated_notifications WHERE source = ? AND account_id = ?)
    )`, [
      normalizedSource, normalizedAccountId,
      normalizedSource, normalizedAccountId,
      normalizedSource, normalizedAccountId,
    ]),
    entryWhere,
    {
      sql: `DELETE FROM auth_pool_quota_latest WHERE source = ? AND account_id = ?`,
      args: [normalizedSource, normalizedAccountId],
    },
    {
      sql: `DELETE FROM auth_pool_invalidated_notifications WHERE source = ? AND account_id = ?`,
      args: [normalizedSource, normalizedAccountId],
    },
  ]);
  return {
    deleted: Boolean(existing),
    source: normalizedSource,
    account_id: normalizedAccountId,
    session_id: normalizedSessionId,
    entry: existing,
  };
}

// Remove a single auth_pool_entries row (one session) WITHOUT the account-level cascade that
// deleteAuthPoolEntry performs. Used to prune stale duplicate sessions of an account whose
// canonical session is being kept: deleting the duplicate must not touch the account's shared
// quota_latest / invalidated-notification state (those are keyed by account, not session).
export async function deleteAuthPoolEntryRow({ source, accountId, sessionId = "" }) {
  await ensureSchema();
  const normalizedSource = String(source);
  const normalizedAccountId = String(accountId);
  const normalizedSessionId = String(sessionId ?? "");
  const results = await client.batch([
    dashboardRevisionUpdate(new Date().toISOString(), ` AND EXISTS (
      SELECT 1 FROM auth_pool_entries WHERE source = ? AND account_id = ? AND session_id = ?
    )`, [normalizedSource, normalizedAccountId, normalizedSessionId]),
    {
    sql: `DELETE FROM auth_pool_entries WHERE source = ? AND account_id = ? AND session_id = ?`,
    args: [normalizedSource, normalizedAccountId, normalizedSessionId],
    },
  ]);
  const result = results[1];
  return {
    deleted: Number(result.rowsAffected || 0) > 0,
    source: normalizedSource,
    account_id: normalizedAccountId,
    session_id: normalizedSessionId,
  };
}

export async function authPoolQuotaLatest({ source = null } = {}) {
  await ensureSchema();
  const sql = `
    SELECT
      source,
      hostname,
      reporter_name,
      reported_at,
      account_id,
      email,
      name,
      plan_name,
      auth_path,
      auth_last_refresh,
      status,
      error,
      model_context_window,
      five_h_used_percent,
      five_h_remaining_percent,
      five_h_reset_at,
      one_week_used_percent,
      one_week_remaining_percent,
      one_week_reset_at,
      payload_json
    FROM auth_pool_quota_latest
    ${source ? "WHERE source = ?" : ""}
    ORDER BY reported_at DESC
  `;
  const result = source
    ? await client.execute({ sql, args: [String(source)] })
    : await client.execute(sql);
  return result.rows.map((row) => rowToReport(row));
}

export async function authPoolQuotaLatestForEntry({ source, accountId }) {
  await ensureSchema();
  const result = await client.execute({
    sql: `
      SELECT
        source,
        hostname,
        reporter_name,
        reported_at,
        account_id,
        email,
        name,
        plan_name,
        auth_path,
        auth_last_refresh,
        status,
        error,
        model_context_window,
        five_h_used_percent,
        five_h_remaining_percent,
        five_h_reset_at,
        one_week_used_percent,
        one_week_remaining_percent,
        one_week_reset_at,
        payload_json
      FROM auth_pool_quota_latest
      WHERE source = ? AND account_id = ?
    `,
    args: [String(source), String(accountId)],
  });
  return result.rows[0] ? rowToReport(result.rows[0]) : null;
}

function rowToQuotaHistoryEvent(row) {
  return {
    source: row.source,
    account_id: row.account_id,
    reported_at: row.reported_at,
    status: row.status,
    error: row.error,
    windows: {
      "5h": row.five_h_remaining_percent === null && row.five_h_reset_at === null
        ? null
        : {
            remaining_percent: row.five_h_remaining_percent === null ? null : Number(row.five_h_remaining_percent),
            reset_at: row.five_h_reset_at,
          },
      "1week": row.one_week_remaining_percent === null && row.one_week_reset_at === null
        ? null
        : {
            remaining_percent: row.one_week_remaining_percent === null ? null : Number(row.one_week_remaining_percent),
            reset_at: row.one_week_reset_at,
          },
    },
  };
}

// Quota events are a rolling record, not an archive: the dashboard reads the last 24h and every
// verdict lives in auth_pool_quota_latest. Twenty-six accounts probed every 20 minutes is ~1.9k rows
// a day; without a cut-off the table only grows.
export async function pruneAuthPoolQuotaEvents({ before }) {
  await ensureSchema();
  const cutoff = String(before || "").trim();
  if (!Number.isFinite(Date.parse(cutoff))) {
    throw new TypeError("before must be a valid timestamp");
  }
  const result = await client.execute({
    sql: `DELETE FROM auth_pool_quota_events WHERE reported_at < ?`,
    args: [cutoff],
  });
  return { deleted: Number(result.rowsAffected || 0), before: cutoff };
}

export async function authPoolQuotaEvents({ source, accountId, since, until, limit = 96 } = {}) {
  await ensureSchema();
  const exactSource = String(source || "").trim();
  const exactAccountId = String(accountId || "").trim();
  const rawSince = String(since || "").trim();
  const rawUntil = String(until || "").trim();
  if (!exactSource || !exactAccountId || !rawSince || !rawUntil) {
    throw new TypeError("source, accountId, since, and until are required");
  }
  const exactSince = canonicalEventTimestamp(rawSince);
  const exactUntil = canonicalEventTimestamp(rawUntil);
  const requestedLimit = Number(limit);
  const boundedLimit = Math.min(Number.isInteger(requestedLimit) && requestedLimit > 0 ? requestedLimit : 96, 96);
  const result = await client.execute({
    sql: `
      SELECT
        source,
        reported_at,
        account_id,
        status,
        error,
        five_h_remaining_percent,
        five_h_reset_at,
        one_week_remaining_percent,
        one_week_reset_at
      FROM auth_pool_quota_events
      WHERE source = ? AND account_id = ? AND reported_at >= ? AND reported_at <= ?
      ORDER BY reported_at DESC
      LIMIT ?
    `,
    args: [exactSource, exactAccountId, exactSince, exactUntil, boundedLimit],
  });
  return result.rows.map((row) => rowToQuotaHistoryEvent(row)).reverse();
}

export async function bestAuthPoolEntry(options = {}) {
  const source = options.source || "codex";
  const reports = await authPoolQuotaLatest({ source });
  const pool = await authPoolEntrySummaries({ source });
  const restrictions = await client.execute({
    sql: `SELECT account_id, owner_email FROM auth_pool_owner_only_accounts WHERE source = ?`,
    args: [source],
  });
  const owners = new Map(restrictions.rows.map(({ account_id, owner_email }) => [account_id, owner_email]));
  const requesterEmail = normalizeEmail(options.requester_email);
  const eligiblePool = pool.filter(({ account_id }) => options.owner_only
    ? owners.get(account_id) === requesterEmail
    : !owners.has(account_id));
  const activeAssignmentWindowSeconds = Number(options.active_assignment_window_seconds ?? 7 * 24 * 60 * 60);
  const activeSince = Number.isFinite(activeAssignmentWindowSeconds) && activeAssignmentWindowSeconds > 0
    ? new Date(Date.now() - activeAssignmentWindowSeconds * 1000).toISOString()
    : null;
  const activeAssignmentCounts = await authPoolActiveAssignmentCounts({
    source,
    since: activeSince,
  });
  const activeReporterCounts = await authPoolActiveReporterCounts({
    source,
    since: activeSince,
  });
  const activeCounts = { ...activeAssignmentCounts };
  for (const [accountId, count] of Object.entries(activeReporterCounts)) {
    activeCounts[accountId] = Math.max(Number(activeCounts[accountId] || 0), Number(count || 0));
  }
  const selectionNow = options.now || new Date().toISOString();
  const candidate = pickBestAuthPoolCandidate(reports, eligiblePool, {
    ...options,
    now: selectionNow,
    enable_quota_only: source === "codex" && Date.parse(selectionNow) >= Date.parse(CODEX_QUOTA_ONLY_PHASE_AT) && await getFeatureFlag("codex_quota_only_ingest", false),
    selection_key: options.selection_key || options.requester_email || null,
    recent_served_counts: {
      ...activeCounts,
      ...(options.recent_served_counts || {}),
    },
  });
  if (!candidate) {
    return null;
  }
  const selectedEntry = await authPoolEntry(
    candidate.entry.source,
    candidate.entry.account_id,
    candidate.entry.session_id || null
  );
  if (!selectedEntry || !await canUseAuthPoolAccount(source, selectedEntry.account_id, requesterEmail)) {
    return null;
  }
  return {
    ...selectedEntry,
    auth_json: await decryptAuthJson(selectedEntry),
    report: candidate.report,
  };
}

// What counts as supplying the pool. An account is still a contribution while its quota is low --
// being drained is what a shared account is for -- so only credentials the pool cannot use at all are
// excluded: a dead login, or a Free plan with nothing to lend.
// The plan is the credential's (e.plan_name), never the latest report's: that row is whoever reported
// last, and a borrower's report names no plan. `NULL = 'Free'` is NULL, and NOT (... OR NULL) is NULL,
// which WHERE reads as false -- so judging from q.plan_name made an owner's healthy upload vanish the
// moment anyone borrowed it. `IS` is the null-safe comparison.
const HEALTHY_POOL_ENTRY_SQL = `
  NOT (
    (q.status = 'error' AND (
      q.error = 'auth invalidated (token_invalidated)'
      OR q.error = 'auth failed (401 unauthorized)'
      OR q.error = 'refresh_token_rejected'
      OR q.error = 'claude auth email unavailable'
    ))
    OR e.plan_name IS 'Free'
  )
  -- An exhaustion report carries no windows. json_extract instead of a dedicated column:
  -- payload_json is the full sanitized report, and this is the only SQL consumer of the field.
  AND (
    q.five_h_remaining_percent IS NOT NULL
    OR q.one_week_remaining_percent IS NOT NULL
    OR json_extract(q.payload_json, '$.exhausted_until') IS NOT NULL
  )
`;

export async function issueApiToken(email) {
  await ensureSchema();
  const normalizedEmail = normalizeEmail(email);
  const { token: rawToken, created_at: createdAt } = signTokenPayload(normalizedEmail);

  await client.execute({
    sql: `
      INSERT INTO auth_users (email, created_at, last_token_issued_at)
      VALUES (?, ?, ?)
      ON CONFLICT(email) DO UPDATE SET
        last_token_issued_at = excluded.last_token_issued_at
    `,
    args: [normalizedEmail, createdAt, createdAt],
  });

  // Tokens for an email COEXIST — issuing a new one does not evict the others, and neither does using
  // one. A person legitimately has several clients under one identity (guard, browser dashboard, a
  // second machine); auto-eviction made them knock each other out (ping-pong) and also locked owners
  // out when a reissue was emailed but never pasted. Each client keeps its own token until an explicit
  // revoke. (Revocation/cleanup is a separate, deliberate action — not a side effect of issue or use.)
  await client.execute({
    sql: `
      INSERT INTO auth_api_tokens (token_hash, email, created_at, last_used_at)
      VALUES (?, ?, ?, ?)
    `,
    args: [tokenHash(rawToken), normalizedEmail, createdAt, createdAt],
  });

  return {
    token: rawToken,
    email: normalizedEmail,
    created_at: createdAt,
  };
}

export async function authenticateOrUpgradeApiToken(rawToken) {
  const authContext = await authenticateApiToken(rawToken);
  if (authContext) {
    if (String(rawToken || "").startsWith("qrp_")) {
      const token = await issueApiToken(authContext.email);
      return {
        ...authContext,
        token_upgrade: {
          auth_pool_user_token: token.token,
          email: token.email,
          created_at: token.created_at,
          reason: "legacy_token_upgraded",
        },
      };
    }
    return authContext;
  }
  return null;
}

export async function recordAuthPoolFetch({
  requesterEmail,
  requesterId = null,
  source,
  servedEntry = null,
  reason,
  currentAccountId = null,
  currentQuota = null,
  clientVersion = null,
}) {
  await ensureSchema();
  const fetchedAt = new Date().toISOString();
  const normalizedRequesterEmail = normalizeEmail(requesterEmail);
  const normalizedSource = String(source);
  const normalizedRequesterId = requesterId ? String(requesterId) : null;
  const requesterKey = assignmentKey(normalizedRequesterId, normalizedRequesterEmail);
  const servedAccountId = servedEntry?.account_id ?? null;
  const currentAccount = currentAccountId ? String(currentAccountId) : null;
  const currentFiveHour = Number.isFinite(currentQuota?.five_h_remaining_percent)
    ? Number(currentQuota.five_h_remaining_percent)
    : null;
  const currentWeekly = Number.isFinite(currentQuota?.one_week_remaining_percent)
    ? Number(currentQuota.one_week_remaining_percent)
    : null;
  const activeAccountId = servedAccountId ?? currentAccount;
  await client.batch([{
    sql: `
      INSERT INTO auth_pool_fetch_log (
        fetched_at, requester_email, requester_id, source,
        served_account_id, served_email, served_uploader_email, served_digest,
        current_account_id, current_five_h_remaining, current_one_week_remaining, reason
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    `,
    args: [
      fetchedAt,
      normalizedRequesterEmail,
      normalizedRequesterId,
      normalizedSource,
      servedAccountId,
      servedEntry?.email ?? null,
      servedEntry?.uploader_email ?? null,
      servedEntry?.digest ?? null,
      currentAccount,
      currentFiveHour,
      currentWeekly,
      String(reason),
    ],
  }, {
    sql: `
      INSERT INTO auth_pool_requester_assignments (
        source, requester_key, fetched_at, requester_email, requester_id,
        served_account_id, served_email, served_uploader_email, served_digest,
        current_account_id, current_five_h_remaining, current_one_week_remaining,
        active_account_id, reason
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
      ON CONFLICT(source, requester_key) DO UPDATE SET
        fetched_at = excluded.fetched_at,
        requester_email = excluded.requester_email,
        requester_id = excluded.requester_id,
        served_account_id = excluded.served_account_id,
        served_email = excluded.served_email,
        served_uploader_email = excluded.served_uploader_email,
        served_digest = excluded.served_digest,
        current_account_id = excluded.current_account_id,
        current_five_h_remaining = excluded.current_five_h_remaining,
        current_one_week_remaining = excluded.current_one_week_remaining,
        active_account_id = excluded.active_account_id,
        reason = excluded.reason
      WHERE excluded.fetched_at >= auth_pool_requester_assignments.fetched_at
    `,
    args: [
      normalizedSource,
      requesterKey,
      fetchedAt,
      normalizedRequesterEmail,
      normalizedRequesterId,
      servedAccountId,
      servedEntry?.email ?? null,
      servedEntry?.uploader_email ?? null,
      servedEntry?.digest ?? null,
      currentAccount,
      currentFiveHour,
      currentWeekly,
      activeAccountId,
      String(reason),
    ],
  }, {
    sql: `
      INSERT INTO auth_pool_user_fetch_stats (
        requester_email, fetch_count, last_fetched_at, client_version, last_new_account_at,
        cooldown_started_at
      ) VALUES (?1, 1, ?2, ?3, ?4, ?5)
      ON CONFLICT(requester_email) DO UPDATE SET
        fetch_count = auth_pool_user_fetch_stats.fetch_count + 1,
        last_fetched_at = excluded.last_fetched_at,
        client_version = excluded.client_version,
        last_new_account_at = COALESCE(excluded.last_new_account_at, auth_pool_user_fetch_stats.last_new_account_at),
        cooldown_started_at = CASE
          WHEN ?6 = 1 THEN NULL
          WHEN excluded.cooldown_started_at IS NOT NULL
            THEN COALESCE(auth_pool_user_fetch_stats.cooldown_started_at, excluded.cooldown_started_at)
          ELSE auth_pool_user_fetch_stats.cooldown_started_at
        END
      WHERE excluded.last_fetched_at >= auth_pool_user_fetch_stats.last_fetched_at
    `,
    args: [
      normalizedRequesterEmail,
      fetchedAt,
      clientVersion ? String(clientVersion) : null,
      String(reason) === NEW_ACCOUNT_REASON ? fetchedAt : null,
      COOLDOWN_REASONS.has(String(reason)) ? fetchedAt : null,
      COOLDOWN_COMPLETION_REASONS.has(String(reason)) ? 1 : 0,
    ],
  }, dashboardRevisionUpdate(fetchedAt)]);
}

export async function authPoolActiveAssignmentCounts({ source, since = null } = {}) {
  await ensureSchema();
  const filters = ["active_account_id IS NOT NULL"];
  const args = [];
  if (source) {
    filters.push("source = ?");
    args.push(String(source));
  }
  if (since) {
    filters.push("fetched_at >= ?");
    args.push(String(since));
  }
  const where = filters.length ? `WHERE ${filters.join(" AND ")}` : "";
  const result = await client.execute({
    sql: `
      SELECT active_account_id, COUNT(*) AS active_count
      FROM auth_pool_requester_assignments
      ${where}
      GROUP BY active_account_id
    `,
    args,
  });
  return Object.fromEntries(
    result.rows.map((row) => [String(row.active_account_id), Number(row.active_count)])
  );
}

export async function authPoolActiveReporterCounts({ source, since = null } = {}) {
  await ensureSchema();
  const filters = ["account_id IS NOT NULL"];
  const args = [];
  if (source) {
    filters.push("source = ?");
    args.push(String(source));
  }
  if (since) {
    filters.push("reported_at >= ?");
    args.push(String(since));
  }
  const where = filters.length ? `WHERE ${filters.join(" AND ")}` : "";
  const result = await client.execute({
    sql: `
      SELECT account_id, COUNT(*) AS active_count
      FROM auth_pool_reporter_assignments
      ${where}
      GROUP BY account_id
    `,
    args,
  });
  return Object.fromEntries(
    result.rows.map((row) => [String(row.account_id), Number(row.active_count)])
  );
}

export async function authPoolRecentServedCounts({ source, since = null } = {}) {
  await ensureSchema();
  const filters = ["reason = 'served'", "served_account_id IS NOT NULL"];
  const args = [];
  if (source) {
    filters.push("source = ?");
    args.push(String(source));
  }
  if (since) {
    filters.push("fetched_at >= ?");
    args.push(String(since));
  }
  const result = await client.execute({
    sql: `
      SELECT served_account_id, COUNT(*) AS served_count
      FROM auth_pool_fetch_log
      WHERE ${filters.join(" AND ")}
      GROUP BY served_account_id
    `,
    args,
  });
  return Object.fromEntries(
    result.rows.map((row) => [String(row.served_account_id), Number(row.served_count)])
  );
}

export async function authPoolActiveRequesterAssignments() {
  await ensureSchema();
  const result = await client.execute(`
    SELECT a.source, a.requester_email, a.requester_id, a.fetched_at, a.active_account_id, a.reason, u.disabled_at
    FROM auth_pool_requester_assignments a
    LEFT JOIN auth_users u ON u.email = a.requester_email
    WHERE a.active_account_id IS NOT NULL
    ORDER BY a.fetched_at DESC
  `);
  return result.rows.map((row) => ({
    source: row.source,
    requester_email: row.requester_email,
    requester_id: row.requester_id,
    fetched_at: row.fetched_at,
    active_account_id: row.active_account_id,
    reason: row.reason,
    disabled_at: row.disabled_at || null,
  }));
}

export async function authPoolFetchLog({ limit = 200, dedupe = true } = {}) {
  await ensureSchema();
  const sql = dedupe
    ? `
      SELECT id, fetched_at, requester_email, source,
        requester_id, served_account_id, served_email, served_uploader_email, served_digest,
        current_account_id, current_five_h_remaining, current_one_week_remaining, reason
      FROM (
        SELECT NULL AS id, fetched_at, requester_email, source,
          requester_id, served_account_id, served_email, served_uploader_email, served_digest,
          current_account_id, current_five_h_remaining, current_one_week_remaining, reason
        FROM auth_pool_requester_assignments
      )
      ORDER BY fetched_at DESC
      LIMIT ?
    `
    : `
      SELECT id, fetched_at, requester_email, source,
        requester_id, served_account_id, served_email, served_uploader_email, served_digest,
        current_account_id, current_five_h_remaining, current_one_week_remaining, reason
      FROM auth_pool_fetch_log
      ORDER BY fetched_at DESC
      LIMIT ?
    `;
  const result = await client.execute({
    sql,
    args: [Number(limit) || 200],
  });
  return result.rows.map((row) => ({
    id: Number(row.id),
    fetched_at: row.fetched_at,
    requester_email: row.requester_email,
    requester_id: row.requester_id,
    source: row.source,
    served_account_id: row.served_account_id,
    served_email: row.served_email,
    served_uploader_email: row.served_uploader_email,
    served_digest: row.served_digest,
    current_account_id: row.current_account_id,
    current_five_h_remaining: row.current_five_h_remaining === null ? null : Number(row.current_five_h_remaining),
    current_one_week_remaining: row.current_one_week_remaining === null ? null : Number(row.current_one_week_remaining),
    reason: row.reason,
  }));
}

export async function upsertInvalidatedAuthState({ source, accountId, invalidatedAt, error = null }) {
  await ensureSchema();
  const normalizedSource = String(source);
  const normalizedAccountId = String(accountId);
  const firstInvalidatedAt = String(invalidatedAt);
  await client.batch([{
    sql: `
      INSERT INTO auth_pool_invalidated_notifications (
        source, account_id, first_invalidated_at, last_notified_at, last_error
      ) VALUES (?, ?, ?, NULL, ?)
      ON CONFLICT(source, account_id) DO UPDATE SET
        last_error = excluded.last_error
      WHERE auth_pool_invalidated_notifications.last_error IS NOT excluded.last_error
    `,
    args: [normalizedSource, normalizedAccountId, firstInvalidatedAt, error],
  }, dashboardRevisionUpdate(firstInvalidatedAt, " AND changes() > 0")]);
  const result = await client.execute({
    sql: `
      SELECT source, account_id, first_invalidated_at, last_notified_at, last_error
      FROM auth_pool_invalidated_notifications
      WHERE source = ? AND account_id = ?
    `,
    args: [normalizedSource, normalizedAccountId],
  });
  return result.rows[0]
    ? {
        source: result.rows[0].source,
        account_id: result.rows[0].account_id,
        first_invalidated_at: result.rows[0].first_invalidated_at,
        last_notified_at: result.rows[0].last_notified_at,
        last_error: result.rows[0].last_error,
      }
    : null;
}

function centralRefreshVerdictOf(report) {
  const central = report?.usage_summary?.central_refresh;
  if (!central?.attempted) {
    return "not_attempted";
  }
  if (central.ok) {
    return "ok";
  }
  return central.auth_rejected ? "rejected" : "failed";
}

// One appended row per transition into or out of hard-dead. Why a death happened is deliberately NOT
// stored: the rule for splitting "the hub rotated this grant itself" from "something outside the hub
// did" is still open (AUTH_TOKENS §3.7), and a verdict computed by today's rule would silently outlive
// it. Facts here, judgement in the query.
export async function recordAuthPoolDeathEvent({
  source,
  accountId,
  event,
  observedAt,
  planName = null,
  error = null,
  hubLastRefreshAt = null,
  lastHealthyProbeAt = null,
  centralRefreshVerdict = null,
  refreshErrorCode = null,
}) {
  await ensureSchema();
  await client.execute({
    sql: `
      INSERT INTO auth_pool_death_events (
        source, account_id, event, observed_at, plan_name, error,
        hub_last_refresh_at, last_healthy_probe_at, central_refresh_verdict, refresh_error_code
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    `,
    args: [
      String(source),
      String(accountId),
      String(event),
      String(observedAt),
      planName ?? null,
      error ?? null,
      hubLastRefreshAt ?? null,
      lastHealthyProbeAt ?? null,
      centralRefreshVerdict ?? null,
      refreshErrorCode ?? null,
    ],
  });
}

async function recordAuthPoolDeathTransition(previous, merged) {
  const wasHard = Boolean(previous) && isHardAuthError(previous.error);
  const isHard = merged?.status === "error" && isHardAuthError(merged.error);
  if (wasHard === isHard) {
    return;
  }
  // The plan is read from the credential, not from the report: a report's plan_name comes from the
  // probe payload, the entry's from the id_token claim, and analysis keyed on plan has to use the
  // credential one. Costs a read, but only on a transition -- ~1.5 a day against ~2,000 reports.
  let planName = merged?.plan_name ?? null;
  try {
    const entry = await client.execute({
      sql: `SELECT plan_name FROM auth_pool_entries WHERE source = ? AND account_id = ? LIMIT 1`,
      args: [String(merged.source), String(merged.account_id)],
    });
    if (entry.rows[0]?.plan_name) {
      planName = entry.rows[0].plan_name;
    }
  } catch {
    // A missing entry is normal for a credential already deleted from the pool; keep the report's.
  }
  await recordAuthPoolDeathEvent({
    source: merged.source,
    accountId: merged.account_id,
    event: isHard ? "death" : "revival",
    observedAt: merged.reported_at || new Date().toISOString(),
    planName,
    error: isHard ? merged.error ?? null : null,
    // `auth_last_refresh` is NOT the same fact on both sources, and the difference is semantic rather
    // than cosmetic. codex writes an ISO timestamp of the last rotation. claude writes a ms-epoch
    // string mirroring claudeAiOauth.expiresAt -- an EXPIRY, in the future. Normalising that to ISO
    // only makes a wrong value parseable: 52 of the 77 rows this column had accumulated were claude
    // epochs, and one of them converts to 2026-09-29 for a death observed on 2026-09-12, so every
    // rotation-to-death interval computed from a claude row would come out negative. Recorded only
    // where the field means what the column name says; claude gets null, which is the truth -- the
    // hub does not know when that grant was last rotated.
    //
    // Even for codex, read it as "the grant's last known rotation, by WHOEVER performed it": the
    // blob's `last_refresh` is written both by the hub's central refresh and by a client's captured
    // refresh. It is not "the hub refreshed at T", and a classifier must not treat it as such (§3.7).
    hubLastRefreshAt: merged.source === "codex" ? normalizeTimestamp(merged.auth_last_refresh) : null,
    lastHealthyProbeAt: previous?.status === "ok" ? previous.reported_at ?? null : null,
    // Only on a death. mergeLatestReport keeps a central-refresh rejection sticky, so a revival
    // inherits the verdict that belonged to the credential that just died -- the first row this
    // table ever recorded (hr@stardust.ai, 2026-09-08) came out "revival ... rejected", which reads
    // as a contradiction and is really stale evidence about a credential the owner has replaced.
    centralRefreshVerdict: isHard ? centralRefreshVerdictOf(merged) : null,
    // The provider's reason travels with the verdict and follows the same rule: only on a death.
    refreshErrorCode: isHard ? merged?.usage_summary?.central_refresh?.provider_error_code ?? null : null,
  });
}

export async function recordAuthPoolRefreshAttempt({ source, accountId, path = null, attemptedAt, rtAgeSeconds = null, result }) {
  await ensureSchema();
  await client.execute({
    sql: `
      INSERT INTO auth_pool_refresh_attempts (
        source, account_id, attempted_at, path, ok, http_status, provider_error_code, rt_age_seconds
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    `,
    args: [
      String(source),
      String(accountId),
      String(attemptedAt),
      path ?? null,
      result?.ok ? 1 : 0,
      Number.isFinite(Number(result?.status)) ? Number(result.status) : null,
      result?.ok ? null : result?.provider_error_code ?? null,
      Number.isFinite(rtAgeSeconds) ? Math.round(rtAgeSeconds) : null,
    ],
  });
}

export async function authPoolRefreshAttempts({ source = null, accountId = null, since = null, limit = 500 } = {}) {
  await ensureSchema();
  const conditions = [];
  const args = [];
  if (source) {
    conditions.push("source = ?");
    args.push(String(source));
  }
  if (accountId) {
    conditions.push("account_id = ?");
    args.push(String(accountId));
  }
  if (since) {
    conditions.push("attempted_at >= ?");
    args.push(String(since));
  }
  args.push(Math.max(1, Math.min(Number(limit) || 500, 5000)));
  const result = await client.execute({
    sql: `
      SELECT id, source, account_id, attempted_at, path, ok, http_status, provider_error_code, rt_age_seconds
      FROM auth_pool_refresh_attempts
      ${conditions.length ? `WHERE ${conditions.join(" AND ")}` : ""}
      ORDER BY id DESC
      LIMIT ?
    `,
    args,
  });
  return result.rows.map((row) => ({
    id: Number(row.id),
    source: row.source,
    account_id: row.account_id,
    attempted_at: row.attempted_at,
    path: row.path,
    ok: Number(row.ok) === 1,
    http_status: row.http_status === null ? null : Number(row.http_status),
    provider_error_code: row.provider_error_code,
    rt_age_seconds: row.rt_age_seconds === null ? null : Number(row.rt_age_seconds),
  }));
}

export async function authPoolDeathEvents({ since = null, limit = 500 } = {}) {
  await ensureSchema();
  const conditions = [];
  const args = [];
  if (since) {
    conditions.push("observed_at >= ?");
    args.push(String(since));
  }
  args.push(Math.max(1, Math.min(Number(limit) || 500, 5000)));
  const result = await client.execute({
    sql: `
      SELECT id, source, account_id, event, observed_at, plan_name, error,
             hub_last_refresh_at, last_healthy_probe_at, central_refresh_verdict, refresh_error_code
      FROM auth_pool_death_events
      ${conditions.length ? `WHERE ${conditions.join(" AND ")}` : ""}
      ORDER BY id DESC
      LIMIT ?
    `,
    args,
  });
  return result.rows.map((row) => ({
    id: Number(row.id),
    source: row.source,
    account_id: row.account_id,
    event: row.event,
    observed_at: row.observed_at,
    plan_name: row.plan_name,
    error: row.error,
    hub_last_refresh_at: row.hub_last_refresh_at,
    last_healthy_probe_at: row.last_healthy_probe_at,
    central_refresh_verdict: row.central_refresh_verdict,
    refresh_error_code: row.refresh_error_code ?? null,
  }));
}

export async function markInvalidatedAuthNotified({ source, accountId, notifiedAt }) {
  await ensureSchema();
  const normalizedNotifiedAt = String(notifiedAt);
  await client.batch([{
    sql: `
      UPDATE auth_pool_invalidated_notifications
      SET last_notified_at = ?
      WHERE source = ? AND account_id = ?
        AND last_notified_at IS NOT ?
    `,
    args: [normalizedNotifiedAt, String(source), String(accountId), normalizedNotifiedAt],
  }, dashboardRevisionUpdate(normalizedNotifiedAt, " AND changes() > 0")]);
}

export async function clearInvalidatedAuthState({ source, accountId }) {
  await ensureSchema();
  await client.batch([{
    sql: `
      DELETE FROM auth_pool_invalidated_notifications
      WHERE source = ? AND account_id = ?
    `,
    args: [String(source), String(accountId)],
  }, dashboardRevisionUpdate(new Date().toISOString(), " AND changes() > 0")]);
}

export async function authPoolInvalidatedNotifications() {
  await ensureSchema();
  const result = await client.execute(`
    SELECT source, account_id, first_invalidated_at, last_notified_at, last_error
    FROM auth_pool_invalidated_notifications
  `);
  return result.rows.map((row) => ({
    source: row.source,
    account_id: row.account_id,
    first_invalidated_at: row.first_invalidated_at,
    last_notified_at: row.last_notified_at,
    last_error: row.last_error,
  }));
}

// `spendSince` is the demand-share window's start, passed in rather than computed here so the page
// and the gate cannot end up measuring different weeks. The spend join is the same bucket_start
// range scan fetchPolicyInputs already runs on every fetch-best call, grouped by user instead of
// filtered to one -- the token_usage_15m_time_idx prefix carries both. Seven days sits inside the
// 90-day detail window, so the daily rollups are not in play and the aggregate cannot double-count.
export async function authUsersList({ spendSince }) {
  if (typeof spendSince !== "string" || !spendSince) {
    throw new TypeError("authUsersList requires the spend window start");
  }
  await ensureSchema();
  const result = await client.execute({
    sql: `
      SELECT
        u.email,
        u.created_at,
        u.last_token_issued_at,
        u.disabled_at,
        u.disabled_by,
        t.token_created_at,
        t.token_last_used_at,
        COALESCE(s.fetch_count, 0) AS fetch_count,
        s.last_fetched_at,
        COALESCE(c.spend_usd, 0) AS spend_usd
      FROM auth_users u
      LEFT JOIN (
        SELECT
          email,
          MAX(created_at) AS token_created_at,
          MAX(last_used_at) AS token_last_used_at
        FROM auth_api_tokens
        GROUP BY email
      ) t ON t.email = u.email
      LEFT JOIN auth_pool_user_fetch_stats s
        ON s.requester_email = u.email
      LEFT JOIN (
        SELECT hub_user_email, SUM(${MODEL_COST_SQL}) AS spend_usd
        FROM token_usage_15m
        WHERE bucket_start >= ?
        GROUP BY hub_user_email
      ) c ON c.hub_user_email = u.email
      ORDER BY u.last_token_issued_at DESC
    `,
    args: [spendSince],
  });
  return result.rows.map((row) => ({
    email: row.email,
    created_at: row.created_at,
    last_token_issued_at: row.last_token_issued_at,
    disabled_at: row.disabled_at || null,
    disabled_by: row.disabled_by || null,
    has_active_token: Boolean(row.token_created_at),
    token_created_at: row.token_created_at,
    token_last_used_at: row.token_last_used_at,
    fetch_count: Number(row.fetch_count || 0),
    last_fetched_at: row.last_fetched_at,
    spend_usd: Number(row.spend_usd || 0),
  }));
}

export async function authUserDisabled(email) {
  await ensureSchema();
  const result = await client.execute({
    sql: `SELECT 1 FROM auth_users WHERE email = ? AND disabled_at IS NOT NULL`,
    args: [normalizeEmail(email)],
  });
  return result.rows.length > 0;
}

// Returns false when no such user exists, so the caller can say so instead of reporting a change
// that did not happen. Re-disabling keeps the original disabled_at: it records when access ended.
export async function setAuthUserDisabled({ email, disabled, by }) {
  await ensureSchema();
  const changedAt = new Date().toISOString();
  const update = disabled
    ? {
      sql: `UPDATE auth_users SET disabled_at = COALESCE(disabled_at, ?), disabled_by = COALESCE(disabled_by, ?) WHERE email = ?`,
      args: [changedAt, normalizeEmail(by), normalizeEmail(email)],
    }
    : {
      sql: `UPDATE auth_users SET disabled_at = NULL, disabled_by = NULL WHERE email = ?`,
      args: [normalizeEmail(email)],
    };
  const [result] = await client.batch([update, dashboardRevisionUpdate(changedAt, " AND changes() > 0")]);
  return result.rowsAffected > 0;
}

export async function authenticateApiToken(rawToken) {
  const verified = verifyTokenPayload(rawToken);
  if (String(rawToken || "").startsWith("qrp.") && !verified) {
    return null;
  }
  const hashed = tokenHash(rawToken);
  // Signed tokens and legacy opaque tokens both remain revocable in the DB.
  // Keep the lookup and last-used touch in one network batch so every
  // authenticated read pays one database round trip instead of two.
  // A disabled person's token matches no row and is not touched: "last used" on the users page
  // must not show activity from someone who no longer has access.
  const usedAt = new Date().toISOString();
  const results = await client.batch([{
    sql: `
      SELECT t.token_hash, t.email, t.created_at, t.last_used_at
      FROM auth_api_tokens t
      LEFT JOIN auth_users u ON u.email = t.email
      WHERE t.token_hash = ? AND u.disabled_at IS NULL
    `,
    args: [hashed],
  }, {
    sql: `
      UPDATE auth_api_tokens SET last_used_at = ?
      WHERE token_hash = ?
        AND NOT EXISTS (
          SELECT 1 FROM auth_users u
          WHERE u.email = auth_api_tokens.email AND u.disabled_at IS NOT NULL
        )
    `,
    args: [usedAt, hashed],
  }], "write");
  const row = results[0].rows[0];
  if (!row) {
    return null;
  }
  return {
    email: row.email,
    created_at: row.created_at,
    last_used_at: usedAt,
  };
}

// The first policy refusal starts one fixed wait. Repeated refusals preserve its original timestamp;
// handing over auth completes and clears that cycle so the next request must queue again. A
// fair-share refusal is not a wait and opens no cycle: it lasts exactly as long as the user is over
// the cap, which the next request recomputes.
const COOLDOWN_REASONS = new Set(["contribution_cooldown"]);
const COOLDOWN_COMPLETION_REASONS = new Set(["served", "refreshed_current"]);

// The pool handing over a different account, as opposed to keeping the current one alive.
const NEW_ACCOUNT_REASON = "served";

// One round trip for everything the fetch gate needs: reporter freshness, reporter version, the
// last real serve, and the weighted premium split over the rolling window. Every subselect is a
// primary-key seek or a range seek on token_usage_15m_user_time_idx, so this stays cheap enough to
// run on every fetch-best call. The index is named (INDEXED BY) rather than left to the planner: a
// database with no ANALYZE statistics, which is what Turso gives us, chose the primary key and read
// the user's whole history to answer for seven days.
const PREMIUM_PLACEHOLDERS = PREMIUM_MODEL_IDS.map(() => "?").join(", ");

export const FETCH_POLICY_INPUTS_SQL = `
      SELECT
        (SELECT last_reported_at FROM token_usage_reporter_state WHERE hub_user_email = ?1) AS last_reported_at,
        (SELECT client_version FROM token_usage_reporter_state WHERE hub_user_email = ?1) AS client_version,
        (SELECT cooldown_started_at FROM auth_pool_user_fetch_stats WHERE requester_email = ?1) AS cooldown_started_at,
        (SELECT client_version FROM auth_pool_user_fetch_stats WHERE requester_email = ?1) AS fetch_client_version,
        (SELECT last_new_account_at FROM auth_pool_user_fetch_stats WHERE requester_email = ?1) AS last_new_account_at,
        (
          SELECT COALESCE(SUM(${MODEL_COST_SQL}), 0)
          FROM token_usage_15m INDEXED BY token_usage_15m_user_time_idx
          WHERE hub_user_email = ?1 AND bucket_start >= ?2
        ) AS total_cost,
        (
          SELECT COALESCE(SUM(${MODEL_COST_SQL}), 0)
          FROM token_usage_15m INDEXED BY token_usage_15m_user_time_idx
          WHERE hub_user_email = ?1 AND bucket_start >= ?2
            AND model_id IN (${PREMIUM_PLACEHOLDERS})
        ) AS premium_cost,
        -- Declining to upload an account is not declining to supply: the owner opted out of having a
        -- credential here, not out of the pool, and a policy that read "nothing uploaded" as
        -- "contributes nothing" would warn, cool down and finally refuse exactly the people who
        -- asked for privacy.
        (
          SELECT EXISTS (
            SELECT 1
            FROM auth_pool_entries e
            INNER JOIN auth_pool_quota_latest q
              ON e.source = q.source AND e.account_id = q.account_id
            WHERE e.uploader_email = ?1 AND ${HEALTHY_POOL_ENTRY_SQL}
          ) OR EXISTS (
            SELECT 1 FROM auth_pool_upload_exclusions WHERE owner_email = ?1
          ) OR EXISTS (
            SELECT 1 FROM auth_pool_owner_only_accounts WHERE owner_email = ?1
          )
        ) AS has_healthy_upload
    `;

export async function fetchPolicyInputs({ email, since }) {
  await ensureSchema();
  const normalizedEmail = normalizeEmail(email);
  const windowStart = String(since);
  const result = await client.execute({
    sql: FETCH_POLICY_INPUTS_SQL,
    args: [normalizedEmail, windowStart, ...PREMIUM_MODEL_IDS],
  });
  const row = result.rows[0] || {};
  return {
    lastReportAt: row.last_reported_at || null,
    clientVersion: row.client_version || null,
    cooldownStartedAt: row.cooldown_started_at || null,
    fetchClientVersion: row.fetch_client_version || null,
    lastNewAccountAt: row.last_new_account_at || null,
    totalCost: Number(row.total_cost || 0),
    premiumCost: Number(row.premium_cost || 0),
    hasHealthyUpload: Boolean(Number(row.has_healthy_upload || 0)),
  };
}

// Every user's priced spend on this source's pooled accounts over the window: the distribution the
// fair-share cap is cut from, and each user's standing against it, from one query so the two can
// never come from different arithmetic. Only pooled accounts count because only they are supply --
// the scarcity verdict measures the pool's accounts and nothing else, so spend on a personal account
// the pool never held is not a claim on what it is rationing. A user's own uploads DO count: their
// quota is in the supply everybody else is drawing on. The time index is named for the reason given at
// fetchPolicyInputs: left to itself the planner scans the whole table to answer for three days.
export const POOL_USER_COSTS_SQL = `
      SELECT t.hub_user_email AS email, SUM(${MODEL_COST_SQL}) AS cost
      FROM token_usage_15m t INDEXED BY token_usage_15m_time_idx
      WHERE t.provider = ? AND t.bucket_start >= ?
        AND EXISTS (
          SELECT 1 FROM auth_pool_entries e
          WHERE e.source = t.provider AND e.account_id = t.model_account_id
        )
        AND NOT EXISTS (
          SELECT 1 FROM auth_pool_owner_only_accounts p
          WHERE p.source = t.provider AND p.account_id = t.model_account_id
        )
      GROUP BY t.hub_user_email
    `;

export async function poolUserCosts({ source, since }) {
  await ensureSchema();
  const result = await client.execute({
    sql: POOL_USER_COSTS_SQL,
    args: [String(source), String(since)],
  });
  return result.rows.map((row) => ({ email: normalizeEmail(row.email), cost: Number(row.cost || 0) }));
}

// The fair-share verdict for one source, from the stored scarcity row and, only when that row says the
// pool is short, every user's spend. A healthy pool has no cap -- fairShareFromState returns null for
// it whatever anyone spent -- so the spend scan had nothing to feed there, and it was the biggest
// reader in the database: it ran on every fetch-best call and every Users page load while the pool had
// weeks of runway. `now` is an argument for the same reason it is everywhere in the policy layer.
export async function poolFairShare({ source, now = new Date() }) {
  const state = await poolScarcityState(source);
  const costs = scarcityFromState(state, { now }).scarce
    ? await poolUserCosts({ source, since: new Date(now.getTime() - SCARCITY_BURN_WINDOW_DAYS * 24 * 60 * 60 * 1000).toISOString() })
    : [];
  return { ...fairShareFromState(state, costs.map((row) => row.cost), { now }), costs };
}

// Recomputes each source's runway from observed burn and stores the verdict. Run from the probe
// worker, right after fresh quota snapshots land: the window function over days of quota events is
// far too heavy to run on every fetch, so the gate reads a single stored row instead.
export async function recomputePoolScarcity({ now = new Date(), horizonDays = SCARCITY_HORIZON_DAYS } = {}) {
  await ensureSchema();
  const nowMs = now instanceof Date ? now.getTime() : Date.parse(String(now));
  const burnSince = new Date(nowMs - SCARCITY_BURN_WINDOW_DAYS * 24 * 60 * 60 * 1000).toISOString();
  const horizonEnd = new Date(nowMs + horizonDays * 24 * 60 * 60 * 1000).toISOString();
  const computedAt = new Date(nowMs).toISOString();

  const burnRows = (await client.execute({
    sql: WEEKLY_BURN_SQL,
    args: [burnSince, computedAt],
  })).rows;

  // Only accounts the pool would actually hand out count as supply. Counting dead or Free entries
  // would inflate the runway and quietly switch enforcement off exactly when it is needed.
  const supplyRows = (await client.execute({
    sql: `
      SELECT q.source,
        SUM(COALESCE(q.one_week_remaining_percent, 0)) AS supply_now,
        ${UNLOCK_POINTS_SQL.replace("one_week_reset_at", "q.one_week_reset_at")} AS unlock
      FROM auth_pool_quota_latest q
      INNER JOIN auth_pool_entries e ON e.source = q.source AND e.account_id = q.account_id
      WHERE e.plan_name IS NOT 'Free' AND q.status = 'ok'
        AND NOT EXISTS (
          SELECT 1 FROM auth_pool_owner_only_accounts p
          WHERE p.source = e.source AND p.account_id = e.account_id
        )
      GROUP BY q.source
    `,
    args: [horizonEnd],
  })).rows;

  const burnBySource = new Map(burnRows.map((row) => [String(row.source), Number(row.burn || 0)]));
  const results = [];
  const statements = [];
  for (const row of supplyRows) {
    const source = String(row.source);
    const projection = projectScarcity({
      burnPoints: burnBySource.get(source) || 0,
      supplyNowPoints: Number(row.supply_now || 0),
      unlockPoints: Number(row.unlock || 0),
      horizonDays,
    });
    results.push({ source, computed_at: computedAt, ...projection });
    statements.push({
      sql: `
        INSERT INTO pool_scarcity_state (
          source, computed_at, burn_points_per_day, available_points,
          demand_points, runway_days, horizon_days, scarce
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source) DO UPDATE SET
          computed_at = excluded.computed_at,
          burn_points_per_day = excluded.burn_points_per_day,
          available_points = excluded.available_points,
          demand_points = excluded.demand_points,
          runway_days = excluded.runway_days,
          horizon_days = excluded.horizon_days,
          scarce = excluded.scarce
      `,
      args: [
        source,
        computedAt,
        projection.burn_points_per_day,
        projection.available_points,
        projection.demand_points,
        Number.isFinite(projection.runway_days) ? projection.runway_days : null,
        projection.horizon_days,
        projection.scarce ? 1 : 0,
      ],
    });
  }
  if (statements.length) {
    await client.batch(statements);
  }
  return results;
}

export async function poolScarcityState(source) {
  await ensureSchema();
  const result = await client.execute({
    sql: `SELECT * FROM pool_scarcity_state WHERE source = ?`,
    args: [String(source)],
  });
  const row = result.rows[0];
  return row ? { ...row, scarce: Boolean(Number(row.scarce)) } : null;
}
