import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createClient } from "@libsql/client";
import { authPoolStatusPayload, statusPayload } from "../lib/reports.js";

function fakeAuthJson({ accountId, email, name = "Test User", plan = "team", lastRefresh = "2026-05-06T00:00:00Z", sid = null }) {
  const payload = Buffer.from(
    JSON.stringify({
      email,
      name,
      ...(sid ? { sid } : {}),
      "https://api.openai.com/auth": {
        chatgpt_plan_type: plan,
      },
    })
  ).toString("base64url");

  return JSON.stringify({
    last_refresh: lastRefresh,
    tokens: {
      account_id: accountId,
      id_token: `x.${payload}.y`,
      refresh_token: "rt.1.REALFIXTURETOKEN",
    },
  });
}

async function loadDbWithTempStore() {
  const tempDir = mkdtempSync(join(tmpdir(), "qrh-audit-test-"));
  const dbPath = join(tempDir, "audit.db");
  const previousUrl = process.env.TURSO_DATABASE_URL;
  const previousToken = process.env.TURSO_AUTH_TOKEN;
  const previousEncryptionKey = process.env.AUTH_POOL_ENCRYPTION_KEY;
  const previousTokenIssueKey = process.env.TOKEN_ISSUE_KEY;
  const previousAuthBlobStorageDir = process.env.AUTH_BLOB_STORAGE_DIR;
  process.env.TURSO_DATABASE_URL = `file:${dbPath}`;
  process.env.TURSO_AUTH_TOKEN = "test-token";
  process.env.AUTH_POOL_ENCRYPTION_KEY = "0".repeat(64);
  process.env.TOKEN_ISSUE_KEY = "test-token-issue-key-32-bytes!!!";
  try {
    const mod = await import(`../lib/db.js?ts=${Date.now()}`);
    const client = createClient({ url: process.env.TURSO_DATABASE_URL, authToken: process.env.TURSO_AUTH_TOKEN });
    return {
      mod,
      client,
      cleanup() {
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
        if (previousEncryptionKey === undefined) {
          delete process.env.AUTH_POOL_ENCRYPTION_KEY;
        } else {
          process.env.AUTH_POOL_ENCRYPTION_KEY = previousEncryptionKey;
        }
        if (previousTokenIssueKey === undefined) {
          delete process.env.TOKEN_ISSUE_KEY;
        } else {
          process.env.TOKEN_ISSUE_KEY = previousTokenIssueKey;
        }
        if (previousAuthBlobStorageDir === undefined) {
          delete process.env.AUTH_BLOB_STORAGE_DIR;
        } else {
          process.env.AUTH_BLOB_STORAGE_DIR = previousAuthBlobStorageDir;
        }
        rmSync(tempDir, { recursive: true, force: true });
      },
    };
  } catch (error) {
    rmSync(tempDir, { recursive: true, force: true });
    throw error;
  }
}

test("dashboard revision is singleton, monotonic, and changes only for visible writes", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    assert.deepEqual(await mod.dashboardRevision(), { revision: 0, updated_at: null });

    await mod.bumpDashboardRevision("2026-08-08T08:00:00Z");
    assert.deepEqual(await mod.dashboardRevision(), {
      revision: 1,
      updated_at: "2026-08-08T08:00:00Z",
    });

    const auth = {
      source: "codex",
      auth_json: fakeAuthJson({ accountId: "revision-provider", email: "revision@stardust.ai" }),
      uploader_email: "owner@stardust.ai",
      reporter_name: "owner@mac",
      hostname: "mac",
    };
    await mod.upsertAuthPoolEntry(auth);
    assert.equal((await mod.dashboardRevision()).revision, 2);
    await mod.upsertAuthPoolEntry(auth);
    assert.equal((await mod.dashboardRevision()).revision, 2, "deduplicated auth upload is a no-op");

    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "quota@gpu4",
      reported_at: "2026-08-08T08:01:00Z",
      account_id: "revision@stardust.ai",
      status: "ok",
      windows: { "5h": null, "1week": { remaining_percent: 80, reset_at: "2026-08-15T00:00:00Z" } },
    });
    assert.equal((await mod.dashboardRevision()).revision, 3);

    await mod.setFeatureFlag("disabled_refresh_token", true, "owner@stardust.ai");
    assert.equal((await mod.dashboardRevision()).revision, 4);
    await mod.setFeatureFlag("disabled_refresh_token", true, "owner@stardust.ai");
    assert.equal((await mod.dashboardRevision()).revision, 4, "unchanged flag is a no-op");

    await mod.recordPoolHealthSnapshot({
      captured_at: "2026-08-08T08:02:00Z",
      source: "codex",
      total: 1,
      ok_count: 1,
      hard_dead_count: 0,
      other_err_count: 0,
    });
    assert.equal((await mod.dashboardRevision()).revision, 5);

    await mod.recordAuthPoolFetch({
      requesterEmail: "viewer@stardust.ai",
      source: "codex",
      servedEntry: null,
      reason: "no_better_auth_available",
    });
    assert.equal((await mod.dashboardRevision()).revision, 6);

    await mod.upsertInvalidatedAuthState({
      source: "codex",
      accountId: "revision@stardust.ai",
      invalidatedAt: "2026-08-08T08:03:00Z",
      error: "auth invalidated (token_invalidated)",
    });
    assert.equal((await mod.dashboardRevision()).revision, 7);
    await mod.upsertInvalidatedAuthState({
      source: "codex",
      accountId: "revision@stardust.ai",
      invalidatedAt: "2026-08-08T08:03:00Z",
      error: "auth invalidated (token_invalidated)",
    });
    assert.equal((await mod.dashboardRevision()).revision, 7, "unchanged invalidation is a no-op");
    await mod.markInvalidatedAuthNotified({
      source: "codex",
      accountId: "revision@stardust.ai",
      notifiedAt: "2026-08-08T08:04:00Z",
    });
    assert.equal((await mod.dashboardRevision()).revision, 8);
    await mod.markInvalidatedAuthNotified({
      source: "codex",
      accountId: "revision@stardust.ai",
      notifiedAt: "2026-08-08T08:04:00Z",
    });
    assert.equal((await mod.dashboardRevision()).revision, 8, "unchanged notification is a no-op");
    await mod.clearInvalidatedAuthState({ source: "codex", accountId: "revision@stardust.ai" });
    assert.equal((await mod.dashboardRevision()).revision, 9);
    await mod.clearInvalidatedAuthState({ source: "codex", accountId: "revision@stardust.ai" });
    assert.equal((await mod.dashboardRevision()).revision, 9, "clearing absent invalidation is a no-op");

    const deleted = await mod.deleteAuthPoolEntry({ source: "codex", accountId: "revision@stardust.ai" });
    assert.equal(deleted.deleted, true);
    assert.equal((await mod.dashboardRevision()).revision, 10);
    await mod.deleteAuthPoolEntry({ source: "codex", accountId: "revision@stardust.ai" });
    assert.equal((await mod.dashboardRevision()).revision, 10, "deleting absent auth is a no-op");
  } finally {
    cleanup();
  }
});

test("concurrent identical feature flag writes increment dashboard revision once", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    assert.equal((await mod.dashboardRevision()).revision, 0);
    await Promise.all([
      mod.setFeatureFlag("disabled_refresh_token", true, "first@stardust.ai"),
      mod.setFeatureFlag("disabled_refresh_token", true, "second@stardust.ai"),
    ]);
    assert.equal(await mod.getFeatureFlag("disabled_refresh_token"), true);
    assert.equal((await mod.dashboardRevision()).revision, 1);
  } finally {
    cleanup();
  }
});

