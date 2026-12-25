import assert from "node:assert/strict";
import test from "node:test";
import { handleRequest, secretMatches, validateMessages } from "./worker.js";

const SECRET = "test-secret-not-real";

function mockEnv(overrides = {}) {
  const store = new Map();
  return {
    SHARED_SECRET: SECRET,
    MODEL: "@cf/qwen/qwen3.8-27b",
    DAILY_CAP: "2",
    RATE_PER_MIN: "10",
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

function req(body, secret = SECRET, path = "/v1/chat/completions") {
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
  const env = mockEnv({ RATE_PER_MIN: "1", DAILY_CAP: "100" });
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

test("body size is enforced in UTF-8 bytes before message parsing", async () => {
  const env = mockEnv();
  // 90k CJK characters use fewer than 256k JS code units but more than
  // 256 KiB when encoded as UTF-8.
  const body = { messages: [{ role: "user", content: "漢".repeat(90000) }] };
  const response = await handleRequest(req(body), env);
  assert.equal(response.status, 413);
  assert.equal(env.AI.calls, 0);
});

test("KV failures fail closed with retryable 503 and do not call the model", async () => {
  const env = mockEnv({
    LIMITS: {
      async get() { throw new Error("KV unavailable"); },
      async put() { throw new Error("KV unavailable"); },
    },
  });
  const response = await handleRequest(req(good), env);
  assert.equal(response.status, 503);
  assert.equal(response.headers.get("Retry-After"), "60");
  assert.equal(env.AI.calls, 0);
});

test("per-minute cap is checked before daily usage is consumed", async () => {
  const store = new Map();
  const env = mockEnv({
    RATE_PER_MIN: "1",
    DAILY_CAP: "100",
    LIMITS: {
      async get(k) { return store.get(k) ?? null; },
      async put(k, v) { store.set(k, v); },
    },
  });
  const now = new Date("2026-12-25T12:00:00Z");
  assert.equal((await handleRequest(req(good), env, now)).status, 200);
  assert.equal((await handleRequest(req(good), env, now)).status, 429);
  assert.equal(store.get("day:2026-12-25"), "1");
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
