import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";

function makeElement() {
  const children = new Map();
  const listeners = {};
  return {
    hidden: false,
    innerHTML: "",
    textContent: "",
    value: "",
    disabled: false,
    listeners,
    setAttribute(name, value) { this[name] = value; },
    addEventListener(type, listener) { listeners[type] = listener; },
    click() { listeners.click?.(); },
    querySelector(selector) {
      if (!children.has(selector)) children.set(selector, makeElement());
      return children.get(selector);
    },
  };
}

async function usersHarness(initialPayload) {
  const html = await readFile(new URL("../users.html", import.meta.url), "utf8");
  const script = html.match(/<script>([\s\S]*)<\/script>/)?.[1];
  assert.ok(script, "users page inline script must exist");

  const elements = new Map();
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, makeElement());
    return elements.get(id);
  };
  let cookieValue = "quota_report_hub_token=test-token";
  const document = { getElementById: element };
  Object.defineProperty(document, "cookie", {
    get() { return cookieValue; },
    set(value) { cookieValue = value.includes("Max-Age=0") ? "" : value.split(";")[0]; },
  });
  const state = { payload: initialPayload };
  const context = vm.createContext({
    document,
    location: { protocol: "https:", origin: "https://hub.example", hash: "" },
    fetch: async () => ({ status: 200, json: async () => state.payload }),
    setInterval() {},
    setTimeout,
    clearTimeout,
    console,
  });
  vm.runInContext(script, context);
  await new Promise((resolve) => setImmediate(resolve));
  return {
    element,
    setPayload(payload) { state.payload = payload; },
    reload: () => vm.runInContext("load()", context),
  };
}

function rowCount(tbody) {
  return (tbody.innerHTML.match(/<tr/g) || []).length;
}

function samplePayload({ userCount, logCount }) {
  return {
    viewer_email: "viewer@example.com",
    generated_at: "2026-09-03T12:00:00Z",
    users: Array.from({ length: userCount }, (_, index) => ({
      email: `user${index}@example.com`,
      created_at: "2026-01-01T00:00:00Z",
      last_token_issued_at: new Date(Date.UTC(2026, 8, 3, 0, userCount - index)).toISOString(),
      has_active_token: true,
      token_last_used_at: null,
      fetch_count: 1,
      last_fetched_at: null,
    })),
    fetch_log: Array.from({ length: logCount }, (_, index) => ({
      fetched_at: new Date(Date.UTC(2026, 8, 3, 0, logCount - index)).toISOString(),
      requester_email: `requester${index}@example.com`,
      source: "codex",
      reason: "served",
      served_account_id: `acct-${index}`,
    })),
  };
}

test("pagination bars hide via the hidden attribute despite display:flex", async () => {
  const html = await readFile(new URL("../users.html", import.meta.url), "utf8");
  // display:flex on .pagination overrides the UA's [hidden]{display:none}; without this
  // guard a hidden bar still renders its Previous/Next buttons under an empty table.
  assert.match(html, /\.pagination\[hidden\] \{ display: none; \}/);
});

test("token holders and fetch log paginate twenty rows per page, newest first", async () => {
  const harness = await usersHarness(samplePayload({ userCount: 25, logCount: 45 }));

  const usersRows = harness.element("users-rows");
  const usersBar = harness.element("users-pagination");
  assert.equal(rowCount(usersRows), 20);
  assert.equal(usersBar.hidden, false);
  assert.equal(usersBar.querySelector("[data-range]").textContent, "Showing 1–20 of 25");
  assert.equal(usersBar.querySelector("[data-page-status]").textContent, "Page 1 of 2");
  // page 1 starts with the newest issuance (API order preserved, not re-sorted)
  assert.match(usersRows.innerHTML, /user0@example\.com/);
  assert.doesNotMatch(usersRows.innerHTML, /user24@example\.com/);

  const logRows = harness.element("log-rows");
  const logBar = harness.element("log-pagination");
  assert.equal(rowCount(logRows), 20);
  assert.equal(logBar.querySelector("[data-page-status]").textContent, "Page 1 of 3");
  assert.match(logRows.innerHTML, /requester0@example\.com/);
  assert.equal(logBar.querySelector("[data-page-prev]").disabled, true);
  assert.equal(logBar.querySelector("[data-page-next]").disabled, false);
});

test("next and previous move through fetch log pages and disable at the ends", async () => {
  const harness = await usersHarness(samplePayload({ userCount: 1, logCount: 45 }));
  const logRows = harness.element("log-rows");
  const logBar = harness.element("log-pagination");
  const next = logBar.querySelector("[data-page-next]");
  const prev = logBar.querySelector("[data-page-prev]");

  next.click();
  assert.equal(logBar.querySelector("[data-range]").textContent, "Showing 21–40 of 45");
  assert.equal(prev.disabled, false);

  next.click();
  assert.equal(logBar.querySelector("[data-range]").textContent, "Showing 41–45 of 45");
  assert.equal(rowCount(logRows), 5);
  assert.equal(next.disabled, true);

  prev.click();
  assert.equal(logBar.querySelector("[data-page-status]").textContent, "Page 2 of 3");

  // one page of users → the users bar stays hidden entirely
  assert.equal(harness.element("users-pagination").hidden, true);
});