test("authPoolEntrySummaries excludes encrypted auth material for status reads", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: fakeAuthJson({
        accountId: "summary-provider",
        email: "summary@stardust.ai",
      }),
      uploader_email: "owner@stardust.ai",
      reporter_name: "owner@mac",
      hostname: "mac",
    });

    const summaries = await mod.authPoolEntrySummaries();
    assert.equal(summaries.length, 1);
    assert.equal(summaries[0].account_id, "summary@stardust.ai");
    assert.equal(Object.hasOwn(summaries[0], "encrypted_auth_json"), false);
    assert.equal(Object.hasOwn(summaries[0], "iv"), false);
    assert.equal(Object.hasOwn(summaries[0], "auth_tag"), false);
    assert.equal(Object.hasOwn(summaries[0], "auth_blob_key"), false);
  } finally {
    cleanup();
  }
});

test("latest quota preserves its window capture time after a later invalidation", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "quota@gpu4",
      reported_at: "2026-04-21T04:00:00Z",
      account_id: "acct-1",
      status: "ok",
      windows: {
        "5h": null,
        "1week": { remaining_percent: 60, reset_at: "2026-04-27T09:00:00Z" },
      },
    });
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "quota@gpu4",
      reported_at: "2026-04-21T04:15:00Z",
      account_id: "acct-1",
      status: "error",
      error: "auth invalidated (token_invalidated)",
      windows: { "5h": null, "1week": null },
    });

    const latest = await mod.authPoolQuotaLatestForEntry({ source: "codex", accountId: "acct-1" });
    assert.equal(latest.windows["1week"].captured_at, "2026-04-21T04:00:00Z");

    const payload = statusPayload([latest], "2026-04-21T04:30:00Z");
    assert.equal(payload.items[0].availability.historical_snapshot.captured_at, "2026-04-21T04:00:00Z");
  } finally {
    cleanup();
  }
});

test("upsertAuthPoolEntry stores encrypted auth payload in object storage when configured", async () => {
  const storageDir = mkdtempSync(join(tmpdir(), "qrh-auth-blob-store-"));
  const previousAuthBlobStorageDir = process.env.AUTH_BLOB_STORAGE_DIR;
  process.env.AUTH_BLOB_STORAGE_DIR = storageDir;
  const { mod, client, cleanup } = await loadDbWithTempStore();
  try {
    const authJson = fakeAuthJson({
      accountId: "stored-provider",
      email: "stored@stardust.ai",
    });
    await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: authJson,
      uploader_email: "owner@stardust.ai",
      reporter_name: "owner@mac",
      hostname: "mac",
    });

    const rows = (await client.execute(`
      SELECT encrypted_auth_json, iv, auth_tag, auth_blob_key
      FROM auth_pool_entries
    `)).rows;
    assert.equal(rows.length, 1);
    assert.equal(rows[0].encrypted_auth_json, null);
    assert.equal(rows[0].iv, null);
    assert.equal(rows[0].auth_tag, null);
    assert.match(rows[0].auth_blob_key, /^auth-pool\/codex\/stored%40stardust\.ai\//);

    const { decryptAuthJson } = await import(`../lib/auth-pool.js?ts=${Date.now()}`);
    const entry = await mod.authPoolEntry("codex", "stored@stardust.ai");
    assert.equal(await decryptAuthJson(entry), authJson);
  } finally {
    cleanup();
    if (previousAuthBlobStorageDir === undefined) {
      delete process.env.AUTH_BLOB_STORAGE_DIR;
    } else {
      process.env.AUTH_BLOB_STORAGE_DIR = previousAuthBlobStorageDir;
    }
    rmSync(storageDir, { recursive: true, force: true });
  }
});

test("authPoolFetchLog shows only the latest fetch per requester and source", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.recordAuthPoolFetch({
      requesterEmail: "Alice@Stardust.AI",
      source: "codex",
      servedEntry: {
        account_id: "acct-1",
        email: "shared@stardust.ai",
        uploader_email: "bob@stardust.ai",
        digest: "deadbeef",
      },
      reason: "served",
      currentAccountId: "acct-2",
      currentQuota: { five_h_remaining_percent: 12, one_week_remaining_percent: 80 },
    });
    await new Promise((resolve) => setTimeout(resolve, 5));
    await mod.recordAuthPoolFetch({
      requesterEmail: "alice@stardust.ai",
      source: "codex",
      servedEntry: null,
      reason: "no_better_auth_available",
      currentAccountId: null,
      currentQuota: null,
    });

    const log = await mod.authPoolFetchLog({ limit: 10 });
    assert.equal(log.length, 1);
    const [latest] = log;
    assert.equal(latest.reason, "no_better_auth_available");
    assert.equal(latest.served_account_id, null);
    assert.equal(latest.requester_email, "alice@stardust.ai");
    assert.equal(latest.current_five_h_remaining, null);
  } finally {
    cleanup();
  }
});

test("ensureSchema migrates auth_pool_entries primary key to preserve multiple sessions per account", async () => {
  const tempDir = mkdtempSync(join(tmpdir(), "qrh-old-pk-test-"));
  const dbPath = join(tempDir, "old-pk.db");
  const previousUrl = process.env.TURSO_DATABASE_URL;
  const previousToken = process.env.TURSO_AUTH_TOKEN;
  const previousEncryptionKey = process.env.AUTH_POOL_ENCRYPTION_KEY;
  const previousTokenIssueKey = process.env.TOKEN_ISSUE_KEY;
  process.env.TURSO_DATABASE_URL = `file:${dbPath}`;
  process.env.TURSO_AUTH_TOKEN = "test-token";
  process.env.AUTH_POOL_ENCRYPTION_KEY = "0".repeat(64);
  process.env.TOKEN_ISSUE_KEY = "test-token-issue-key-32-bytes!!!";
  const client = createClient({ url: process.env.TURSO_DATABASE_URL, authToken: process.env.TURSO_AUTH_TOKEN });
  try {
    await client.execute(`
      CREATE TABLE auth_pool_entries (
        source TEXT NOT NULL,
        account_id TEXT NOT NULL,
        email TEXT,
        name TEXT,
        plan_name TEXT,
        auth_last_refresh TEXT,
        digest TEXT NOT NULL,
        uploader_email TEXT,
        reporter_name TEXT,
        hostname TEXT,
        uploaded_at TEXT NOT NULL,
        encrypted_auth_json TEXT NOT NULL,
        iv TEXT NOT NULL,
        auth_tag TEXT NOT NULL,
        PRIMARY KEY (source, account_id)
      )
    `);
    const legacyAuthJson = fakeAuthJson({ accountId: "same-provider-id", email: "same@stardust.ai" });
    const { encryptAuthJson } = await import(`../lib/auth-pool.js?migration=${Date.now()}`);
    const encrypted = encryptAuthJson(legacyAuthJson);
    await client.execute({
      sql: `
        INSERT INTO auth_pool_entries (
          source, account_id, email, name, plan_name, auth_last_refresh, digest,
          uploader_email, reporter_name, hostname, uploaded_at, encrypted_auth_json, iv, auth_tag
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
      `,
      args: [
        "codex",
        "same@stardust.ai",
        "same@stardust.ai",
        "Same",
        "Team",
        "2026-05-06T00:00:00Z",
        "old-digest",
        "alice@stardust.ai",
        "alice@gpu4",
        "gpu4",
        "2026-05-06T00:00:00Z",
        encrypted.encrypted_auth_json,
        encrypted.iv,
        encrypted.auth_tag,
      ],
    });

    const mod = await import(`../lib/db.js?ts=${Date.now()}`);
    await mod.ensureSchema();
    const pk = (await client.execute(`PRAGMA table_info(auth_pool_entries)`)).rows
      .filter((row) => row.pk > 0)
      .sort((left, right) => Number(left.pk) - Number(right.pk))
      .map((row) => row.name);
    assert.deepEqual(pk, ["source", "account_id", "session_id"]);
    const migratedSummary = (await mod.authPoolEntrySummaries())[0];
    assert.equal(migratedSummary.has_refresh_token, null);
    const migratedStatus = authPoolStatusPayload([{
      ...migratedSummary,
      auth_expires_at: "2026-05-05T00:00:00Z",
    }], [{
      source: "codex", account_id: "same@stardust.ai", reported_at: "2026-05-04T23:30:00Z", status: "ok",
      windows: { "5h": null, "1week": { remaining_percent: 80, reset_at: "2026-05-13T00:00:00Z" } },
    }], "2026-05-05T00:30:00Z");
    assert.equal(migratedStatus.items[0].availability.reason, "refresh_recovery_unknown");

    await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: fakeAuthJson({
        accountId: "same-provider-id",
        email: "same@stardust.ai",
        lastRefresh: "2026-05-06T01:00:00Z",
        sid: "session-a",
      }),
      uploader_email: "bob@stardust.ai",
      reporter_name: "bob@mac",
      hostname: "mac",
    });
    const entries = (await mod.authPoolEntries()).filter((entry) => entry.account_id === "same@stardust.ai");
    assert.equal(entries.length, 1);
    assert.deepEqual(new Set(entries.map((entry) => entry.uploader_email)), new Set(["bob@stardust.ai"]));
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
    if (previousEncryptionKey === undefined) {
      delete process.env.AUTH_POOL_ENCRYPTION_KEY;
    } else {
      process.env.AUTH_POOL_ENCRYPTION_KEY = previousEncryptionKey;
    }
    if (previousTokenIssueKey === undefined) {
      delete process.env.TOKEN_ISSUE_KEY;
    } else {
      process.env.TOKEN_ISSUE_KEY = previousTokenIssueKey;
    }
    rmSync(tempDir, { recursive: true, force: true });
  }
});

