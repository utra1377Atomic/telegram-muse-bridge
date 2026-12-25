// telegram-bridge — ONE Worker for both bridge proxies.
//
// /ai/v1/chat/completions  OpenAI-compatible Workers AI fast path.
//   The model is called through the internal AI binding (env.AI),
//   which needs no Cloudflare API token anywhere. The daemon holds
//   only AI_SHARED_SECRET: random, single-purpose, revocable; its
//   compromise costs only this Worker's capped free AI quota.
//
// /tg/api/<method> and /tg/file/<file_path>
//   Telegram Bot API proxy. The real bot token lives ONLY as the
//   TELEGRAM_BOT_TOKEN Worker secret (set by the owner in the
//   Cloudflare dashboard). The daemon sends TG_SHARED_SECRET in a
//   signed Authorization header; the Worker enforces scoped Bot API
//   capabilities before forwarding with the real token.
//
// The two shared secrets are deliberately distinct: leaking one
// does not grant the other surface. Bindings: AI, STATE (SQLite-backed
// Durable Object for atomic replay/quota/capability state), AI_SHARED_SECRET,
// TG_SHARED_SECRET, TELEGRAM_BOT_TOKEN (secrets), MODEL, DAILY_CAP,
// AI_RATE_PER_MIN, TG_RATE_PER_MIN, TG_DAILY_CAP (plain text).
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

