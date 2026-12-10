import test from "node:test";
import assert from "node:assert/strict";
import { stripRefreshToken, isStrippedRefreshToken } from "../lib/fetch-best.js";

test("stripRefreshToken replaces the codex refresh token with a well-formed placeholder", () => {
  const blob = JSON.stringify({ tokens: { access_token: "AT", refresh_token: "rt.1.REALSECRET", account_id: "x" }, last_refresh: "t" });
  const out = JSON.parse(stripRefreshToken(blob, "codex"));
  assert.equal(out.tokens.access_token, "AT");
  assert.notEqual(out.tokens.refresh_token, "rt.1.REALSECRET");
  assert.match(out.tokens.refresh_token, /^rt\.1\./); // present + well-formed, as codex requires
});

test("stripRefreshToken replaces the claude refresh token, keeping the access token", () => {
  const blob = JSON.stringify({ credentials: { claudeAiOauth: { accessToken: "AT", refreshToken: "RT_REALSECRET" } } });
  const out = JSON.parse(stripRefreshToken(blob, "claude"));
  assert.equal(out.credentials.claudeAiOauth.accessToken, "AT");
  assert.notEqual(out.credentials.claudeAiOauth.refreshToken, "RT_REALSECRET");
});

test("stripRefreshToken leaves malformed / null blobs untouched", () => {
  assert.equal(stripRefreshToken("not json", "codex"), "not json");
  assert.equal(stripRefreshToken(null, "codex"), null);
});

test("isStrippedRefreshToken detects hub placeholder RTs and ignores real ones", () => {
  const codexDummy = stripRefreshToken(JSON.stringify({ tokens: { refresh_token: "rt.1.REAL", access_token: "AT" } }), "codex");
  const claudeDummy = stripRefreshToken(JSON.stringify({ credentials: { claudeAiOauth: { refreshToken: "REAL", accessToken: "AT" } } }), "claude");
  assert.equal(isStrippedRefreshToken(codexDummy, "codex"), true);
  assert.equal(isStrippedRefreshToken(claudeDummy, "claude"), true);
  assert.equal(isStrippedRefreshToken(JSON.stringify({ tokens: { refresh_token: "rt.1.REALSECRET" } }), "codex"), false);
  assert.equal(isStrippedRefreshToken(JSON.stringify({ credentials: { claudeAiOauth: { refreshToken: "REAL" } } }), "claude"), false);
  assert.equal(isStrippedRefreshToken("not json", "codex"), false);
  assert.equal(isStrippedRefreshToken(null, "claude"), false);
  // Empty / whitespace / absent RT must ALSO count as stripped — the Claude Desktop app rewrites the
  // keychain credential access-token-only (refreshToken=""), and accepting that upload would wipe the
  // real pooled RT and leave the hub unable to refresh centrally.
  assert.equal(isStrippedRefreshToken(JSON.stringify({ credentials: { claudeAiOauth: { refreshToken: "", accessToken: "AT" } } }), "claude"), true);
  assert.equal(isStrippedRefreshToken(JSON.stringify({ credentials: { claudeAiOauth: { accessToken: "AT" } } }), "claude"), true);
  assert.equal(isStrippedRefreshToken(JSON.stringify({ credentials: { claudeAiOauth: { refreshToken: "   ", accessToken: "AT" } } }), "claude"), true);
  assert.equal(isStrippedRefreshToken(JSON.stringify({ tokens: { refresh_token: "", access_token: "AT" } }), "codex"), true);
  assert.equal(isStrippedRefreshToken(JSON.stringify({ tokens: { access_token: "AT" } }), "codex"), true);
});