test("identical re-upload repairs an unknown refresh capability marker exactly once", async () => {
  const { mod, client, cleanup } = await loadDbWithTempStore();
  try {
    const authJson = fakeAuthJson({ accountId: "repair-provider", email: "repair@stardust.ai" });
    await mod.upsertAuthPoolEntry({ source: "codex", auth_json: authJson, uploader_email: "owner@stardust.ai" });
    await client.execute(`UPDATE auth_pool_entries SET has_refresh_token = NULL`);
    const before = await mod.dashboardRevision();

    const repaired = await mod.upsertAuthPoolEntry({ source: "codex", auth_json: authJson, uploader_email: "owner@stardust.ai" });
    const afterRepair = await mod.dashboardRevision();
    const duplicate = await mod.upsertAuthPoolEntry({ source: "codex", auth_json: authJson, uploader_email: "owner@stardust.ai" });
    const afterDuplicate = await mod.dashboardRevision();

    assert.equal(repaired.deduplicated, true);
    assert.equal(repaired.has_refresh_token, true);
    assert.equal((await mod.authPoolEntrySummaries())[0].has_refresh_token, true);
    assert.equal(afterRepair.revision, before.revision + 1);
    assert.equal(duplicate.has_refresh_token, true);
    assert.equal(afterDuplicate.revision, afterRepair.revision);
  } finally {
    cleanup();
  }
});

test("upsertAuthPoolEntry records the latest uploader for later same-account uploads", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: fakeAuthJson({
        accountId: "provider-a",
        email: "shared@stardust.ai",
        lastRefresh: "2026-06-08T03:09:11Z",
        sid: "session-a",
      }),
      uploader_email: "owner@stardust.ai",
      reporter_name: "owner@mac",
      hostname: "owner-mac",
    });

    const update = await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: fakeAuthJson({
        accountId: "provider-a",
        email: "shared@stardust.ai",
        lastRefresh: "2026-06-09T01:03:13Z",
        sid: "session-a",
      }),
      uploader_email: "borrower@stardust.ai",
      reporter_name: "borrower@mac",
      hostname: "borrower-mac",
    });

    assert.equal(update.uploader_email, "borrower@stardust.ai");
    assert.equal(update.reporter_name, "borrower@mac");

    const entries = (await mod.authPoolEntries()).filter((entry) => entry.account_id === "shared@stardust.ai");
    assert.equal(entries.length, 1);
    assert.deepEqual(new Set(entries.map((entry) => entry.uploader_email)), new Set(["borrower@stardust.ai"]));
  } finally {
    cleanup();
  }
});

test("upsertAuthPoolEntry keeps the authenticated uploader instead of assigning the account user", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.issueApiToken("shared@stardust.ai");
    const entry = await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: fakeAuthJson({
        accountId: "provider-a",
        email: "shared@stardust.ai",
        lastRefresh: "2026-06-09T01:03:13Z",
        sid: "session-a",
      }),
      uploader_email: "borrower@stardust.ai",
      reporter_name: "borrower@mac",
      hostname: "borrower-mac",
    });

    assert.equal(entry.uploader_email, "borrower@stardust.ai");
  } finally {
    cleanup();
  }
});

test("upsertAuthPoolEntry does not replace the authenticated uploader with a mapped account alias", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.issueApiToken("shawn.hou@stardust.ai");
    const entry = await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: fakeAuthJson({
        accountId: "provider-a",
        email: "shawn.hou@preseen.ai",
        lastRefresh: "2026-06-09T01:03:13Z",
        sid: "session-a",
      }),
      uploader_email: "borrower@stardust.ai",
      reporter_name: "borrower@mac",
      hostname: "borrower-mac",
    });

    assert.equal(entry.uploader_email, "borrower@stardust.ai");
  } finally {
    cleanup();
  }
});

test("identical re-upload updates uploader and machine metadata exactly once", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    const authJson = fakeAuthJson({
      accountId: "same-provider",
      email: "same@stardust.ai",
      lastRefresh: "2026-06-09T01:03:13Z",
      sid: "session-a",
    });
    await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: authJson,
      uploader_email: "first@stardust.ai",
      reporter_name: "first@mac",
      hostname: "first-mac",
    });
    const before = await mod.dashboardRevision();

    const updated = await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: authJson,
      uploader_email: "derek@stardust.ai",
      reporter_name: "derek@new-mac",
      hostname: "new-mac",
    });
    const afterUpdate = await mod.dashboardRevision();
    const duplicate = await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: authJson,
      uploader_email: "derek@stardust.ai",
      reporter_name: "derek@new-mac",
      hostname: "new-mac",
    });
    const afterDuplicate = await mod.dashboardRevision();

    assert.equal(updated.deduplicated, true);
    assert.equal(updated.uploader_email, "derek@stardust.ai");
    assert.equal(updated.reporter_name, "derek@new-mac");
    assert.equal(updated.hostname, "new-mac");
    assert.equal(afterUpdate.revision, before.revision + 1);
    assert.equal(duplicate.uploader_email, "derek@stardust.ai");
    assert.equal(afterDuplicate.revision, afterUpdate.revision);
    const stored = (await mod.authPoolEntries()).find((entry) => entry.account_id === "same@stardust.ai");
    assert.equal(stored.uploader_email, "derek@stardust.ai");
    assert.equal(stored.reporter_name, "derek@new-mac");
    assert.equal(stored.hostname, "new-mac");
  } finally {
    cleanup();
  }
});

test("authPoolFetchLog can show raw repair auth events without requester dedupe", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.recordAuthPoolFetch({
      requesterEmail: "derek@stardust.ai",
      source: "codex",
      servedEntry: {
        account_id: "invalid@example.com",
        email: "invalid@example.com",
        uploader_email: "derek@stardust.ai",
        digest: "bad-digest",
      },
      reason: "repair_auth_returned",
      currentAccountId: "current@example.com",
      currentQuota: { five_h_remaining_percent: 1, one_week_remaining_percent: 1 },
    });
    await new Promise((resolve) => setTimeout(resolve, 5));
    await mod.recordAuthPoolFetch({
      requesterEmail: "derek@stardust.ai",
      source: "codex",
      servedEntry: null,
      reason: "no_better_auth_available",
      currentAccountId: "current@example.com",
      currentQuota: { five_h_remaining_percent: 1, one_week_remaining_percent: 1 },
    });

    const deduped = await mod.authPoolFetchLog({ limit: 10 });
    assert.equal(deduped.length, 1);
    assert.equal(deduped[0].reason, "no_better_auth_available");

    const raw = await mod.authPoolFetchLog({ limit: 10, dedupe: false });
    assert.equal(raw.length, 2);
    const repair = raw.find((row) => row.reason === "repair_auth_returned");
    assert.ok(repair);
    assert.equal(repair.served_account_id, "invalid@example.com");
    assert.equal(repair.served_uploader_email, "derek@stardust.ai");
  } finally {
    cleanup();
  }
});

