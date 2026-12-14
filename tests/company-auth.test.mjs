import test from "node:test";
import assert from "node:assert/strict";
import {
  bearerTokenFromHeaders,
  companyEmailAllowed,
  adminEmails,
  normalizeEmail,
  signDashboardRevisionToken,
  signTokenPayload,
  sendAccessTokenEmail,
  sendAuthInvalidatedEmail,
  verifyDashboardRevisionToken,
  verifyTokenPayload,
} from "../lib/company-auth.js";

test("adminEmails reads ADMIN_EMAIL (comma-separated, normalized) for the one-time seed", () => {
  const previous = process.env.ADMIN_EMAIL;
  process.env.ADMIN_EMAIL = " Derek@Stardust.ai , boss@stardust.ai";
  try {
    assert.deepEqual(adminEmails(), ["derek@stardust.ai", "boss@stardust.ai"]);
  } finally {
    if (previous === undefined) delete process.env.ADMIN_EMAIL;
    else process.env.ADMIN_EMAIL = previous;
  }
});

test("normalizeEmail trims and lowercases", () => {
  assert.equal(normalizeEmail(" Derek@Stardust.ai "), "derek@stardust.ai");
});

test("companyEmailAllowed only permits company domain", () => {
  assert.equal(companyEmailAllowed("derek@stardust.ai"), true);
  assert.equal(companyEmailAllowed("derek@gmail.com"), false);
  assert.equal(companyEmailAllowed("external@example.com,nobody@stardust.ai"), false);
  assert.equal(companyEmailAllowed("external@example.com, nobody@stardust.ai"), false);
  assert.equal(companyEmailAllowed("nobody@stardust.ai\nother@stardust.ai"), false);
  assert.equal(companyEmailAllowed("<nobody@stardust.ai>"), false);
  assert.equal(companyEmailAllowed("@stardust.ai"), false);
  assert.equal(companyEmailAllowed("a..b@stardust.ai"), false);
  assert.equal(companyEmailAllowed("first.last+tag@stardust.ai"), true);
});

test("companyEmailAllowed respects AUTH_ALLOWED_EMAIL_DOMAIN override", () => {
  const previous = process.env.AUTH_ALLOWED_EMAIL_DOMAIN;
  process.env.AUTH_ALLOWED_EMAIL_DOMAIN = "preseen.ai";

  try {
    assert.equal(companyEmailAllowed("hello@preseen.ai"), true);
    assert.equal(companyEmailAllowed("hello@stardust.ai"), false);
  } finally {
    if (previous === undefined) {
      delete process.env.AUTH_ALLOWED_EMAIL_DOMAIN;
    } else {
      process.env.AUTH_ALLOWED_EMAIL_DOMAIN = previous;
    }
  }
});

test("bearerTokenFromHeaders extracts bearer token case-insensitively", () => {
  assert.equal(
    bearerTokenFromHeaders({ authorization: "Bearer qrp_example" }),
    "qrp_example"
  );
  assert.equal(
    bearerTokenFromHeaders({ Authorization: "bearer qrp_other" }),
    "qrp_other"
  );
  assert.equal(
    bearerTokenFromHeaders({}),
    ""
  );
});

test("dashboard revision tokens are signed, scoped, and expire", () => {
  const previousKey = process.env.TOKEN_ISSUE_KEY;
  process.env.TOKEN_ISSUE_KEY = "revision-ticket-test-key";
  try {
    const issuedAt = Date.parse("2026-08-08T08:00:00Z");
    const token = signDashboardRevisionToken("Member@Stardust.ai", issuedAt);
    assert.match(token, /^qrr\./);
    assert.deepEqual(
      verifyDashboardRevisionToken(token, issuedAt + 60_000),
      { email: "member@stardust.ai" }
    );
    assert.equal(verifyDashboardRevisionToken(`${token}tampered`, issuedAt + 60_000), null);
    assert.equal(verifyDashboardRevisionToken(token, issuedAt + 12 * 60 * 60 * 1000 + 1), null);
  } finally {
    if (previousKey === undefined) delete process.env.TOKEN_ISSUE_KEY;
    else process.env.TOKEN_ISSUE_KEY = previousKey;
  }
});