// All stateful security controls use one SQLite-backed Durable Object.
// Unlike KV, its transactions are strongly consistent and atomic. This
// avoids per-poll KV write exhaustion and gives nonce replay checks a
// linearizable single-writer boundary.
async function stateCall(env, payload) {
  if (!env.STATE || typeof env.STATE.idFromName !== "function") {
    throw new Error("state binding missing");
  }
  const stub = env.STATE.get(env.STATE.idFromName("telegram-muse-bridge-state"));
  const response = await stub.fetch("https://bridge-state.internal/operation", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error("state operation failed");
  const result = await response.json();
  if (!result || typeof result.ok !== "boolean") {
    throw new Error("invalid state response");
  }
  return result;
}

export class BridgeState {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.sql = ctx.storage.sql;
    this.sql.exec(`CREATE TABLE IF NOT EXISTS bridge_state (
      key TEXT PRIMARY KEY,
      value TEXT NOT NULL,
      expires_at INTEGER
    )`);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS bridge_counters (
      key TEXT PRIMARY KEY,
      value INTEGER NOT NULL,
      expires_at INTEGER NOT NULL
    )`);
    this.sql.exec("CREATE INDEX IF NOT EXISTS bridge_state_expiry ON bridge_state(expires_at)");
    this.sql.exec("CREATE INDEX IF NOT EXISTS bridge_counters_expiry ON bridge_counters(expires_at)");
  }

  _get(key, now) {
    const row = this.sql.exec(
      "SELECT value FROM bridge_state WHERE key = ? AND (expires_at IS NULL OR expires_at > ?)",
      key, now,
    ).toArray()[0];
    return row ? row.value : null;
  }

  _set(key, value, expiresAt = null) {
    this.sql.exec(
      `INSERT INTO bridge_state (key, value, expires_at) VALUES (?, ?, ?)
       ON CONFLICT(key) DO UPDATE SET value = excluded.value, expires_at = excluded.expires_at`,
      key, String(value), expiresAt,
    );
  }

  _increment(key, expiresAt) {
    const row = this.sql.exec(
      `INSERT INTO bridge_counters (key, value, expires_at) VALUES (?, 1, ?)
       ON CONFLICT(key) DO UPDATE SET value = bridge_counters.value + 1,
       expires_at = excluded.expires_at RETURNING value`,
      key, expiresAt,
    ).one();
    return row.value;
  }

  _clean(now) {
    this.sql.exec("DELETE FROM bridge_state WHERE expires_at IS NOT NULL AND expires_at <= ?", now);
    this.sql.exec("DELETE FROM bridge_counters WHERE expires_at <= ?", now);
  }

  _operation(body) {
    if (!body || typeof body !== "object" || typeof body.op !== "string") {
      return { ok: false, reason: "invalid" };
    }
    const now = Number(body.now);
    if (!Number.isSafeInteger(now) || now < 0) return { ok: false, reason: "invalid" };
    this._clean(now);

    if (body.op === "consumeTg" || body.op === "consumeAi") {
      if (body.op === "consumeTg") {
        if (typeof body.nonce !== "string" || !/^[a-f0-9]{32}$/.test(body.nonce)) {
          return { ok: false, reason: "invalid" };
        }
        const nonceKey = `nonce:${body.nonce}`;
        if (this._get(nonceKey, now) !== null) return { ok: false, reason: "replay" };
        this._set(nonceKey, "1", now + 120);
      }
      const minute = this._increment(String(body.minuteKey), now + 180);
      if (minute > Number(body.minuteCap)) return { ok: false, reason: "rate" };
      const day = this._increment(String(body.dayKey), now + 172800);
      if (day > Number(body.dayCap)) return { ok: false, reason: "daily" };
      if (body.op === "consumeTg") {
        if (body.offset !== null && body.offset !== undefined) {
          if (!Number.isSafeInteger(body.offset) || body.offset < 0) {
            return { ok: false, reason: "offset" };
          }
          const maximum = this._get("tg:max_update_id", now);
          if (maximum !== null) {
            const maxId = Number(maximum);
            if (!Number.isSafeInteger(maxId) || maxId < 0 || body.offset > maxId + 1) {
              return { ok: false, reason: "offset" };
            }
          }
        }
        if (body.required && typeof body.required.kind === "string" &&
            typeof body.required.digest === "string") {
          const key = `cap:${body.required.kind}:${body.required.digest}`;
          if (this._get(key, now) === null) return { ok: false, reason: "capability" };
        }
      }
      return { ok: true };
    }

    if (body.op === "recordUpdates" || body.op === "recordCapabilities") {
      const capabilities = Array.isArray(body.capabilities) ? body.capabilities : [];
      const maxCapabilities = body.op === "recordUpdates" ? 1000 : 100;
      if (capabilities.length > maxCapabilities) return { ok: false, reason: "too_many_capabilities" };
      if (body.op === "recordUpdates" && body.maxUpdateId !== null &&
          body.maxUpdateId !== undefined &&
          (!Number.isSafeInteger(body.maxUpdateId) || body.maxUpdateId < 0)) {
        return { ok: false, reason: "invalid" };
      }
      let previous = null;
      let prevNum = -1;
      if (body.op === "recordUpdates" && body.maxUpdateId !== null &&
          body.maxUpdateId !== undefined) {
        previous = this._get("tg:max_update_id", now);
        prevNum = previous === null ? -1 : Number(previous);
        if (previous !== null && (!Number.isSafeInteger(prevNum) || prevNum < 0)) {
          return { ok: false, reason: "invalid" };
        }
      }
      const valid = [];
      for (const cap of capabilities) {
        if (!cap || !["fileid", "filepath", "inline_query", "callback_query", "join"].includes(cap.kind) ||
            typeof cap.digest !== "string" || !/^[a-f0-9]{64}$/.test(cap.digest)) {
          return { ok: false, reason: "invalid" };
        }
        const ttl = Number.isSafeInteger(cap.ttl) ? Math.min(604800, Math.max(60, cap.ttl)) : 86400;
        valid.push({ key: `cap:${cap.kind}:${cap.digest}`, ttl });
      }
      for (const cap of valid) this._set(cap.key, "1", now + cap.ttl);
      if (body.op === "recordUpdates" && body.maxUpdateId !== null &&
          body.maxUpdateId !== undefined) {
        this._set("tg:max_update_id", String(Math.max(prevNum, body.maxUpdateId)), null);
      }
      return { ok: true };
    }
    return { ok: false, reason: "unknown_operation" };
  }

  async fetch(request) {
    if (request.method !== "POST") return json(405, { ok: false, reason: "method" });
    let body;
    try { body = await request.json(); }
    catch { return json(400, { ok: false, reason: "json" }); }
    try {
      const result = this.ctx.storage.transactionSync(() => this._operation(body));
      return json(200, result);
    } catch {
      return json(503, { ok: false, reason: "storage" });
    }
  }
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
  if (!env.AI_SHARED_SECRET || !env.AI || !env.STATE) {
    return errorJson(500, "worker is not configured", "server_error");
  }
  const auth = request.headers.get("Authorization") || "";
  const presented = auth.startsWith("Bearer ") ? auth.slice(7).trim() : "";
  if (!(await secretMatches(presented, env.AI_SHARED_SECRET))) {
    return errorJson(401, "unauthorized", "authentication_error");
  }
  const declaredLength = Number(request.headers.get("Content-Length") || 0);
  if (declaredLength > MAX_BODY_BYTES) return errorJson(413, "body too large");
  // Enforce a UTF-8 byte limit while streaming; do not buffer unbounded input.
  let raw;
  try {
    const reader = request.body && request.body.getReader ? request.body.getReader() : null;
    if (!reader) {
      raw = "";
    } else {
      const chunks = [];
      let totalBytes = 0;
      while (true) {
        const part = await reader.read();
        if (part.done) break;
        totalBytes += part.value.byteLength;
        if (totalBytes > MAX_BODY_BYTES) {
          await reader.cancel();
          return errorJson(413, "body too large");
        }
        chunks.push(part.value);
      }
      const bytes = new Uint8Array(totalBytes);
      let offset = 0;
      for (const chunk of chunks) {
        bytes.set(chunk, offset);
        offset += chunk.byteLength;
      }
      raw = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    }
  } catch {
    return errorJson(400, "invalid request body");
  }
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
  let quota;
  try {
    quota = await stateCall(env, {
      op: "consumeAi",
      now: Math.floor(now.getTime() / 1000),
      minuteKey: `ai:min:${minute}`,
      dayKey: `ai:day:${day}`,
      minuteCap: ratePerMin,
      dayCap: dailyCap,
    });
  } catch {
    return errorJson(503, "quota service unavailable", "server_error", { "Retry-After": "60" });
  }
  if (!quota.ok) {
    if (quota.reason === "rate") return errorJson(429, "rate limit exceeded", "rate_limit_error", { "Retry-After": "60" });
    if (quota.reason === "daily") return errorJson(429, "daily cap exceeded", "rate_limit_error", { "Retry-After": "3600" });
    return errorJson(503, "quota state unavailable", "server_error", { "Retry-After": "60" });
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

const TG_METHODS = new Set([
  "getMe", "getUpdates", "getFile", "sendMessage", "sendChatAction",
  "sendPhoto", "sendVideo", "sendVoice", "sendAudio", "sendAnimation",
  "sendSticker", "sendVideoNote", "sendDocument", "sendLocation",
  "sendVenue", "sendContact", "sendPoll", "sendDice", "setMessageReaction",
  "editMessageReplyMarkup", "editMessageCaption", "editMessageText",
  "approveChatJoinRequest", "declineChatJoinRequest", "copyMessage",
  "forwardMessage", "deleteMessage", "pinChatMessage", "unpinChatMessage",
  "sendMediaGroup", "setMyCommands", "answerInlineQuery",
  "answerCallbackQuery", "sendRichMessage", "sendRichMessageDraft",
  "setChatMenuButton",
]);

export function parseRoute(pathname) {
  // Credentials are accepted only in Authorization headers, never in URLs.
  const method = pathname.match(/^\/tg\/api\/([^/]+)$/);
  if (method && METHOD_RE.test(method[1]) && TG_METHODS.has(method[1])) {
    return { kind: "method", method: method[1] };
  }
  if (pathname.startsWith("/tg/file/")) {
    const raw = pathname.slice("/tg/file/".length);
    const parts = raw.split("/");
    if (!raw || parts.some((p) => !p)) return null;
    let decoded;
    try { decoded = parts.map((p) => decodeURIComponent(p)); }
    catch { return null; }
    if (decoded.some((p) => p === "." || p === ".." ||
        p.includes("/") || p.includes("\\") ||
        [...p].some((c) => c.charCodeAt(0) < 32 || c.charCodeAt(0) === 127))) {
      return null;
    }
    return { kind: "file", filePath: decoded.map(encodeURIComponent).join("/") };
  }
  return null;
}

async function verifyTgAuth(request, env, pathname, now) {
  const auth = request.headers.get("Authorization") || "";
  const presented = auth.startsWith("Bearer ") ? auth.slice(7).trim() : "";
  if (!(await secretMatches(presented, env.TG_SHARED_SECRET))) return false;
  const ts = request.headers.get("X-Bridge-Timestamp") || "";
  const nonce = request.headers.get("X-Bridge-Nonce") || "";
  const signature = request.headers.get("X-Bridge-Signature") || "";
  if (!/^\d{10}$/.test(ts) || !/^[a-f0-9]{32}$/.test(nonce) ||
      !/^[a-f0-9]{64}$/.test(signature)) return false;
  const seconds = Number(ts);
  if (!Number.isSafeInteger(seconds) || Math.abs(Math.floor(now.getTime()/1000)-seconds) > 60) return false;
  const canonical = [ts, nonce, request.method, pathname].join("\n");
  const key = await crypto.subtle.importKey(
    "raw", new TextEncoder().encode(env.TG_SHARED_SECRET),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const expected = new Uint8Array(await crypto.subtle.sign(
    "HMAC", key, new TextEncoder().encode(canonical)));
  const supplied = Uint8Array.from(signature.match(/../g), (x) => parseInt(x, 16));
  let diff = 0;
  for (let i=0;i<expected.length;i++) diff |= expected[i] ^ supplied[i];
  return diff === 0;
}
const TG_CHAT_METHODS = new Set([
  "sendMessage", "sendChatAction", "sendPhoto", "sendVideo", "sendVoice",
  "sendAudio", "sendAnimation", "sendSticker", "sendVideoNote",
  "sendDocument", "sendLocation", "sendVenue", "sendContact", "sendPoll",
  "sendDice", "setMessageReaction", "editMessageReplyMarkup",
  "editMessageCaption", "editMessageText", "approveChatJoinRequest",
  "declineChatJoinRequest", "copyMessage", "forwardMessage", "deleteMessage",
  "pinChatMessage", "unpinChatMessage", "sendMediaGroup", "sendRichMessage",
  "sendRichMessageDraft", "setChatMenuButton",
]);

function parseIdSet(raw) {
  if (typeof raw !== "string" || !raw.trim()) return new Set();
  const values = raw.split(",").map((x) => x.trim());
  if (values.some((x) => !/^-?\d{1,20}$/.test(x))) return null;
  return new Set(values);
}

function getTgAllowlist(env) {
  const users = parseIdSet(env.TG_ALLOWED_USER_IDS || "");
  const chats = parseIdSet(env.TG_ALLOWED_CHAT_IDS || "");
  if (!users || !chats || (!users.size && !chats.size)) return null;
  return { users, chats };
}

function allowedChatId(value, allow) {
  if (value === undefined || value === null ||
      !/^-?\d{1,20}$/.test(String(value))) return false;
  const id = String(value);
  return allow.users.has(id) || allow.chats.has(id);
}

function extractFormFields(bytes, contentType) {
  if (contentType.startsWith("application/json")) {
    try {
      const value = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
      return value && typeof value === "object" && !Array.isArray(value) ? value : null;
    } catch { return null; }
  }
  if (contentType.startsWith("multipart/form-data;")) {
    const prefix = new TextDecoder("latin1").decode(bytes.subarray(0, Math.min(bytes.length, 131072)));
    const fields = {};
    for (const name of ["chat_id", "from_chat_id"]) {
      const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const match = prefix.match(new RegExp('name="' + escaped + '"\\r\\n(?:[^\\r\\n]*\\r\\n)*\\r\\n(-?\\d{1,20})\\r\\n'));
      if (match) fields[name] = match[1];
    }
    return fields;
  }
  return null;
}

function hex(bytes) {
  return [...bytes].map((x) => x.toString(16).padStart(2, "0")).join("");
}

async function readTelegramRequestBody(request, contentType) {
  if (contentType.startsWith("multipart/form-data;")) {
    const lengthHeader = request.headers.get("Content-Length");
    if (lengthHeader !== null) {
      const length = Number(lengthHeader);
      if (!Number.isSafeInteger(length) || length < 0) return { error: 400 };
      if (length > TG_MAX_BODY_BYTES) return { error: 413 };
    }
    if (!request.body) return { body: new Uint8Array(), fields: {} };
    const [inspect, forward] = request.body.tee();
    const reader = inspect.getReader();
    const prefixChunks = [];
    let prefixLength = 0;
    try {
      while (prefixLength < 131072) {
        const part = await reader.read();
        if (part.done) break;
        const take = Math.min(part.value.byteLength, 131072 - prefixLength);
        prefixChunks.push(part.value.subarray(0, take));
        prefixLength += take;
      }
    } finally {
      try { await reader.cancel(); } catch {}
    }
    const prefix = new Uint8Array(prefixLength);
    let at = 0;
    for (const chunk of prefixChunks) {
      prefix.set(chunk, at);
      at += chunk.byteLength;
    }
    let total = 0;
    let tooLarge = false;
    const body = forward.pipeThrough(new TransformStream({
      transform(chunk, controller) {
        total += chunk.byteLength;
        if (total > TG_MAX_BODY_BYTES) {
          tooLarge = true;
          controller.error(new Error("Telegram request body too large"));
          return;
        }
        controller.enqueue(chunk);
      },
    }));
    return { body, fields: extractFormFields(prefix, contentType),
             tooLarge: () => tooLarge };
  }

  const reader = request.body && request.body.getReader ? request.body.getReader() : null;
  if (!reader) return { body: new Uint8Array(), fields: null };
  const chunks = [];
  let total = 0;
  while (true) {
    const part = await reader.read();
    if (part.done) break;
    total += part.value.byteLength;
    if (total > MAX_BODY_BYTES) {
      await reader.cancel();
      return { error: 413 };
    }
    chunks.push(part.value);
  }
  const body = new Uint8Array(total);
  let at = 0;
  for (const chunk of chunks) {
    body.set(chunk, at);
    at += chunk.byteLength;
  }
  return { body, fields: extractFormFields(body, contentType) };
}

async function makeCapability(kind, value, ttl = 86400) {
  if (typeof value !== "string" || !value || value.length > 1024) return null;
  return { kind, digest: hex(await sha256(value)), ttl };
}

async function collectUpdateCapabilities(update) {
  const capabilities = new Map();
  const add = async (kind, value, ttl) => {
    const cap = await makeCapability(kind, value, ttl);
    if (cap) capabilities.set(`${cap.kind}:${cap.digest}`, cap);
  };
  const visit = async (value, depth = 0) => {
    if (!value || typeof value !== "object" || depth > 12) return;
    if (typeof value.file_id === "string") await add("fileid", value.file_id, 604800);
    for (const [key, child] of Object.entries(value)) {
      if ((key === "inline_query" || key === "callback_query") &&
          child && typeof child.id === "string") {
        await add(key, child.id, 86400);
      }
      if (key === "chat_join_request" && child &&
          child.chat && child.chat.id !== undefined &&
          child.from && child.from.id !== undefined) {
        await add("join", String(child.chat.id) + ":" + String(child.from.id), 604800);
      }
      await visit(child, depth + 1);
    }
  };
  await visit(update);
  return [...capabilities.values()];
}

function updateAllowed(update, allow) {
  if (!update || typeof update !== "object") return false;
  const entry = Object.entries(update).find(([key, value]) =>
    key !== "update_id" && value && typeof value === "object");
  if (!entry) return false;
  const [kind, value] = entry;
  const user = value.from && value.from.id;
  const userAllowed = user !== undefined && allow.users.has(String(user));
  const chat = value.chat && value.chat.id;
  const chatAllowed = chat !== undefined && allow.chats.has(String(chat));
  const privateChatAllowed = chat !== undefined && user !== undefined &&
    String(chat) === String(user) && userAllowed;

  if (["message", "edited_message", "business_message",
       "edited_business_message"].includes(kind)) {
    return userAllowed && (chatAllowed || privateChatAllowed);
  }
  if (kind === "callback_query") {
    const messageChat = value.message && value.message.chat && value.message.chat.id;
    return userAllowed && (messageChat === undefined ||
      allow.chats.has(String(messageChat)) || String(messageChat) === String(user));
  }
  if (["inline_query", "chosen_inline_result",
       "purchased_paid_media", "subscription"].includes(kind)) {
    return userAllowed;
  }
  if (kind === "poll_answer") {
    const voterChat = value.voter_chat && value.voter_chat.id;
    return userAllowed || (voterChat !== undefined &&
      allow.chats.has(String(voterChat)));
  }
  if (kind === "message_reaction") {
    const actorChat = value.actor_chat && value.actor_chat.id;
    return (userAllowed && chatAllowed) ||
      (actorChat !== undefined && chatAllowed);
  }
  if (kind === "chat_member") {
    const member = value.new_chat_member && value.new_chat_member.user &&
      value.new_chat_member.user.id;
    const oldMember = value.old_chat_member && value.old_chat_member.user &&
      value.old_chat_member.user.id;
    const chatScopeAllowed = chat !== undefined &&
      (allow.chats.has(String(chat)) || allow.users.has(String(chat)));
    const memberAllowed = (member !== undefined && allow.users.has(String(member))) ||
      (oldMember !== undefined && allow.users.has(String(oldMember)));
    return chatScopeAllowed && (userAllowed || memberAllowed ||
      allow.chats.has(String(chat)));
  }
  if (kind === "chat_join_request") {
    return chatAllowed || userAllowed;
  }
  if (kind === "my_chat_member" || kind === "business_connection") {
    const owner = value.user && value.user.id;
    return chatAllowed || userAllowed ||
      (owner !== undefined && allow.users.has(String(owner)));
  }
  if (kind === "stopped_message_generation") {
    return chatAllowed || privateChatAllowed;
  }
  return false;
}


export async function handleTgRequest(request, env, now = new Date(),
                                    fetchFn = fetch) {
  const url = new URL(request.url);
  const route = parseRoute(url.pathname);
  if (!route || url.search) return json(404, { ok: false, description: "not found" });
  if (!env.TG_SHARED_SECRET || !env.TELEGRAM_BOT_TOKEN || !env.STATE) {
    return json(500, { ok: false, description: "worker is not configured" });
  }
  const allow = getTgAllowlist(env);
  if (!allow) return json(503, { ok: false, description: "Telegram allowlist is not configured" });
  const expectedMethod = route.kind === "file" ? "GET" : "POST";
  if (request.method !== expectedMethod) {
    return json(405, { ok: false, description: "method not allowed" },
                { Allow: expectedMethod });
  }
  try {
    if (!(await verifyTgAuth(request, env, url.pathname, now))) {
      return json(401, { ok: false, description: "unauthorized" });
    }
  } catch {
    return json(503, { ok: false, description: "authorization service unavailable" },
                { "Retry-After": "30" });
  }

  let body;
  let fields = null;
  let required = null;
  let offset = null;
  let decodedPath = null;
  if (route.kind === "file") {
    try { decodedPath = route.filePath.split("/").map(decodeURIComponent).join("/"); }
    catch { return json(400, { ok: false, description: "invalid file path" }); }
    required = await makeCapability("filepath", decodedPath, 86400);
  } else {
    const ctype = request.headers.get("Content-Type") || "";
    if (!(ctype.startsWith("application/json") ||
          ctype.startsWith("multipart/form-data;"))) {
      return json(415, { ok: false, description: "unsupported content type" });
    }
    let tooLarge = () => false;
    try {
      const read = await readTelegramRequestBody(request, ctype);
      if (read.error) return json(read.error, { ok: false, description: read.error === 413 ? "body too large" : "invalid content length" });
      body = read.body;
      fields = read.fields;
      tooLarge = read.tooLarge || tooLarge;
    } catch {
      return json(400, { ok: false, description: "invalid request body" });
    }
    if (route.method === "getUpdates" && !fields) {
      return json(400, { ok: false, description: "getUpdates body must be a JSON object" });
    }
    if (route.method === "getUpdates" && fields.offset !== undefined) {
      if (!Number.isSafeInteger(fields.offset) || fields.offset < 0) {
        return json(400, { ok: false, description: "invalid update offset" });
      }
      offset = fields.offset;
    }
    if (route.method === "getFile") {
      if (!fields || typeof fields.file_id !== "string" || !fields.file_id) {
        return json(400, { ok: false, description: "getFile requires file_id" });
      }
      required = await makeCapability("fileid", fields.file_id, 604800);
    } else if (route.method === "approveChatJoinRequest" ||
               route.method === "declineChatJoinRequest") {
      if (!fields || fields.chat_id === undefined || fields.user_id === undefined) {
        return json(400, { ok: false, description: "join approval requires chat_id and user_id" });
      }
      required = await makeCapability("join",
        String(fields.chat_id) + ":" + String(fields.user_id), 604800);
    } else if (TG_CHAT_METHODS.has(route.method)) {
      if (!fields || !allowedChatId(fields.chat_id, allow)) {
        return json(403, { ok: false, description: "target chat is not allowlisted" });
      }
      if ((route.method === "copyMessage" || route.method === "forwardMessage") &&
          !allowedChatId(fields.from_chat_id, allow)) {
        return json(403, { ok: false, description: "source chat is not allowlisted" });
      }
    } else if (route.method === "answerInlineQuery" || route.method === "answerCallbackQuery") {
      const key = route.method === "answerInlineQuery" ? "inline_query" : "callback_query";
      const field = route.method === "answerInlineQuery" ? "inline_query_id" : "callback_query_id";
      if (!fields || typeof fields[field] !== "string" || !fields[field]) {
        return json(400, { ok: false, description: "query answer requires query id" });
      }
      required = await makeCapability(key, fields[field], 86400);
    } else if (route.method === "setMyCommands" && fields && fields.scope &&
               fields.scope.chat_id !== undefined &&
               !allowedChatId(fields.scope.chat_id, allow)) {
      return json(403, { ok: false, description: "command scope chat is not allowlisted" });
    }
  }

  const minute = now.toISOString().slice(0, 16);
  const day = now.toISOString().slice(0, 10);
  let quota;
  try {
    quota = await stateCall(env, {
      op: "consumeTg",
      now: Math.floor(now.getTime() / 1000),
      nonce: request.headers.get("X-Bridge-Nonce"),
      minuteKey: `tg:min:${minute}`,
      dayKey: `tg:day:${day}`,
      minuteCap: clampInt(env.TG_RATE_PER_MIN, 600, 1, 100000),
      dayCap: clampInt(env.TG_DAILY_CAP, 10000, 1, 1000000),
      required,
      offset,
    });
  } catch {
    return json(503, { ok: false, description: "quota/authorization state unavailable" },
                { "Retry-After": "60" });
  }
  if (!quota.ok) {
    if (quota.reason === "replay") return json(401, { ok: false, description: "replayed request" });
    if (quota.reason === "capability") return json(403, { ok: false, description: "capability not issued" });
    if (quota.reason === "offset") return json(409, { ok: false, description: "update offset exceeds observed cursor" });
    if (quota.reason === "rate") return json(429, { ok: false, description: "rate limit exceeded" }, { "Retry-After": "60" });
    if (quota.reason === "daily") return json(429, { ok: false, description: "daily cap exceeded" }, { "Retry-After": "3600" });
    return json(503, { ok: false, description: "authorization state unavailable" });
  }

  const upstream = route.kind === "method"
    ? `https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${route.method}`
    : `https://api.telegram.org/file/bot${env.TELEGRAM_BOT_TOKEN}/${route.filePath}`;

  const headers = {};
  const ctype = request.headers.get("Content-Type");
  if (ctype) headers["Content-Type"] = ctype;
  let resp;
  try {
    resp = await fetchFn(upstream, {
      method: request.method, headers, body, redirect: "manual",
    });
  } catch {
    if (tooLarge()) return json(413, { ok: false, description: "body too large" });
    return json(502, { ok: false, description: "upstream request failed" });
  }

  if (route.kind === "method" && route.method === "getUpdates" && resp.ok) {
    let data;
    try { data = await resp.json(); }
    catch { return json(502, { ok: false, description: "invalid Telegram update response" }); }
    if (data && data.ok === true) {
      if (!Array.isArray(data.result)) return json(502, { ok: false, description: "invalid Telegram update result" });
      const visible = [];
      const capabilities = [];
      let maxUpdateId = null;
      try {
        for (const item of data.result) {
          if (!item || !Number.isSafeInteger(item.update_id) || item.update_id < 0) {
            return json(502, { ok: false, description: "invalid Telegram update id" });
          }
          maxUpdateId = maxUpdateId === null ? item.update_id : Math.max(maxUpdateId, item.update_id);
          if (updateAllowed(item, allow)) {
            capabilities.push(...await collectUpdateCapabilities(item));
            visible.push(item);
          } else {
            // Preserve update_id so the daemon advances its offset without
            // receiving the unallowlisted message body or sender metadata.
            visible.push({ update_id: item.update_id, bridge_filtered: true });
          }
        }
        const uniqueCapabilities = [...new Map(
          capabilities.map((cap) => [`${cap.kind}:${cap.digest}`, cap])
        ).values()];
        if (uniqueCapabilities.length > 1000) {
          return json(413, { ok: false, description: "too many update capabilities in one batch" });
        }
        const recorded = await stateCall(env, {
          op: "recordUpdates",
          now: Math.floor(now.getTime() / 1000),
          maxUpdateId,
          capabilities: uniqueCapabilities,
        });
        if (!recorded.ok) return json(503, { ok: false, description: "update capability/cursor persistence failed" });
      } catch {
        return json(503, { ok: false, description: "update capability/cursor persistence unavailable" });
      }
      data.result = visible;
    }
    return json(resp.status, data, { "Cache-Control": "no-store" });
  }

  if (route.kind === "method" && route.method === "getFile" && resp.ok) {
    let data;
    try { data = await resp.json(); }
    catch { return json(502, { ok: false, description: "invalid Telegram file response" }); }
    if (data && data.ok === true && data.result &&
        typeof data.result.file_path === "string") {
      try {
        const cap = await makeCapability("filepath", data.result.file_path, 86400);
        const recorded = await stateCall(env, {
          op: "recordCapabilities", now: Math.floor(now.getTime() / 1000),
          capabilities: cap ? [cap] : [],
        });
        if (!recorded.ok) return json(503, { ok: false, description: "file capability persistence failed" });
      } catch {
        return json(503, { ok: false, description: "file capability persistence unavailable" });
      }
    }
    return json(resp.status, data, { "Cache-Control": "no-store" });
  }

  const outHeaders = { "Cache-Control": "no-store" };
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