test("authPoolRecentServedCounts counts only recent served replacements by source", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.recordAuthPoolFetch({
      requesterEmail: "alice@stardust.ai",
      source: "codex",
      servedEntry: {
        account_id: "shared-a",
        email: "shared-a@stardust.ai",
        uploader_email: "owner@stardust.ai",
        digest: "digest-a",
      },
      reason: "served",
    });
    await mod.recordAuthPoolFetch({
      requesterEmail: "bob@stardust.ai",
      source: "codex",
      servedEntry: {
        account_id: "shared-a",
        email: "shared-a@stardust.ai",
        uploader_email: "owner@stardust.ai",
        digest: "digest-a",
      },
      reason: "served",
    });
    await mod.recordAuthPoolFetch({
      requesterEmail: "carol@stardust.ai",
      source: "claude",
      servedEntry: {
        account_id: "shared-a",
        email: "shared-a@stardust.ai",
        uploader_email: "owner@stardust.ai",
        digest: "digest-a",
      },
      reason: "served",
    });
    await mod.recordAuthPoolFetch({
      requesterEmail: "derek@stardust.ai",
      source: "codex",
      servedEntry: {
        account_id: "shared-b",
        email: "shared-b@stardust.ai",
        uploader_email: "owner@stardust.ai",
        digest: "digest-b",
      },
      reason: "repair_auth_returned",
    });

    const counts = await mod.authPoolRecentServedCounts({
      source: "codex",
      since: "2000-01-01T00:00:00Z",
    });

    assert.deepEqual(counts, { "shared-a": 2 });
  } finally {
    cleanup();
  }
});

test("authPoolActiveAssignmentCounts counts each machine's latest installed auth", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.recordAuthPoolFetch({
      requesterEmail: "shared-token@stardust.ai",
      requesterId: "derek@gpu4",
      source: "codex",
      servedEntry: {
        account_id: "shared-a",
        email: "shared-a@stardust.ai",
        uploader_email: "owner@stardust.ai",
        digest: "digest-a",
      },
      reason: "served",
      currentAccountId: "old-a",
    });
    await new Promise((resolve) => setTimeout(resolve, 5));
    await mod.recordAuthPoolFetch({
      requesterEmail: "shared-token@stardust.ai",
      requesterId: "derek@gpu4",
      source: "codex",
      servedEntry: null,
      reason: "no_better_auth_available",
      currentAccountId: "shared-a",
      currentQuota: { five_h_remaining_percent: 80, one_week_remaining_percent: 80 },
    });
    await mod.recordAuthPoolFetch({
      requesterEmail: "shared-token@stardust.ai",
      requesterId: "derek@mac",
      source: "codex",
      servedEntry: {
        account_id: "shared-b",
        email: "shared-b@stardust.ai",
        uploader_email: "owner@stardust.ai",
        digest: "digest-b",
      },
      reason: "served",
    });

    const counts = await mod.authPoolActiveAssignmentCounts({
      source: "codex",
      since: "2000-01-01T00:00:00Z",
    });

    assert.deepEqual(counts, { "shared-a": 1, "shared-b": 1 });
  } finally {
    cleanup();
  }
});

test("authPoolActiveReporterCounts counts each reporter's latest quota account", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "derek@gpu4",
      reported_at: "2026-05-06T01:00:00Z",
      account_id: "old@example.com",
      status: "ok",
      windows: { "5h": { remaining_percent: 80 }, "1week": { remaining_percent: 80 } },
    });
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "derek@gpu4",
      reported_at: "2026-05-06T01:05:00Z",
      account_id: "current@example.com",
      status: "ok",
      windows: { "5h": { remaining_percent: 70 }, "1week": { remaining_percent: 70 } },
    });
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "mac",
      reporter_name: "derek@mac",
      reported_at: "2026-05-06T01:06:00Z",
      account_id: "current@example.com",
      status: "ok",
      windows: { "5h": { remaining_percent: 60 }, "1week": { remaining_percent: 60 } },
    });

    const counts = await mod.authPoolActiveReporterCounts({
      source: "codex",
      since: "2000-01-01T00:00:00Z",
    });

    assert.deepEqual(counts, { "current@example.com": 2 });
  } finally {
    cleanup();
  }
});

test("getInvalidatedUploaderEntry returns the owner's invalidated auth, preferring the current account", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: fakeAuthJson({ accountId: "provider-1", email: "invalid-a@example.com" }),
      uploader_email: "derek@stardust.ai",
    });
    await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: fakeAuthJson({ accountId: "provider-2", email: "invalid-b@example.com" }),
      uploader_email: "derek@stardust.ai",
    });
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "worker",
      reported_at: "2026-05-06T01:00:00Z",
      account_id: "invalid-a@example.com",
      status: "error",
      error: "auth invalidated (token_invalidated)",
      windows: { "5h": null, "1week": null },
    });
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "worker",
      reported_at: "2026-05-06T01:01:00Z",
      account_id: "invalid-b@example.com",
      status: "error",
      error: "auth invalidated (token_invalidated)",
      windows: { "5h": null, "1week": null },
    });

    const different = await mod.getInvalidatedUploaderEntry({
      source: "codex",
      uploaderEmail: "derek@stardust.ai",
      accountId: "current@example.com",
    });
    const matching = await mod.getInvalidatedUploaderEntry({
      source: "codex",
      uploaderEmail: "derek@stardust.ai",
      accountId: "invalid-b@example.com",
    });

    // Even when the requested account isn't one the owner has, we still hand back one
    // of their own invalidated auths so they can re-login it.
    assert.ok(different);
    assert.ok(["invalid-a@example.com", "invalid-b@example.com"].includes(different.account_id));
    // When the current account matches one of the owner's dead auths, that one is preferred.
    assert.equal(matching.account_id, "invalid-b@example.com");
  } finally {
    cleanup();
  }
});

// The latest quota row is whoever reported last, and a borrower's report names no plan: the hub
// files it under the owner's account by token fingerprint, and the plan lives on the credential.
// Judging the plan from that row made an owner's perfectly healthy upload read as "not a contributor"
// the moment anyone borrowed it (melody.xu, 2026-10-17: 10 of 19 pool entries were in this state),
// which cooled her fetches down and hid the account from the scarcity supply count.
test("an upload stays healthy and counted as supply when the latest report names no plan", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: fakeAuthJson({ accountId: "provider-1", email: "owner-plan@example.com", plan: "plus" }),
      uploader_email: "alice@stardust.ai",
    });
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "borrower-box",
      reporter_name: "bob@borrower-box",
      reported_at: "2026-05-06T01:00:00Z",
      account_id: "owner-plan@example.com",
      status: "ok",
      windows: {
        "5h": { remaining_percent: 80, reset_at: "2026-05-06T06:00:00Z" },
        "1week": { remaining_percent: 80, reset_at: "2026-05-13T01:00:00Z" },
      },
    });

    const since = "2026-05-01T00:00:00.000Z";
    assert.equal((await mod.fetchPolicyInputs({ email: "alice@stardust.ai", since })).hasHealthyUpload, true);
    const supply = await mod.recomputePoolScarcity({ now: new Date("2026-05-06T02:00:00Z") });
    assert.ok(supply.some((row) => row.source === "codex"), "the account must count toward codex supply");
  } finally {
    cleanup();
  }
});

