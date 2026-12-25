// telegram-bridge-ai — OpenAI-compatible proxy to Workers AI.
//
// Why this exists: the bridge daemon must never hold a Cloudflare API
// token. This Worker calls the model through the internal AI binding
// (env.AI), which needs no token in code or config. The only credential
// the daemon holds is SHARED_SECRET: a random, single-purpose,
// revocable secret whose compromise costs only this Worker's capped
// free quota — never account access.
//
// Bindings (see wrangler.toml / README.md):
//   AI            Workers AI binding
//   LIMITS        KV namespace for daily + per-minute counters
//   SHARED_SECRET secret_text binding (never commit its value)
//   MODEL         plain_text, forced server-side
//   DAILY_CAP     plain_text, max model calls per UTC day
//   RATE_PER_MIN  plain_text, max model calls per UTC minute
//
// Message content is never logged. Errors return OpenAI-shaped JSON
// without echoing request content or secrets.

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

export async function handleRequest(request, env, now = new Date()) {
  const url = new URL(request.url);
  if (url.pathname === "/health" && request.method === "GET") {
    return json(200, { ok: true });
  }
  if (url.pathname !== "/v1/chat/completions") {
    return errorJson(404, "not found");
  }
  if (request.method !== "POST") {
    return errorJson(405, "method not allowed");
  }
  if (!env.SHARED_SECRET || !env.AI || !env.LIMITS) {
    return errorJson(500, "worker is not configured", "server_error");
  }
  const auth = request.headers.get("Authorization") || "";
  const presented = auth.startsWith("Bearer ") ? auth.slice(7).trim() : "";
  if (!(await secretMatches(presented, env.SHARED_SECRET))) {
    return errorJson(401, "unauthorized", "authentication_error");
  }
  const declaredLength = Number(request.headers.get("Content-Length") || 0);
  if (declaredLength > MAX_BODY_BYTES) {
    return errorJson(413, "body too large");
  }
  // Enforce the limit in bytes, not JS UTF-16 code units. A streaming
  // reader also stops oversized bodies before buffering the whole payload.
  let raw;
  try {
    const reader = request.body && request.body.getReader
      ? request.body.getReader() : null;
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
  const ratePerMin = clampInt(env.RATE_PER_MIN, 20, 1, 10000);
  const day = now.toISOString().slice(0, 10);
  const minute = now.toISOString().slice(0, 16);
  let minOk;
  let dayOk;
  try {
    minOk = await bumpCounter(env.LIMITS, \`min:\${minute}\`,
                              ratePerMin, 180);
    if (!minOk) {
      return errorJson(429, "rate limit exceeded", "rate_limit_error", {
        "Retry-After": "60",
      });
    }
    dayOk = await bumpCounter(env.LIMITS, \`day:\${day}\`,
                              dailyCap, 172800);
  } catch {
    // KV can throttle writes (including same-key writes during bursts)
    // or be temporarily unavailable. Fail closed and let the bridge's
    // normal provider-error path fall back to Muse; never call the model
    // when the quota guard could not be consulted/updated.
    return errorJson(503, "quota service unavailable", "server_error", {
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

export default {
  fetch(request, env) {
    return handleRequest(request, env);
  },
};