test("a signature of the wrong length is rejected as an invalid token, not thrown", () => {
  const previous = process.env.TOKEN_ISSUE_KEY;
  process.env.TOKEN_ISSUE_KEY = "test-token-issue-key-32-bytes!!!";
  try {
    const { token } = signTokenPayload("member@stardust.ai");
    assert.equal(verifyTokenPayload(token)?.email, "member@stardust.ai");
    const [prefix, payload] = token.split(".");
    // timingSafeEqual throws on unequal lengths; uncaught, that surfaced as a 503 "hub unavailable"
    // for what is simply a bad token, so a client was told to wait instead of to sign in again.
    assert.equal(verifyTokenPayload(`${prefix}.${payload}.short`), null);
    assert.equal(verifyTokenPayload("qrp.x.y"), null);
  } finally {
    if (previous === undefined) delete process.env.TOKEN_ISSUE_KEY;
    else process.env.TOKEN_ISSUE_KEY = previous;
  }
});

test("sendAuthInvalidatedEmail sends a compact HTML card through Mailgun", async () => {
  const previousEnv = {
    MAILGUN_API_KEY: process.env.MAILGUN_API_KEY,
    MAILGUN_DOMAIN: process.env.MAILGUN_DOMAIN,
    MAILGUN_FROM: process.env.MAILGUN_FROM,
  };
  const previousFetch = globalThis.fetch;
  let capturedRequest = null;
  process.env.MAILGUN_API_KEY = "test-key";
  process.env.MAILGUN_DOMAIN = "mg.example.com";
  process.env.MAILGUN_FROM = "hello@example.com";
  globalThis.fetch = async (url, options) => {
    capturedRequest = { url, options };
    return Response.json({ ok: true });
  };

  try {
    await sendAuthInvalidatedEmail({
      email: "owner@stardust.ai",
      entry: {
        source: "codex",
        email: "shared<acct>@stardust.ai",
        plan_name: "Team",
      },
      invalidatedSince: "2026-05-06T11:00:00Z",
    });

    assert.equal(capturedRequest.url, "https://api.mailgun.net/v3/mg.example.com/messages");
    const fields = Object.fromEntries(capturedRequest.options.body.entries());
    assert.equal(fields.to, "owner@stardust.ai");
    assert.equal(fields.subject, "Quota Report Hub: codex auth needs login");
    assert.match(fields.html, /^<!doctype html>/);
    assert.match(fields.html, /max-width:560px/);
    assert.match(fields.html, /codex login required/);
    assert.match(fields.html, /shared&lt;acct&gt;@stardust\.ai/);
    assert.match(fields.html, /This reminder is sent at most once per 24 hours/);
    assert.match(fields.text, /Please log in again/);
  } finally {
    for (const [name, value] of Object.entries(previousEnv)) {
      if (value === undefined) {
        delete process.env[name];
      } else {
        process.env[name] = value;
      }
    }
    globalThis.fetch = previousFetch;
  }
});

test("sendAccessTokenEmail uses the shared HTML card template", async () => {
  const previousEnv = {
    MAILGUN_API_KEY: process.env.MAILGUN_API_KEY,
    MAILGUN_DOMAIN: process.env.MAILGUN_DOMAIN,
    MAILGUN_FROM: process.env.MAILGUN_FROM,
  };
  const previousFetch = globalThis.fetch;
  let capturedRequest = null;
  process.env.MAILGUN_API_KEY = "test-key";
  process.env.MAILGUN_DOMAIN = "mg.example.com";
  process.env.MAILGUN_FROM = "hello@example.com";
  globalThis.fetch = async (url, options) => {
    capturedRequest = { url, options };
    return Response.json({ ok: true });
  };

  try {
    await sendAccessTokenEmail({
      email: "owner@stardust.ai",
      token: "qrp.payload.signature",
    });

    const fields = Object.fromEntries(capturedRequest.options.body.entries());
    assert.equal(fields.to, "owner@stardust.ai");
    assert.equal(fields.subject, "Quota Report Hub access token");
    // Same shell as the reminder email
    assert.match(fields.html, /^<!doctype html>/);
    assert.match(fields.html, /max-width:560px/);
    assert.match(fields.html, /Your access token/);
    // Token is rendered in the highlighted code block, and kept secret
    assert.match(fields.html, /Personal access token/);
    assert.match(fields.html, /qrp\.payload\.signature/);
    assert.match(fields.html, /Keep it secret/);
    assert.match(fields.text, /qrp\.payload\.signature/);
    // Old bare markup is gone
    assert.doesNotMatch(fields.html, /<pre>/);
  } finally {
    for (const [name, value] of Object.entries(previousEnv)) {
      if (value === undefined) {
        delete process.env[name];
      } else {
        process.env[name] = value;
      }
    }
    globalThis.fetch = previousFetch;
  }
});