async function projectClaudeScarcity(mod, samples, computedAt) {
  const email = "shared-claude@example.com";
  await mod.upsertAuthPoolEntry({
    source: "claude",
    auth_json: JSON.stringify({
      schema: "claude_credentials_v1",
      account_id: email,
      email,
      plan_name: "Max",
      credentials: { claudeAiOauth: { accessToken: "test-access-token", refreshToken: "test-refresh-token" } },
    }),
    uploader_email: "alice@stardust.ai",
  });
  for (const [hostname, reportedAt, remaining, resetAt] of samples) {
    await mod.upsertAuthPoolQuota({
      source: "claude",
      hostname,
      reporter_name: hostname,
      reported_at: reportedAt,
      account_id: email,
      status: "ok",
      windows: { "1week": { remaining_percent: remaining, reset_at: resetAt } },
    });
  }
  await mod.recomputePoolScarcity({ now: new Date(computedAt) });
  return mod.poolScarcityState("claude");
}

test("interleaved reports of one Claude weekly allowance do not inflate scarcity", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    // The two reporters used reset times one second apart in the 2026-11-29 incident.
    const apiReset = "2026-12-01T12:00:00Z";
    const cliReset = "2026-12-01T11:59:59Z";
    const state = await projectClaudeScarcity(mod, [
      ["api", "2026-11-27T00:00:00Z", 30, apiReset],
      ["cli", "2026-11-27T08:00:00Z", 17, cliReset],
      ["api", "2026-11-27T08:02:00Z", 27, apiReset],
      ["cli", "2026-11-27T08:04:00Z", 16, cliReset],
      ["api", "2026-11-27T08:06:00Z", 26, apiReset],
      ["cli", "2026-11-28T02:00:00Z", 0, cliReset],
    ], "2026-11-29T20:10:00Z");

    assert.equal(state.available_points, 100);
    assert.equal(state.demand_points, 70);
    assert.equal(state.scarce, false);
  } finally {
    cleanup();
  }
});

test("a Claude weekly reset preserves the real decline on each side", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    const oldReset = "2026-12-01T12:00:00Z";
    const newReset = "2026-12-08T12:00:00Z";
    const state = await projectClaudeScarcity(mod, [
      ["api", "2026-11-30T00:00:00Z", 80, oldReset],
      ["api", "2026-12-01T11:00:00Z", 0, oldReset],
      ["api", "2026-12-01T13:00:00Z", 95, newReset],
      ["cli", "2026-12-01T13:02:00Z", 0, oldReset],
      ["api", "2026-12-02T09:00:00Z", 25, newReset],
    ], "2026-12-02T10:00:00Z");

    assert.equal(state.available_points, 125);
    assert.equal(state.demand_points, 350);
    assert.equal(state.scarce, true);
  } finally {
    cleanup();
  }
});

test("a Free credential is not a contribution even when a report names another plan", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: fakeAuthJson({ accountId: "provider-2", email: "free-owner@example.com", plan: "free" }),
      uploader_email: "alice@stardust.ai",
    });
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "alice@gpu4",
      reported_at: "2026-05-06T01:00:00Z",
      account_id: "free-owner@example.com",
      status: "ok",
      plan_name: "Team",
      windows: {
        "5h": { remaining_percent: 80, reset_at: "2026-05-06T06:00:00Z" },
        "1week": { remaining_percent: 80, reset_at: "2026-05-13T01:00:00Z" },
      },
    });
    const since = "2026-05-01T00:00:00.000Z";
    assert.equal((await mod.fetchPolicyInputs({ email: "alice@stardust.ai", since })).hasHealthyUpload, false);
  } finally {
    cleanup();
  }
});

test("fetchPolicyInputs counts a healthy upload from any source as supplying the pool", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: fakeAuthJson({ accountId: "provider-1", email: "codex-only@example.com" }),
      uploader_email: "alice@stardust.ai",
    });
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "alice@gpu4",
      reported_at: "2026-05-06T01:00:00Z",
      account_id: "codex-only@example.com",
      status: "ok",
      plan_name: "Team",
      windows: {
        "5h": { remaining_percent: 80, reset_at: "2026-05-06T06:00:00Z" },
        "1week": { remaining_percent: 80, reset_at: "2026-05-13T01:00:00Z" },
      },
    });

    const since = "2026-05-01T00:00:00.000Z";
    // The pool takes either source, so either source counts as supplying it.
    const alice = await mod.fetchPolicyInputs({ email: "alice@stardust.ai", since });
    const bob = await mod.fetchPolicyInputs({ email: "bob@stardust.ai", since });
    assert.equal(alice.hasHealthyUpload, true);
    assert.equal(bob.hasHealthyUpload, false);

    // A drained account is still a contribution -- being drained is what a shared account is for.
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "alice@gpu4",
      reported_at: "2026-05-06T02:00:00Z",
      account_id: "codex-only@example.com",
      status: "ok",
      plan_name: "Team",
      windows: {
        "5h": { remaining_percent: 0, reset_at: "2026-05-06T06:00:00Z" },
        "1week": { remaining_percent: 0, reset_at: "2026-05-13T01:00:00Z" },
      },
    });
    assert.equal((await mod.fetchPolicyInputs({ email: "alice@stardust.ai", since })).hasHealthyUpload, true);

    // A dead login is not: the pool cannot lend it to anybody.
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "alice@gpu4",
      reported_at: "2026-05-06T03:00:00Z",
      account_id: "codex-only@example.com",
      status: "error",
      error: "auth invalidated (token_invalidated)",
      plan_name: "Team",
      windows: { "5h": null, "1week": null },
    });
    assert.equal((await mod.fetchPolicyInputs({ email: "alice@stardust.ai", since })).hasHealthyUpload, false);
  } finally {
    cleanup();
  }
});

test("authUsersList joins active tokens and fetch counts per user", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.issueApiToken("Alice@stardust.ai");
    await mod.issueApiToken("bob@stardust.ai");
    // Re-issue revokes Alice's first token but keeps the user row.
    await mod.issueApiToken("alice@stardust.ai");

    await mod.recordAuthPoolFetch({
      requesterEmail: "alice@stardust.ai",
      source: "codex",
      servedEntry: { account_id: "acct-x", email: null, uploader_email: null, digest: null },
      reason: "served",
    });
    await mod.recordAuthPoolFetch({
      requesterEmail: "alice@stardust.ai",
      source: "claude",
      servedEntry: null,
      reason: "no_better_auth_available",
    });
    await mod.recordAuthPoolFetch({
      requesterEmail: "bob@stardust.ai",
      source: "codex",
      servedEntry: { account_id: "acct-y", email: null, uploader_email: null, digest: null },
      reason: "served",
    });

    const users = await mod.authUsersList({ spendSince: "2026-05-01T00:00:00.000Z" });
    assert.equal(users.length, 2);
    const byEmail = Object.fromEntries(users.map((u) => [u.email, u]));

    assert.equal(byEmail["alice@stardust.ai"].fetch_count, 2);
    assert.equal(byEmail["alice@stardust.ai"].has_active_token, true);
    assert.ok(byEmail["alice@stardust.ai"].last_fetched_at, "alice should have a last_fetched_at");

    assert.equal(byEmail["bob@stardust.ai"].fetch_count, 1);
    assert.equal(byEmail["bob@stardust.ai"].has_active_token, true);
  } finally {
    cleanup();
  }
});

test("authUsersList prices each user's pool spend inside the demand-share window", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.issueApiToken("alice@stardust.ai");
    await mod.issueApiToken("bob@stardust.ai");

    const usage = (email, bucket, modelId, installation) => mod.ingestTokenUsageBatch({
      hubUserEmail: email,
      installationId: installation,
      batchId: `${installation}-${bucket}`,
      rows: [{
        bucket_start: bucket,
        provider: "codex",
        model_account_id: "ir@stardust.ai",
        model_id: modelId,
        input_tokens: 1_000_000,
        output_tokens: 0,
        cache_read_tokens: 0,
        cache_write_tokens: 0,
        reasoning_tokens: 0,
        total_tokens: 1_000_000,
      }],
      receivedAt: "2026-06-10T00:00:00.000Z",
    });

    // gpt-5.6-sol is $4.00 per 1M input tokens, so each of these rows is exactly $4.
    await usage("alice@stardust.ai", "2026-06-09T00:00:00.000Z", "gpt-5.6-sol", "alice-1");
    // Outside the window: the same spend, and it must not reach the column.
    await usage("alice@stardust.ai", "2026-06-01T00:00:00.000Z", "gpt-5.6-sol", "alice-2");
    // A model the pool does not pay for costs nothing, exactly as the gate prices it.
    await usage("bob@stardust.ai", "2026-06-09T00:00:00.000Z", "MiniMax-M2.5", "bob-1");

    const users = await mod.authUsersList({ spendSince: "2026-06-05T00:00:00.000Z" });
    const byEmail = Object.fromEntries(users.map((u) => [u.email, u]));
    assert.equal(byEmail["alice@stardust.ai"].spend_usd, 4);
    assert.equal(byEmail["bob@stardust.ai"].spend_usd, 0);
  } finally {
    cleanup();
  }
});

