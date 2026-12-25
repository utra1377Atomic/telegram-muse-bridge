// telegram-bridge — ONE Worker for both bridge proxies.
//
// /ai/v1/chat/completions  OpenAI-compatible Workers AI fast path.
//   The model is called through the internal AI binding (env.AI),
//   which needs no Cloudflare API token anywhere. The daemon holds
//   only AI_SHARED_SECRET: random, single-purpose, revocable; its
//   compromise costs only this Worker's capped free AI quota.
//
// /tg/bot<secret>/<method> and /tg/file/bot<secret>/<file_path>
//   Telegram Bot API proxy. The real bot token lives ONLY as the
//   TELEGRAM_BOT_TOKEN Worker secret (set by the owner in the
//   Cloudflare dashboard). The daemon sends TG_SHARED_SECRET in the
//   token position; the Worker forwards to api.telegram.org with
//   the real token. Compromise of TG_SHARED_SECRET costs only this
//   bot's API access until rotated — not a Cloudflare credential.
//
// The two shared secrets are deliberately distinct: leaking one
// does not grant the other surface. Bindings: AI, LIMITS (KV rate
// counters, ai:/tg: key prefixes), AI_SHARED_SECRET,
// TG_SHARED_SECRET, TELEGRAM_BOT_TOKEN (secrets), MODEL, DAILY_CAP,
// AI_RATE_PER_MIN, TG_RATE_PER_MIN (plain text).
// Message content and tokens are never logged or echoed.

const DEFAULT_MODEL = "@cf/qwen/qwen3.8-27b";
const MAX_MESSAGES = 40;
const MAX_MESSAGE_CHARS = 16000;
const MAX_TOTAL_CHARS = 64000;
const MAX_BODY_BYTES = 262144;
const ROLES = new Set(["system", "user", "assistant"]);

function json(status, obj, extraHeaders = {}) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "Content-Type": "application/json", ...extraHeaders },
  });
}

function errorJson(status, message, type = "invalid_request_error", extra = {}) {
  return json(status, { error: { message, type, code: null } }, extra);
}

async function sha256(text) {
  return new Uint8Array(
    await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)),
  );
}

// Constant-time comparison over digests, so length/content of the
// presented secret leaks nothing through timing.
export async function secretMatches(presented, expected) {
  if (!presented || !expected) return false;
  const [a, b] = await Promise.all([sha256(presented), sha256(expected)]);
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
  return diff === 0;
}

export function validateMessages(messages) {
  if (!Array.isArray(messages) || messages.length === 0) {
    return "messages must be a non-empty array";
  }
  if (messages.length > MAX_MESSAGES) return "too many messages";
  let total = 0;
  for (const m of messages) {
    if (!m || typeof m !== "object") return "message must be an object";
    if (!ROLES.has(m.role)) return "unsupported role";
    if (typeof m.content !== "string" || m.content.length === 0) {
      return "content must be a non-empty string";
    }
    if (m.content.length > MAX_MESSAGE_CHARS) return "message too long";
    total += m.content.length;
    if (total > MAX_TOTAL_CHARS) return "conversation too long";
  }
  return null;
}

function clampInt(value, fallback, min, max) {
  const n = Number.parseInt(value, 10);
  if (!Number.isFinite(n)) return fallback;
  return Math.min(max, Math.max(min, n));
}

// KV counters are approximate (eventual consistency, read-modify-write
// races): they are a quota brake, not an exact ledger. The daemon's
// own persistent daily cap remains the primary limit.
async function bumpCounter(kv, key, cap, ttlSeconds) {
  const current = Number.parseInt((await kv.get(key)) || "0", 10) || 0;
  if (current >= cap) return false;
  await kv.put(key, String(current + 1), { expirationTtl: ttlSeconds });
  return true;
}

export function extractText(result) {
  if (!result || typeof result !== "object") return "";
  if (typeof result.response === "string") return result.response;
  const choice = Array.isArray(result.choices) ? result.choices[0] : null;
  const content = choice && choice.message ? choice.message.content : null;
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content
      .filter((p) => p && p.type === "text" && typeof p.text === "string")
      .map((p) => p.text)
      .join("");
  }
  return "";
}

