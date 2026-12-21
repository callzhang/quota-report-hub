import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createClient } from "@libsql/client";

import { PREMIUM_MODEL_IDS } from "../lib/model-tiers.js";
import { MIN_REPORTER_CLIENT_VERSION } from "../lib/premium-ratio.js";

// Turso bills every row a query reads, and an unindexed query reads the whole table. These two ran
// on every fetch-best call and scanned all of token_usage_15m (about 49K rows) to answer for the
// last 3 or 7 days (about 1K rows): 90% of the database's reads, which is what pushed the hub over
// the free plan's 500M rows a month. A fresh database has no ANALYZE statistics, exactly like
// production, so the plan asserted here is the one production gets.

async function loadDb() {
  const tempDir = mkdtempSync(join(tmpdir(), "qrh-read-plan-test-"));
  const previous = {
    url: process.env.TURSO_DATABASE_URL,
    token: process.env.TURSO_AUTH_TOKEN,
    encryption: process.env.AUTH_POOL_ENCRYPTION_KEY,
  };
  const url = `file:${join(tempDir, "plan.db")}`;
  process.env.TURSO_DATABASE_URL = url;
  process.env.TURSO_AUTH_TOKEN = "test-token";
  process.env.AUTH_POOL_ENCRYPTION_KEY = "0".repeat(64);
  const mod = await import(`../lib/db.js?read-plan=${Date.now()}-${Math.random()}`);
  await mod.ensureSchema();
  const sideClient = createClient({ url });
  return {
    mod,
    sideClient,
    cleanup() {
      sideClient.close();
      for (const [key, value] of [
        ["TURSO_DATABASE_URL", previous.url],
        ["TURSO_AUTH_TOKEN", previous.token],
        ["AUTH_POOL_ENCRYPTION_KEY", previous.encryption],
      ]) {
        if (value === undefined) delete process.env[key];
        else process.env[key] = value;
      }
      rmSync(tempDir, { recursive: true, force: true });
    },
  };
}

async function queryPlan(sideClient, sql, args) {
  const result = await sideClient.execute({ sql: `EXPLAIN QUERY PLAN ${sql}`, args });
  return result.rows.map((row) => String(row.detail));
}

test("poolUserCosts reads the window through the time index, not the whole table", async () => {
  const { mod, sideClient, cleanup } = await loadDb();
  try {
    const plan = await queryPlan(sideClient, mod.POOL_USER_COSTS_SQL, ["codex", "2026-09-18T00:00:00.000Z"]);
    assert.ok(
      plan.some((detail) => /^SEARCH t USING INDEX token_usage_15m_time_idx \(bucket_start>\?\)/.test(detail)),
      `expected a bucket_start range seek, got:\n${plan.join("\n")}`,
    );
    assert.ok(!plan.some((detail) => /^SCAN t/.test(detail)), `no full scan of token_usage_15m:\n${plan.join("\n")}`);
  } finally {
    cleanup();
  }
});

test("fetchPolicyInputs reads one user's window through a (user, time) index", async () => {
  const { mod, sideClient, cleanup } = await loadDb();
  try {
    const plan = await queryPlan(sideClient, mod.FETCH_POLICY_INPUTS_SQL, [
      "heavy@example.com",
      "2026-09-14T00:00:00.000Z",
      ...PREMIUM_MODEL_IDS,
    ]);
    const seeks = plan.filter((detail) =>
      /^SEARCH token_usage_15m USING INDEX token_usage_15m_user_time_idx \(hub_user_email=\? AND bucket_start>\?\)/.test(detail));
    assert.equal(seeks.length, 2, `total and premium cost should each seek the window:\n${plan.join("\n")}`);
    assert.ok(!plan.some((detail) => /^SCAN token_usage_15m/.test(detail)), `no scan of token_usage_15m:\n${plan.join("\n")}`);
  } finally {
    cleanup();
  }
});

function authJson(accountId) {
  return JSON.stringify({
    last_refresh: "2026-09-21T00:00:00.000Z",
    tokens: {
      account_id: `provider-${accountId}`,
      id_token: `x.${Buffer.from(JSON.stringify({ email: accountId })).toString("base64url")}.y`,
      access_token: `access-${accountId.replace(/\W/g, "-")}`,
      refresh_token: `rt.1.REAL-${accountId.replace(/\W/g, "-")}`,
    },
  });
}