test("authUsersList refuses to run without the spend window it reports against", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await assert.rejects(() => mod.authUsersList({}), TypeError);
  } finally {
    cleanup();
  }
});

test("authUsersList collapses duplicate token rows for the same email", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.issueApiToken("derek@stardust.ai");
    const client = createClient({
      url: process.env.TURSO_DATABASE_URL,
      authToken: process.env.TURSO_AUTH_TOKEN,
    });
    await client.execute({
      sql: `
        INSERT INTO auth_api_tokens (token_hash, email, created_at, last_used_at)
        VALUES (?, ?, ?, ?)
      `,
      args: ["legacy-token-hash", "derek@stardust.ai", "2026-05-03T00:00:00Z", "2026-05-03T01:00:00Z"],
    });

    const users = await mod.authUsersList({ spendSince: "2026-05-01T00:00:00.000Z" });
    const derekUsers = users.filter((u) => u.email === "derek@stardust.ai");
    assert.equal(derekUsers.length, 1);
    assert.equal(derekUsers[0].has_active_token, true);
  } finally {
    cleanup();
  }
});

test("multiple api tokens for one email coexist (no auto-eviction on issue or use)", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    const first = await mod.issueApiToken("alice@stardust.ai");
    await new Promise((r) => setTimeout(r, 15)); // strictly later created_at
    const second = await mod.issueApiToken("alice@stardust.ai");

    // Using `second` does NOT revoke `first` — both keep working (guard + browser under one identity).
    assert.equal((await mod.authenticateApiToken(second.token)).email, "alice@stardust.ai");
    assert.equal((await mod.authenticateApiToken(first.token)).email, "alice@stardust.ai");
    assert.equal((await mod.authenticateOrUpgradeApiToken(first.token)).email, "alice@stardust.ai");
    assert.equal((await mod.authenticateOrUpgradeApiToken(second.token)).email, "alice@stardust.ai");
  } finally {
    cleanup();
  }
});

test("sendUnauthorized returns token invalidated payload", async () => {
  const previousUrl = process.env.TURSO_DATABASE_URL;
  const previousToken = process.env.TURSO_AUTH_TOKEN;
  const previousAllowedDomain = process.env.AUTH_ALLOWED_EMAIL_DOMAIN;
  process.env.TURSO_DATABASE_URL = "file:quota-report-hub-test.db";
  process.env.TURSO_AUTH_TOKEN = "test-token";
  process.env.AUTH_ALLOWED_EMAIL_DOMAIN = "preseen.ai";
  try {
    const { sendUnauthorized } = await import(`../lib/api-auth.js?ts=${Date.now()}`);
    const headers = {};
    let body = "";
    const res = {
      setHeader(name, value) {
        headers[name] = value;
      },
      end(value) {
        body = value;
      },
    };

    sendUnauthorized(res);

    assert.equal(res.statusCode, 401);
    assert.equal(headers["Content-Type"], "application/json; charset=utf-8");
    assert.deepEqual(JSON.parse(body), {
      ok: false,
      error: "token_invalidated",
      reason: "token_invalidated",
      allowed_domain: "preseen.ai",
      message: "Token invalid or expired. Request a new token by email and paste the latest one here.",
    });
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
    if (previousAllowedDomain === undefined) {
      delete process.env.AUTH_ALLOWED_EMAIL_DOMAIN;
    } else {
      process.env.AUTH_ALLOWED_EMAIL_DOMAIN = previousAllowedDomain;
    }
  }
});

test("invalidated auth notification state preserves first invalidated time and clears on recovery", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    const first = await mod.upsertInvalidatedAuthState({
      source: "codex",
      accountId: "acct-1",
      invalidatedAt: "2026-05-06T00:00:00Z",
      error: "auth invalidated (token_invalidated)",
    });
    assert.equal(first.first_invalidated_at, "2026-05-06T00:00:00Z");
    assert.equal(first.last_notified_at, null);

    await mod.markInvalidatedAuthNotified({
      source: "codex",
      accountId: "acct-1",
      notifiedAt: "2026-05-07T01:00:00Z",
    });

    const second = await mod.upsertInvalidatedAuthState({
      source: "codex",
      accountId: "acct-1",
      invalidatedAt: "2026-05-07T02:00:00Z",
      error: "auth invalidated (token_invalidated)",
    });
    assert.equal(second.first_invalidated_at, "2026-05-06T00:00:00Z");
    assert.equal(second.last_notified_at, "2026-05-07T01:00:00Z");

    await mod.clearInvalidatedAuthState({ source: "codex", accountId: "acct-1" });
    const third = await mod.upsertInvalidatedAuthState({
      source: "codex",
      accountId: "acct-1",
      invalidatedAt: "2026-05-08T00:00:00Z",
      error: "auth invalidated (token_invalidated)",
    });
    assert.equal(third.first_invalidated_at, "2026-05-08T00:00:00Z");
    assert.equal(third.last_notified_at, null);
  } finally {
    cleanup();
  }
});

test("upsertAuthPoolQuota tracks continuous invalidated episodes and clears them on recovery", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "worker",
      reported_at: "2026-05-06T00:00:00Z",
      account_id: "acct-invalid",
      status: "error",
      error: "auth invalidated (token_invalidated)",
      windows: { "5h": null, "1week": null },
    });
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "worker",
      reported_at: "2026-05-06T01:00:00Z",
      account_id: "acct-invalid",
      status: "error",
      error: "auth invalidated (token_invalidated)",
      windows: { "5h": null, "1week": null },
    });
    let states = await mod.authPoolInvalidatedNotifications();
    assert.equal(states.length, 1);
    assert.equal(states[0].first_invalidated_at, "2026-05-06T00:00:00Z");

    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "worker",
      reported_at: "2026-05-06T02:00:00Z",
      account_id: "acct-invalid",
      status: "ok",
      windows: { "5h": { remaining_percent: 80 }, "1week": { remaining_percent: 60 } },
    });
    states = await mod.authPoolInvalidatedNotifications();
    assert.equal(states.length, 0);

    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "worker",
      reported_at: "2026-05-06T03:00:00Z",
      account_id: "acct-invalid",
      status: "error",
      error: "auth invalidated (token_invalidated)",
      windows: { "5h": null, "1week": null },
    });
    states = await mod.authPoolInvalidatedNotifications();
    assert.equal(states.length, 1);
    assert.equal(states[0].first_invalidated_at, "2026-05-06T03:00:00Z");
  } finally {
    cleanup();
  }
});