test("a refresh that shrinks the data clamps the open page instead of stranding it", async () => {
  const harness = await usersHarness(samplePayload({ userCount: 1, logCount: 45 }));
  const logBar = harness.element("log-pagination");
  logBar.querySelector("[data-page-next]").click();
  logBar.querySelector("[data-page-next]").click();
  assert.equal(logBar.querySelector("[data-page-status]").textContent, "Page 3 of 3");

  harness.setPayload(samplePayload({ userCount: 1, logCount: 5 }));
  await harness.reload();
  assert.equal(logBar.querySelector("[data-page-status]").textContent, "Page 1 of 1");
  assert.equal(logBar.hidden, true);
  assert.equal(rowCount(harness.element("log-rows")), 5);
});

test("each token holder carries its pool spend, share, and which fair-share cap it is over", async () => {
  const harness = await usersHarness({
    viewer_email: "derek@stardust.ai",
    generated_at: "2026-09-17T12:00:00Z",
    spend_window_days: 7,
    fair_share_window_days: 3,
    fair_share: [
      { source: "codex", scarce: true, cap_usd: 25, over: [{ email: "derek@stardust.ai", spend_usd: 40 }] },
      { source: "claude", scarce: false, cap_usd: null, over: [] },
    ],
    users: [
      { email: "derek@stardust.ai", created_at: "2026-01-01T00:00:00Z", last_token_issued_at: "2026-09-01T00:00:00Z", has_active_token: true, token_last_used_at: null, fetch_count: 3, last_fetched_at: null, spend_usd: 60 },
      { email: "shawn@stardust.ai", created_at: "2026-01-01T00:00:00Z", last_token_issued_at: "2026-08-01T00:00:00Z", has_active_token: true, token_last_used_at: null, fetch_count: 2, last_fetched_at: null, spend_usd: 30 },
      { email: "quiet@stardust.ai", created_at: "2026-01-01T00:00:00Z", last_token_issued_at: "2026-07-01T00:00:00Z", has_active_token: true, token_last_used_at: null, fetch_count: 1, last_fetched_at: null, spend_usd: 10 },
    ],
    fetch_log: [{ fetched_at: "2026-09-17T11:00:00Z", requester_email: "derek@stardust.ai", source: "codex", reason: "fair_share_cap" }],
  });

  const rows = harness.element("users-rows").innerHTML;
  assert.match(rows, /\$60\.00/);
  // The hub decides who is over; the page only marks them, naming the source and the window.
  assert.match(rows, /60\.0% of team · over the codex fair cap \(3d\)/);
  assert.match(rows, /30\.0% of team<\/div>/);
  assert.match(rows, /10\.0% of team<\/div>/);

  assert.equal(harness.element("users-spend-header").textContent, "Pool Spend (7d)");
  const cards = harness.element("cards").innerHTML;
  assert.match(cards, /Pool spend · last 7d/);
  assert.match(cards, /\$100\.00/);
  assert.match(cards, /codex: cap \$25\.00 \/ 3d · 1 over/);
  assert.match(cards, /claude: no cap \(pool covers demand\)/);
  assert.match(harness.element("log-rows").innerHTML, /paused · over fair cap/);
});

test("disable controls render for admin viewers on non-admin rows only", async () => {
  const users = [
    { email: "owner@example.com", admin_role: "owner", last_token_issued_at: "2026-09-03T00:03:00Z" },
    { email: "active@example.com", admin_role: null, last_token_issued_at: "2026-09-03T00:02:00Z" },
    { email: "gone@example.com", admin_role: null, disabled_at: "2026-09-02T00:00:00Z", disabled_by: "owner@example.com", last_token_issued_at: "2026-09-03T00:01:00Z" },
  ];
  const harness = await usersHarness({ ...samplePayload({ userCount: 0, logCount: 0 }), viewer_admin_role: "admin", users });
  assert.doesNotMatch(harness.element("users-rows").innerHTML, /gone@example.com/);
  harness.element("toggle-disabled").click();
  const html = harness.element("users-rows").innerHTML;
  assert.equal((html.match(/data-set-disabled="true"/g) || []).length, 1);
  assert.match(html, /data-set-disabled="true" data-email="active@example.com"/);
  assert.match(html, /data-set-disabled="false" data-email="gone@example.com"/);
  assert.match(html, /disabled-mark/);

  harness.setPayload({ ...samplePayload({ userCount: 0, logCount: 0 }), viewer_admin_role: null, users: users.map(({ admin_role, ...user }) => user) });
  await harness.reload();
  const memberHtml = harness.element("users-rows").innerHTML;
  assert.doesNotMatch(memberHtml, /data-set-disabled/);
  assert.match(memberHtml, /disabled-mark/);
  harness.element("toggle-disabled").click();
  assert.doesNotMatch(harness.element("users-rows").innerHTML, /gone@example.com/);
});