async function seedHeavyUser(mod) {
  await mod.upsertAuthPoolEntry({ source: "codex", auth_json: authJson("pool@example.com"), uploader_email: "lender@example.com", reporter_name: "r", hostname: "h" });
  await mod.ingestTokenUsageBatch({
    hubUserEmail: "heavy@example.com",
    installationId: "install-1",
    batchId: "batch-1",
    clientVersion: MIN_REPORTER_CLIENT_VERSION,
    rows: [{
      bucket_start: "2026-09-21T00:00:00.000Z",
      provider: "codex",
      model_account_id: "pool@example.com",
      model_id: "gpt-5.6-sol",
      input_tokens: 1000,
      output_tokens: 100,
      cache_read_tokens: 800,
      cache_write_tokens: 0,
      reasoning_tokens: 0,
      total_tokens: 1100,
    }],
    receivedAt: "2026-09-21T01:00:00.000Z",
  });
}

async function seedScarcityState(sideClient, { scarce, computedAt }) {
  await sideClient.execute({
    sql: `INSERT INTO pool_scarcity_state (
            source, computed_at, burn_points_per_day, available_points,
            demand_points, runway_days, horizon_days, scarce
          ) VALUES ('codex', ?, 400, ?, 2800, ?, 7, ?)`,
    args: [computedAt, scarce ? 1400 : 5600, scarce ? 3.5 : 14, scarce ? 1 : 0],
  });
}

test("poolFairShare prices every user only while the pool is scarce", async () => {
  const { mod, sideClient, cleanup } = await loadDb();
  try {
    const now = new Date("2026-09-21T02:00:00.000Z");
    await seedHeavyUser(mod);

    // Not scarce: the cap is null whatever anyone spent, so the per-user spend scan has nothing to
    // feed. It was running on every fetch-best call anyway.
    await seedScarcityState(sideClient, { scarce: false, computedAt: now.toISOString() });
    const healthy = await mod.poolFairShare({ source: "codex", now });
    assert.equal(healthy.scarce, false);
    assert.equal(healthy.capUsd, null);
    assert.deepEqual(healthy.costs, []);

    await sideClient.execute(`UPDATE pool_scarcity_state SET scarce = 1, available_points = 1400, runway_days = 3.5`);
    const short = await mod.poolFairShare({ source: "codex", now });
    assert.equal(short.scarce, true);
    assert.equal(short.costs.length, 1);
    assert.equal(short.costs[0].email, "heavy@example.com");
    assert.ok(short.capUsd > 0 && short.capUsd < short.costs[0].cost, `a lone heavy user is cut to the supply ratio, got ${short.capUsd}`);

    // A verdict older than SCARCITY_STATE_MAX_AGE_HOURS is unknown, and unknown never enforces.
    const stale = await mod.poolFairShare({ source: "codex", now: new Date("2026-09-24T02:00:00.000Z") });
    assert.equal(stale.scarce, false);
    assert.deepEqual(stale.costs, []);
  } finally {
    cleanup();
  }
});

test("the spend scan runs only inside poolFairShare's scarce branch", async () => {
  const source = await readFile(new URL("../lib/db.js", import.meta.url), "utf8");
  const start = source.indexOf("export async function poolFairShare");
  assert.notEqual(start, -1, "poolFairShare must exist");
  const body = source.slice(start, source.indexOf("\nexport ", start + 1));
  assert.match(body, /\.scarce\s*\?\s*await poolUserCosts\(/, "poolUserCosts is gated on the scarcity verdict");

  // The two callers go through poolFairShare; neither may run the scan on its own again.
  for (const file of ["../api/auth/fetch-best.js", "../api/users.js"]) {
    const caller = await readFile(new URL(file, import.meta.url), "utf8");
    assert.doesNotMatch(caller, /poolUserCosts/, `${file} must use poolFairShare`);
    assert.match(caller, /poolFairShare\(/, `${file} must use poolFairShare`);
  }
});