test("upsertAuthPoolQuota records every probe event and keeps continuous invalidation state", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "github-actions",
      reporter_name: "worker",
      reported_at: "2026-05-06T00:00:00Z",
      account_id: "acct-history",
      status: "ok",
      windows: { "5h": { remaining_percent: 90 }, "1week": { remaining_percent: 80 } },
    });
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "github-actions",
      reporter_name: "worker",
      reported_at: "2026-05-06T01:00:00Z",
      account_id: "acct-history",
      status: "error",
      error: "auth failed (401 unauthorized)",
      windows: { "5h": null, "1week": null },
    });
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "github-actions",
      reporter_name: "worker",
      reported_at: "2026-05-06T02:00:00Z",
      account_id: "acct-history",
      status: "error",
      error: "auth invalidated (token_invalidated)",
      windows: { "5h": null, "1week": null },
    });

    const events = await mod.authPoolQuotaEvents({
      source: "codex",
      accountId: "acct-history",
      since: "2026-05-05T00:00:00Z",
      until: "2026-05-07T00:00:00Z",
      limit: 10,
    });
    assert.equal(events.length, 3);
    assert.deepEqual(
      events.map((event) => event.reported_at),
      ["2026-05-06T00:00:00.000Z", "2026-05-06T01:00:00.000Z", "2026-05-06T02:00:00.000Z"]
    );

    const states = await mod.authPoolInvalidatedNotifications();
    assert.equal(states.length, 1);
    assert.equal(states[0].first_invalidated_at, "2026-05-06T01:00:00Z");
    assert.equal(states[0].last_error, "auth invalidated (token_invalidated)");
  } finally {
    cleanup();
  }
});

test("authPoolQuotaEvents returns bounded chronological history for one exact account", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    const reports = [
      ["codex", "acct-history", "2026-08-07T07:59:59Z", 99],
      ["codex", "acct-history", "2026-08-07T08:00:00Z", 90],
      ["codex", "acct-history", "2026-08-07T09:00:00Z", 80],
      ["codex", "other-account", "2026-08-08T06:00:00Z", 70],
      ["claude", "acct-history", "2026-08-08T06:30:00Z", 60],
      ["codex", "acct-history", "2026-08-08T07:00:00Z", 50],
      ["codex", "acct-history", "2026-08-08T08:00:00Z", 40],
      ["codex", "acct-history", "2026-08-08T08:00:01Z", 30],
    ];
    for (const [source, accountId, reportedAt, remaining] of reports) {
      await mod.upsertAuthPoolQuota({
        source,
        hostname: "worker",
        reporter_name: "worker",
        reported_at: reportedAt,
        account_id: accountId,
        status: "ok",
        windows: { "5h": null, "1week": { remaining_percent: remaining } },
      });
    }

    const events = await mod.authPoolQuotaEvents({
      source: "codex",
      accountId: "acct-history",
      since: "2026-08-07T08:00:00Z",
      until: "2026-08-08T08:00:00Z",
      limit: 96,
    });

    assert.deepEqual(events.map((event) => event.reported_at), [
      "2026-08-07T08:00:00.000Z",
      "2026-08-07T09:00:00.000Z",
      "2026-08-08T07:00:00.000Z",
      "2026-08-08T08:00:00.000Z",
    ]);
    assert.ok(events.every((event) => event.source === "codex" && event.account_id === "acct-history"));
  } finally {
    cleanup();
  }
});

test("authPoolQuotaEvents keeps the newest 96 matching points in chronological order", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    const startMs = Date.parse("2026-08-07T12:00:00Z");
    const matchingReports = Array.from({ length: 100 }, (_, index) => ({
      reportedAt: new Date(startMs + index * 10 * 60 * 1000).toISOString(),
      remaining: 100 - index,
    }));
    const reports = [
      { source: "codex", accountId: "acct-history", reportedAt: "2026-08-07T07:59:59Z", remaining: 1000 },
      { source: "codex", accountId: "acct-history", reportedAt: "2026-08-07T08:00:00Z", remaining: 1003 },
      { source: "codex", accountId: "acct-history", reportedAt: "2026-08-08T08:00:00Z", remaining: 1004 },
      { source: "codex", accountId: "acct-history", reportedAt: "2026-08-08T08:00:01Z", remaining: 1005 },
      { source: "codex", accountId: "other-account", reportedAt: "2026-08-08T07:59:59Z", remaining: 1001 },
      { source: "claude", accountId: "acct-history", reportedAt: "2026-08-08T07:59:58Z", remaining: 1002 },
      ...matchingReports.map((report) => ({ source: "codex", accountId: "acct-history", ...report })),
    ];
    for (const report of reports) {
      await mod.upsertAuthPoolQuota({
        source: report.source,
        hostname: "worker",
        reporter_name: "worker",
        reported_at: report.reportedAt,
        account_id: report.accountId,
        status: "ok",
        windows: { "5h": null, "1week": { remaining_percent: report.remaining } },
      });
    }

    const events = await mod.authPoolQuotaEvents({
      source: "codex",
      accountId: "acct-history",
      since: "2026-08-07T08:00:00Z",
      until: "2026-08-08T08:00:00Z",
      limit: 999,
    });

    assert.equal(events.length, 96);
    assert.equal(events[0].reported_at, new Date(matchingReports[5].reportedAt).toISOString());
    assert.equal(events[0].windows["1week"].remaining_percent, matchingReports[5].remaining);
    assert.equal(events.at(-1).reported_at, "2026-08-08T08:00:00.000Z");
    assert.equal(events.at(-1).windows["1week"].remaining_percent, 1004);
    assert.deepEqual(
      events.map((event) => event.reported_at),
      [...matchingReports.slice(5).map((report) => new Date(report.reportedAt).toISOString()), "2026-08-08T08:00:00.000Z"],
    );
    assert.ok(events.every((event) => event.source === "codex" && event.account_id === "acct-history"));
  } finally {
    cleanup();
  }
});

test("upsertAuthPoolQuota treats claude authentication errors as invalidated auth", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.upsertAuthPoolQuota({
      source: "claude",
      hostname: "github-actions",
      reporter_name: "worker",
      reported_at: "2026-05-06T00:00:00Z",
      account_id: "claude-user@example.com",
      status: "error",
      error: "claude auth invalid (authentication_error)",
      windows: { "5h": null, "1week": null },
    });
    await mod.upsertAuthPoolQuota({
      source: "claude",
      hostname: "github-actions",
      reporter_name: "worker",
      reported_at: "2026-05-06T01:00:00Z",
      account_id: "claude-user@example.com",
      status: "error",
      error: "claude auth invalid (authentication_error)",
      windows: { "5h": null, "1week": null },
    });

    const states = await mod.authPoolInvalidatedNotifications();
    assert.equal(states.length, 1);
    assert.equal(states[0].source, "claude");
    assert.equal(states[0].account_id, "claude-user@example.com");
    assert.equal(states[0].first_invalidated_at, "2026-05-06T00:00:00Z");
    assert.equal(states[0].last_error, "claude auth invalid (authentication_error)");
  } finally {
    cleanup();
  }
});

test("deleteAuthPoolEntry removes entry, latest quota, and invalidated state", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    const authJson = JSON.stringify({
      last_refresh: "2026-05-06T00:00:00Z",
      tokens: {
        account_id: "acct-delete",
        id_token: "x.eyJlbWFpbCI6ICJkZWxldGVAZXhhbXBsZS5jb20iLCAibmFtZSI6ICJEZWxldGUiLCAiaHR0cHM6Ly9hcGkub3BlbmFpLmNvbS9hdXRoIjogeyJjaGF0Z3B0X3BsYW5fdHlwZSI6ICJ0ZWFtIn19.y",
        refresh_token: "rt.1.REALFIXTURETOKEN",
      },
    });
    await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: authJson,
      uploader_email: "derek@stardust.ai",
    });
    await mod.upsertAuthPoolQuota({
      source: "codex",
      hostname: "gpu4",
      reporter_name: "worker",
      reported_at: "2026-05-06T01:00:00Z",
      account_id: "delete@example.com",
      status: "error",
      error: "auth invalidated (token_invalidated)",
      windows: { "5h": null, "1week": null },
    });

    const result = await mod.deleteAuthPoolEntry({ source: "codex", accountId: "delete@example.com" });
    assert.equal(result.deleted, true);
    assert.equal(await mod.authPoolEntry("codex", "delete@example.com"), null);
    assert.equal((await mod.authPoolQuotaLatest()).filter((row) => row.account_id === "delete@example.com").length, 0);
    assert.equal((await mod.authPoolInvalidatedNotifications()).filter((row) => row.account_id === "delete@example.com").length, 0);
    assert.equal((await mod.authPoolQuotaEvents({
      source: "codex",
      accountId: "delete@example.com",
      since: "2026-05-05T00:00:00Z",
      until: "2026-05-07T00:00:00Z",
    })).length, 1);
  } finally {
    cleanup();
  }
});