export async function handleAiRequest(request, env, now = new Date()) {
  if (request.method !== "POST") {
    return errorJson(405, "method not allowed");
  }
  if (!env.AI_SHARED_SECRET || !env.AI || !env.LIMITS) {
    return errorJson(500, "worker is not configured", "server_error");
  }
  const auth = request.headers.get("Authorization") || "";
  const presented = auth.startsWith("Bearer ") ? auth.slice(7).trim() : "";
  if (!(await secretMatches(presented, env.AI_SHARED_SECRET))) {
    return errorJson(401, "unauthorized", "authentication_error");
  }
  const raw = await request.text();
  if (raw.length > MAX_BODY_BYTES) return errorJson(413, "body too large");
  let body;
  try {
    body = JSON.parse(raw);
  } catch {
    return errorJson(400, "invalid JSON");
  }
  const invalid = validateMessages(body && body.messages);
  if (invalid) return errorJson(400, invalid);
  if (body.stream) return errorJson(400, "streaming is not supported");

  const dailyCap = clampInt(env.DAILY_CAP, 400, 1, 100000);
  const ratePerMin = clampInt(env.AI_RATE_PER_MIN, 20, 1, 10000);
  const day = now.toISOString().slice(0, 10);
  const minute = now.toISOString().slice(0, 16);
  const [minOk, dayOk] = await Promise.all([
    bumpCounter(env.LIMITS, `ai:min:${minute}`, ratePerMin, 180),
    bumpCounter(env.LIMITS, `ai:day:${day}`, dailyCap, 172800),
  ]);
  if (!minOk) {
    return errorJson(429, "rate limit exceeded", "rate_limit_error", {
      "Retry-After": "60",
    });
  }
  if (!dayOk) {
    return errorJson(429, "daily cap exceeded", "rate_limit_error", {
      "Retry-After": "3600",
    });
  }

  const model = env.MODEL || DEFAULT_MODEL;
  const maxTokens = clampInt(body.max_tokens, 4096, 1, 4096);
  let temperature = Number(body.temperature);
  if (!Number.isFinite(temperature)) temperature = 0.7;
  temperature = Math.min(2, Math.max(0, temperature));

  let result;
  try {
    result = await env.AI.run(model, {
      messages: body.messages.map((m) => ({ role: m.role, content: m.content })),
      max_tokens: maxTokens,
      temperature,
      // Thinking is ON by default: speed must not be bought with
      // answer quality. The daemon explicitly sends thinking:false
      // only for simple short asks where it measured no loss.
      chat_template_kwargs: {
        enable_thinking: body.thinking !== false,
      },
    });
  } catch {
    // No content, no secret, no upstream detail in logs or response.
    return errorJson(502, "model call failed", "server_error");
  }
  const text = extractText(result)
    .replace(/^\s*<think>[\s\S]*?<\/think>\s*/, "")
    .trim();
  if (!text) return errorJson(502, "model returned empty text", "server_error");
  return json(200, {
    id: `chatcmpl-${crypto.randomUUID()}`,
    object: "chat.completion",
    created: Math.floor(now.getTime() / 1000),
    model,
    choices: [
      {
        index: 0,
        message: { role: "assistant", content: text },
        finish_reason: "stop",
      },
    ],
    usage: (result && result.usage) || null,
  });
}

// ---- Telegram Bot API proxy (/tg/...) ----

const METHOD_RE = /^[A-Za-z][A-Za-z0-9_]{1,63}$/;
const TG_MAX_BODY_BYTES = 64 * 1024 * 1024; // Bot API upload ceiling

// Exact allowlist of Bot API methods the daemon actually calls
// (extracted from daemon.py). Anything else — setWebhook,
// deleteWebhook, banChatMember, getChat, ... — is 403 even with a
// valid TG_SHARED_SECRET, so a leaked shared secret cannot be
// turned into full bot control. Keep in sync with daemon.py; the
// abuse tests in worker.test.mjs pin the dangerous exclusions.
export const ALLOWED_TG_METHODS = new Set([
  "answerCallbackQuery", "answerInlineQuery", "approveChatJoinRequest",
  "copyMessage", "declineChatJoinRequest", "deleteMessage",
  "editMessageCaption", "editMessageReplyMarkup", "editMessageText",
  "forwardMessage", "getFile", "getMe", "getUpdates",
  "pinChatMessage", "sendAnimation", "sendAudio", "sendChatAction",
  "sendContact", "sendDice", "sendDocument", "sendLocation",
  "sendMediaGroup", "sendMessage", "sendPhoto", "sendPoll",
  "sendRichMessage", "sendRichMessageDraft", "sendSticker",
  "sendVenue", "sendVideo", "sendVideoNote", "sendVoice",
  "setChatMenuButton", "setMessageReaction", "setMyCommands",
  "unpinChatMessage",
]);

