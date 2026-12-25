import assert from "node:assert/strict";
import test from "node:test";
import { handleRequest, parseRoute, secretMatches, validateMessages } from "./worker.js";

const SECRET = "test-secret-not-real";

function mockEnv(overrides = {}) {
  const store = new Map();
  return {
    AI_SHARED_SECRET: SECRET,
    MODEL: "@cf/qwen/qwen3.8-27b",
    DAILY_CAP: "2",
    AI_RATE_PER_MIN: "10",
    LIMITS: {
      async get(k) { return store.get(k) ?? null; },
      async put(k, v) { store.set(k, v); },
    },
    AI: {
      calls: 0,
      async run(model, input) {
        this.calls++;
        assert.equal(model, "@cf/qwen/qwen3.8-27b");
        return { response: "<think>hidden</think>سلام! خوبم." };
      },
    },
    ...overrides,
  };
}

function req(body, secret = SECRET, path = "/ai/v1/chat/completions") {
  return new Request(`https://example.workers.dev${path}`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${secret}`,
    },
    body: JSON.stringify(body),
  });
}

const good = { model: "anything", messages: [{ role: "user", content: "سلام" }] };

test("valid request returns OpenAI shape, think stripped, model forced", async () => {
  const env = mockEnv();
  const res = await handleRequest(req(good), env);
  assert.equal(res.status, 200);
  const data = await res.json();
  assert.equal(data.choices[0].message.content, "سلام! خوبم.");
  assert.equal(data.model, "@cf/qwen/qwen3.8-27b");
  assert.equal(env.AI.calls, 1);
});

test("wrong or missing secret is 401 and model never called", async () => {
  const env = mockEnv();
  assert.equal((await handleRequest(req(good, "wrong"), env)).status, 401);
  assert.equal((await handleRequest(req(good, ""), env)).status, 401);
  assert.equal(env.AI.calls, 0);
});

test("unknown path 404, health ok", async () => {
  const env = mockEnv();
  assert.equal((await handleRequest(req(good, SECRET, "/nope"), env)).status, 404);
  const health = await handleRequest(
    new Request("https://example.workers.dev/health"), env);
  assert.equal(health.status, 200);
});

test("invalid messages rejected before model call", async () => {
  const env = mockEnv();
  for (const messages of [
    [], [{ role: "tool", content: "x" }], [{ role: "user", content: "" }],
    [{ role: "user", content: "x".repeat(16001) }],
  ]) {
    assert.equal((await handleRequest(req({ messages }), env)).status, 400);
  }
  assert.equal(env.AI.calls, 0);
  assert.ok(validateMessages(good.messages) === null);
});

test("daily cap returns 429 after cap", async () => {
  const env = mockEnv();
  const now = new Date("2026-12-25T12:00:00Z");
  assert.equal((await handleRequest(req(good), env, now)).status, 200);
  assert.equal((await handleRequest(req(good), env, now)).status, 200);
  const third = await handleRequest(req(good), env, now);
  assert.equal(third.status, 429);
  assert.equal(third.headers.get("Retry-After"), "3600");
  assert.equal(env.AI.calls, 2);
});

test("per-minute rate limit returns 429", async () => {
  const env = mockEnv({ AI_RATE_PER_MIN: "1", DAILY_CAP: "100" });
  const now = new Date("2026-12-25T12:00:00Z");
  assert.equal((await handleRequest(req(good), env, now)).status, 200);
  assert.equal((await handleRequest(req(good), env, now)).status, 429);
});

test("model failure is a clean 502 without content echo", async () => {
  const env = mockEnv({ AI: { async run() { throw new Error("boom سلام"); } } });
  const res = await handleRequest(req(good), env);
  assert.equal(res.status, 502);
  assert.ok(!(await res.text()).includes("سلام"));
});

test("secretMatches", async () => {
  assert.ok(await secretMatches("abc", "abc"));
  assert.ok(!(await secretMatches("abc", "abd")));
  assert.ok(!(await secretMatches("", "abc")));
});

test("thinking on by default, off only when explicitly false", async () => {
  const seen = [];
  const env = mockEnv({ AI: { calls: 0, async run(model, input) {
    this.calls++; seen.push(input); return { response: "ok" }; } } });
  await handleRequest(req(good), env);
  await handleRequest(req({ ...good, thinking: false }), env);
  assert.equal(seen[0].chat_template_kwargs.enable_thinking, true);
  assert.equal(seen[1].chat_template_kwargs.enable_thinking, false);
  assert.equal(seen[0].max_tokens, 4096);
});

// ---- Telegram proxy surface (/tg/...) ----

const tgKv = () => {
  const m = new Map();
  return {
    async get(k) { return m.get(k) ?? null; },
    async put(k, v) { m.set(k, v); },
  };
};
const tgEnv = (over = {}) => ({
  TG_SHARED_SECRET: "shared-secret-value",
  TELEGRAM_BOT_TOKEN: "123456:REALTOKEN",
  LIMITS: tgKv(),
  TG_RATE_PER_MIN: "600",
  ...over,
});
const tgReq = (path, init = {}) =>
  new Request(`https://worker.example${path}`, init);

test("tg: parseRoute method and file, rejects traversal", () => {
  assert.deepEqual(parseRoute("/tg/botabc/getMe"),
    { kind: "method", secret: "abc", method: "getMe" });
  assert.equal(parseRoute("/tg/file/botabc/photos/x.jpg").kind, "file");
  assert.equal(parseRoute("/tg/file/botabc/../x"), null);
  assert.equal(parseRoute("/tg/botabc/bad-method!"), null);
  assert.equal(parseRoute("/other"), null);
});

test("tg: wrong shared secret is 401 and never forwards", async () => {
  let called = false;
  const r = await handleRequest(
    tgReq("/tg/botwrong/getMe", { method: "POST", body: "{}" }), tgEnv(),
    new Date(), async () => { called = true; });
  assert.equal(r.status, 401);
  assert.equal(called, false);
});

test("tg: missing bot token secret is 503 after auth", async () => {
  const r = await handleRequest(
    tgReq("/tg/botshared-secret-value/getMe", { method: "POST", body: "{}" }),
    tgEnv({ TELEGRAM_BOT_TOKEN: undefined }));
  assert.equal(r.status, 503);
});

test("tg: forwards method with real token, body and content-type", async () => {
  let seen;
  const fetchFn = async (url, init) => {
    seen = { url, init };
    return new Response('{"ok":true,"result":{}}',
      { status: 200, headers: { "Content-Type": "application/json" } });
  };
  const r = await handleRequest(
    tgReq("/tg/botshared-secret-value/sendMessage", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: '{"chat_id":1,"text":"سلام"}',
    }), tgEnv(), new Date(), fetchFn);
  assert.equal(r.status, 200);
  assert.equal(seen.url,
    "https://api.telegram.org/bot123456:REALTOKEN/sendMessage");
  assert.equal(new TextDecoder().decode(seen.init.body),
    '{"chat_id":1,"text":"سلام"}');
});

test("tg: forwards file download path", async () => {
  let url;
  const fetchFn = async (u) => {
    url = u;
    return new Response("bytes", { status: 200 });
  };
  const r = await handleRequest(
    tgReq("/tg/file/botshared-secret-value/photos/x.jpg"),
    tgEnv(), new Date(), fetchFn);
  assert.equal(r.status, 200);
  assert.equal(url,
    "https://api.telegram.org/file/bot123456:REALTOKEN/photos/x.jpg");
});

test("tg: rate limit returns 429", async () => {
  const e = tgEnv({ TG_RATE_PER_MIN: "1" });
  const fetchFn = async () => new Response("{}", { status: 200 });
  const now = new Date();
  const mk = () => tgReq("/tg/botshared-secret-value/getMe",
    { method: "POST", body: "{}" });
  assert.equal((await handleRequest(mk(), e, now, fetchFn)).status, 200);
  assert.equal((await handleRequest(mk(), e, now, fetchFn)).status, 429);
});

test("tg: upstream failure is a clean 502 without secrets", async () => {
  const r = await handleRequest(
    tgReq("/tg/botshared-secret-value/getMe", { method: "POST", body: "{}" }),
    tgEnv(), new Date(), async () => { throw new Error("boom REALTOKEN"); });
  assert.equal(r.status, 502);
  assert.ok(!(await r.text()).includes("REALTOKEN"));
});

test("health reports both surfaces without secrets", async () => {
  const env = { ...mockEnv(), ...tgEnv() };
  const r = await handleRequest(
    new Request("https://example.workers.dev/health"), env);
  assert.equal(r.status, 200);
  const body = await r.text();
  assert.ok(body.includes('"telegram_configured":true'));
  assert.ok(!body.includes("REALTOKEN") && !body.includes(SECRET));
});

test("secrets are not interchangeable across surfaces", async () => {
  const env = { ...mockEnv(), ...tgEnv() };
  // TG secret must not open the AI surface
  assert.equal((await handleRequest(
    req(good, "shared-secret-value"), env)).status, 401);
  // AI secret must not open the Telegram surface
  const r = await handleRequest(
    tgReq(`/tg/bot${SECRET}/getMe`, { method: "POST", body: "{}" }),
    env, new Date(), async () => new Response("{}", { status: 200 }));
  assert.equal(r.status, 401);
});

test("tg abuse: non-allowlisted methods are 403 even with valid secret", async () => {
  let called = false;
  const fetchFn = async () => { called = true; return new Response("{}", { status: 200 }); };
  for (const method of ["setWebhook", "deleteWebhook", "banChatMember",
                        "unbanChatMember", "kickChatMember", "getChat",
                        "getChatMember", "promoteChatMember",
                        "restrictChatMember", "leaveChat", "closeChat",
                        "createChatInviteLink", "exportChatInviteLink",
                        "setChatTitle", "deleteChatPhoto", "getWebhookInfo",
                        "logOut", "close", "sendInvoice", "refundStarPayment"]) {
    const r = await handleRequest(
      tgReq(`/tg/botshared-secret-value/${method}`,
            { method: "POST", body: "{}" }),
      tgEnv(), new Date(), fetchFn);
    assert.equal(r.status, 403, method);
  }
  assert.equal(called, false);
});

test("tg: header secret with placeholder URL works, secret not in URL", async () => {
  let url;
  const fetchFn = async (u) => { url = u; return new Response("{}", { status: 200 }); };
  const r = await handleRequest(
    tgReq("/tg/botproxy/getMe", {
      method: "POST", body: "{}",
      headers: { "X-Bridge-Secret": "shared-secret-value" },
    }), tgEnv(), new Date(), fetchFn);
  assert.equal(r.status, 200);
  assert.ok(!url.includes("shared-secret-value"));
  // wrong header / missing header -> 401, never forwards
  for (const headers of [{ "X-Bridge-Secret": "wrong" }, {}]) {
    const bad = await handleRequest(
      tgReq("/tg/botproxy/getMe", { method: "POST", body: "{}", headers }),
      tgEnv(), new Date(), fetchFn);
    assert.equal(bad.status, 401);
  }
  // header form does not bypass the allowlist either
  const abuse = await handleRequest(
    tgReq("/tg/botproxy/setWebhook", {
      method: "POST", body: "{}",
      headers: { "X-Bridge-Secret": "shared-secret-value" },
    }), tgEnv(), new Date(), fetchFn);
  assert.equal(abuse.status, 403);
});

test("tg: every allowlisted daemon method forwards", async () => {
  const { ALLOWED_TG_METHODS } = await import("./worker.js");
  assert.equal(ALLOWED_TG_METHODS.size, 36);
  const fetchFn = async () => new Response("{}", { status: 200 });
  for (const method of ALLOWED_TG_METHODS) {
    const r = await handleRequest(
      tgReq(`/tg/botproxy/${method}`, {
        method: "POST", body: "{}",
        headers: { "X-Bridge-Secret": "shared-secret-value" },
      }), tgEnv(), new Date(), fetchFn);
    assert.equal(r.status, 200, method);
  }
});