test("feature flags default off, set, read back, and toggle", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    assert.equal(await mod.getFeatureFlag("disabled_refresh_token", false), false);
    await mod.setFeatureFlag("disabled_refresh_token", true, "derek@stardust.ai");
    assert.equal(await mod.getFeatureFlag("disabled_refresh_token", false), true);
    assert.equal((await mod.allFeatureFlags()).disabled_refresh_token, true);
    await mod.setFeatureFlag("disabled_refresh_token", false, "derek@stardust.ai");
    assert.equal(await mod.getFeatureFlag("disabled_refresh_token", false), false);
  } finally {
    cleanup();
  }
});

test("upsertAuthPoolEntry rejects a stripped (placeholder-RT) blob so it can't poison the pool", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    const dummyCodex = JSON.stringify({ tokens: { account_id: "x@stardust.ai", refresh_token: "rt.1." + "A".repeat(32), access_token: "AT" } });
    const codexResult = await mod.upsertAuthPoolEntry({ source: "codex", auth_json: dummyCodex, uploader_email: "x@stardust.ai" });
    assert.equal(codexResult.rejected, true);
    assert.equal(codexResult.reason, "stripped_refresh_token");

    const dummyClaude = JSON.stringify({ credentials: { claudeAiOauth: { refreshToken: "disabled-by-hub-refresh-token", accessToken: "AT" } } });
    const claudeResult = await mod.upsertAuthPoolEntry({ source: "claude", auth_json: dummyClaude, uploader_email: "x@stardust.ai" });
    assert.equal(claudeResult.rejected, true);
    assert.equal((await mod.dashboardRevision()).revision, 0, "rejected uploads must not change dashboard revision");
  } finally {
    cleanup();
  }
});

test("pool health snapshots record and read back in chronological order", async () => {
  const { mod, cleanup } = await loadDbWithTempStore();
  try {
    await mod.recordPoolHealthSnapshot({ captured_at: "2026-06-12T00:00:00Z", source: "codex", total: 10, ok_count: 7, hard_dead_count: 3, other_err_count: 0 });
    await mod.recordPoolHealthSnapshot({ captured_at: "2026-06-12T00:15:00Z", source: "codex", total: 10, ok_count: 8, hard_dead_count: 2, other_err_count: 0, skipped_count: 4, central_refresh_attempted: 2, central_refresh_ok: 1, central_refresh_rejected: 1 });
    const snaps = await mod.poolHealthSnapshots({ limit: 96 });
    assert.equal(snaps.length, 2);
    // poolHealthSnapshots returns oldest-first for charting
    assert.equal(snaps[0].captured_at, "2026-06-12T00:00:00Z");
    assert.equal(snaps[0].hard_dead_count, 3);
    assert.equal(snaps[1].ok_count, 8);
    assert.equal(snaps[0].skipped_count, 0);
    assert.equal(snaps[1].skipped_count, 4);
    assert.equal(snaps[1].central_refresh_ok, 1);
  } finally {
    cleanup();
  }
});

test("upsertAuthPoolEntry collapses the same account to one row (drops other sessions)", async () => {
  const { mod, client, cleanup } = await loadDbWithTempStore();
  try {
    const codexBlob = (sid) => JSON.stringify({
      tokens: {
        account_id: "acct-uuid",
        refresh_token: "rt.1.REAL" + sid,
        access_token: "AT" + sid,
        id_token: "h." + Buffer.from(JSON.stringify({ email: "u@stardust.ai", sid })).toString("base64url") + ".s",
      },
      last_refresh: sid === "B" ? "2026-06-13T02:00:00Z" : "2026-06-13T01:00:00Z",
    });
    await mod.upsertAuthPoolEntry({ source: "codex", auth_json: codexBlob("A"), uploader_email: "u@stardust.ai" });
    await mod.upsertAuthPoolEntry({ source: "codex", auth_json: codexBlob("B"), uploader_email: "u@stardust.ai" });
    const rows = (await client.execute({ sql: "SELECT session_id FROM auth_pool_entries WHERE source='codex' AND account_id='u@stardust.ai'" })).rows;
    assert.equal(rows.length, 1, "same account must collapse to one row");
  } finally {
    cleanup();
  }
});

test("deleteAuthPoolEntryRow deletes a single session row without cascading", async () => {
  const { mod, client, cleanup } = await loadDbWithTempStore();
  try {
    await mod.upsertAuthPoolEntry({
      source: "codex",
      auth_json: fakeAuthJson({ accountId: "x", email: "row@stardust.ai", sid: "sess-1" }),
      uploader_email: "row@stardust.ai",
    });

    // Read the actual session_id stored by upsertAuthPoolEntry rather than assuming.
    const { rows: sessionRows } = await client.execute({
      sql: `SELECT session_id FROM auth_pool_entries WHERE source='codex' AND account_id='row@stardust.ai'`,
    });
    assert.equal(sessionRows.length, 1, "precondition: one row inserted");
    const sessionId = sessionRows[0].session_id;

    const del = await mod.deleteAuthPoolEntryRow({ source: "codex", accountId: "row@stardust.ai", sessionId });
    assert.equal(del.deleted, true);

    const { rows: afterRows } = await client.execute({
      sql: `SELECT COUNT(*) AS cnt FROM auth_pool_entries WHERE source='codex' AND account_id='row@stardust.ai'`,
    });
    assert.equal(Number(afterRows[0].cnt), 0, "row must be gone after delete");

    const del2 = await mod.deleteAuthPoolEntryRow({ source: "codex", accountId: "row@stardust.ai", sessionId });
    assert.equal(del2.deleted, false, "second delete must be a no-op");
  } finally {
    cleanup();
  }
});

test("collapseAuthPoolSessions keeps only the newest row per account", async () => {
  const { mod, client, cleanup } = await loadDbWithTempStore();
  try {
    await mod.ensureSchema();
    const ins = async (sid, uploadedAt) => client.execute({
      sql: `INSERT INTO auth_pool_entries (source, account_id, session_id, email, digest, uploaded_at) VALUES ('codex','a@x.ai',?,?,'dummy',?)`,
      args: [sid, "a@x.ai", uploadedAt],
    });
    await ins("s1", "2026-06-01T00:00:00Z");
    await ins("s2", "2026-06-03T00:00:00Z");
    await ins("s3", "2026-06-02T00:00:00Z");
    const removed = await mod.collapseAuthPoolSessions();
    assert.equal(removed, 2);
    const rows = (await client.execute({ sql: "SELECT session_id FROM auth_pool_entries WHERE account_id='a@x.ai'" })).rows;
    assert.equal(rows.length, 1);
    assert.equal(rows[0].session_id, "s2");
  } finally {
    cleanup();
  }
});

test("collapseAuthPoolSessions bumps revision only when duplicate rows are removed", async () => {
  const { mod, client, cleanup } = await loadDbWithTempStore();
  try {
    assert.equal((await mod.dashboardRevision()).revision, 0);
    await client.execute({
      sql: `INSERT INTO auth_pool_entries (
        source, account_id, session_id, digest, uploaded_at
      ) VALUES (?, ?, ?, ?, ?), (?, ?, ?, ?, ?)`,
      args: [
        "codex", "duplicate@stardust.ai", "old", "old", "2026-08-08T07:00:00Z",
        "codex", "duplicate@stardust.ai", "new", "new", "2026-08-08T08:00:00Z",
      ],
    });

    assert.equal(await mod.collapseAuthPoolSessions(), 1);
    assert.equal((await mod.dashboardRevision()).revision, 1);
    assert.equal(await mod.collapseAuthPoolSessions(), 0);
    assert.equal((await mod.dashboardRevision()).revision, 1, "no removed rows is a no-op");
  } finally {
    cleanup();
  }
});