export function parseRoute(pathname) {
  // Returns {kind:"method", secret, method} |
  //         {kind:"file", secret, filePath} | null
  let m = pathname.match(/^\/tg\/bot([^/]+)\/([^/]+)$/);
  if (m && METHOD_RE.test(m[2])) {
    return { kind: "method", secret: decodeURIComponent(m[1]), method: m[2] };
  }
  m = pathname.match(/^\/tg\/file\/bot([^/]+)\/(.+)$/);
  if (m) {
    const parts = m[2].split("/");
    if (parts.some((p) => !p || p === "." || p === "..")) return null;
    return {
      kind: "file",
      secret: decodeURIComponent(m[1]),
      filePath: m[2],
    };
  }
  return null;
}

export async function handleTgRequest(request, env, now = new Date(),
                                    fetchFn = fetch) {
  const url = new URL(request.url);
  const route = parseRoute(url.pathname);
  if (!route) return json(404, { ok: false, description: "not found" });
  if (!env.TG_SHARED_SECRET || !env.LIMITS) {
    return json(500, { ok: false, description: "worker is not configured" });
  }
  // Preferred: secret in the X-Bridge-Secret header with the
  // literal placeholder "proxy" in the URL, so the secret never
  // lands in URL logs. Legacy URL-secret form still accepted for
  // older daemons. Residual risk (documented in README): a holder
  // of the shared secret can replay requests until it is rotated;
  // TLS protects it in transit and the method allowlist + rate
  // limit bound the blast radius.
  const headerSecret = request.headers.get("X-Bridge-Secret") || "";
  const presented = route.secret === "proxy" ? headerSecret : route.secret;
  if (!(await secretMatches(presented, env.TG_SHARED_SECRET))) {
    return json(401, { ok: false, description: "unauthorized" });
  }
  if (route.kind === "method" && !ALLOWED_TG_METHODS.has(route.method)) {
    return json(403, { ok: false, description: "method not allowed" });
  }
  if (!env.TELEGRAM_BOT_TOKEN) {
    return json(503, {
      ok: false,
      description: "TELEGRAM_BOT_TOKEN secret is not set on the worker",
    });
  }
  const ratePerMin = clampInt(env.TG_RATE_PER_MIN, 600, 1, 100000);
  const minute = now.toISOString().slice(0, 16);
  if (!(await bumpCounter(env.LIMITS, `tg:min:${minute}`, ratePerMin, 180))) {
    return json(429, { ok: false, description: "rate limit exceeded" },
                { "Retry-After": "60" });
  }

  const upstream = route.kind === "method"
    ? `https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${route.method}`
    : `https://api.telegram.org/file/bot${env.TELEGRAM_BOT_TOKEN}/${route.filePath}`;

  const headers = {};
  const ctype = request.headers.get("Content-Type");
  if (ctype) headers["Content-Type"] = ctype;
  let body;
  if (request.method !== "GET" && request.method !== "HEAD") {
    body = await request.arrayBuffer();
    if (body.byteLength > TG_MAX_BODY_BYTES) {
      return json(413, { ok: false, description: "body too large" });
    }
  }
  let resp;
  try {
    resp = await fetchFn(upstream, {
      method: request.method,
      headers,
      body,
    });
  } catch {
    return json(502, { ok: false, description: "upstream request failed" });
  }
  const outHeaders = {};
  const rctype = resp.headers.get("Content-Type");
  if (rctype) outHeaders["Content-Type"] = rctype;
  const retryAfter = resp.headers.get("Retry-After");
  if (retryAfter) outHeaders["Retry-After"] = retryAfter;
  return new Response(resp.body, { status: resp.status, headers: outHeaders });
}

export async function handleRequest(request, env, now = new Date(),
                                    fetchFn = fetch) {
  const url = new URL(request.url);
  if (url.pathname === "/health" && request.method === "GET") {
    return json(200, {
      ok: true,
      ai: Boolean(env.AI),
      telegram_configured: Boolean(env.TELEGRAM_BOT_TOKEN),
    });
  }
  if (url.pathname === "/ai/v1/chat/completions") {
    return handleAiRequest(request, env, now);
  }
  if (url.pathname.startsWith("/tg/")) {
    return handleTgRequest(request, env, now, fetchFn);
  }
  return errorJson(404, "not found");
}

export default {
  fetch(request, env) {
    return handleRequest(request, env);
  },
};
