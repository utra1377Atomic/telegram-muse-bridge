# telegram-bridge (single Cloudflare Worker, two surfaces)

One Worker fronts both bridge proxies:

- `POST /ai/v1/chat/completions` — Workers AI through the internal `AI` binding.
- `POST /tg/api/<method>` — restricted Telegram Bot API methods.
- `GET /tg/file/<file_path>` — Telegram file downloads.

The real Telegram token exists only as the Worker secret `TELEGRAM_BOT_TOKEN`.
The daemon holds distinct `AI_SHARED_SECRET` and `TG_SHARED_SECRET` values;
neither is a Cloudflare account credential.

## Telegram proxy security boundary

- `TG_SHARED_SECRET` is accepted only in the Authorization header. It is never put in the URL.
- Requests require a timestamp (60-second clock window), a random 128-bit nonce and an HMAC-SHA256 signature bound to timestamp, nonce, HTTP method and path.
- The Worker allows only methods used by this daemon; arbitrary Bot API methods such as `setWebhook`, `deleteWebhook`, `logOut` and `close` are rejected. Chat-targeting methods are checked against `TG_ALLOWED_USER_IDS` / `TG_ALLOWED_CHAT_IDS` (comma-separated IDs copied from the daemon config). An empty allowlist fails closed.
- `getUpdates` returns full payloads only for allowlisted users/chats; unauthorized updates become `{update_id, bridge_filtered:true}` placeholders so the daemon advances its offset without receiving their contents. The Worker rejects offsets beyond the highest update ID it has observed. `getFile` accepts only file IDs observed in an allowlisted update, and file downloads accept only paths issued by an authorized `getFile` call. Inline/callback answers and join approvals are bound to capabilities observed in authorized updates.
- Method routes require POST; file routes require GET. Telegram request bodies are streamed and capped at 64 MiB.
- Telegram calls are limited by per-minute and daily counters in one SQLite-backed Durable Object. The nonce insert, counters, update cursor and capability checks run in a synchronous SQLite transaction; replay and counters are atomic within this single bot state object. This replaces per-request KV writes.
- The shared secret is still a bearer capability for the methods and IDs in the allowlist. Anyone running malicious code as the same OS identity as the daemon can read it and use those capabilities; HMAC does not defend against that attacker. Rotate the secret after suspected compromise.

## AI surface

- `AI_SHARED_SECRET` is separate from the Telegram credential.
- The model is forced server-side. Inputs are limited to 40 messages, 16,000 chars/message, 64,000 total chars and 256 KiB body.
- Thinking is enabled by default; only explicit `thinking:false` disables it.
- Prompt injection remains a model/application concern: this Worker is a transport proxy, does not execute model output as tools, and does not send its environment secrets in the model payload. It cannot guarantee that model output is free of manipulative or unsafe content.
- AI rate/daily counters use the same SQLite Durable Object and are atomic; the daemon's own persistent daily cap remains a second brake.

## Bindings and secrets

Bindings: `AI` (Workers AI), `STATE` (SQLite-backed Durable Object class `BridgeState`). No KV namespace is used for per-request security state.

Secrets (set in Cloudflare, never commit their values):
- `AI_SHARED_SECRET`
- `TG_SHARED_SECRET`
- `TELEGRAM_BOT_TOKEN`

Variables: `MODEL`, `DAILY_CAP`, `AI_RATE_PER_MIN`, `TG_RATE_PER_MIN`,
`TG_DAILY_CAP`, `TG_ALLOWED_USER_IDS`, `TG_ALLOWED_CHAT_IDS`.

## Daemon configuration

Use:
- `fast_path_base_url: "https://telegram-bridge.<subdomain>.workers.dev/ai/v1"`
- `telegram_api_base: "https://telegram-bridge.<subdomain>.workers.dev/tg"`
- `bot_token: ""`
- environment `FAST_PATH_API_KEY=<AI_SHARED_SECRET>`
- environment `TELEGRAM_PROXY_SECRET=<TG_SHARED_SECRET>`

The daemon signs Telegram proxy requests. Set `TG_ALLOWED_USER_IDS` and `TG_ALLOWED_CHAT_IDS` to the exact numeric IDs in the daemon's `allowed_user_ids` and `allowed_chat_ids`. Keep both environment variables in the protected service environment; never put them in Git, logs, or chat.

## Free-tier usage boundary

The state object adds no VPS or external database. Cloudflare currently documents these Workers Free limits: 100,000 Worker requests/day and 10 ms CPU/request; SQLite Durable Objects: 100,000 DO requests/day, 13,000 GB-s/day, 5 million rows read/day, 100,000 rows written/day and 5 GB stored data. This Worker caps Telegram at 10,000 calls/day and AI at 400 calls/day; each Telegram call uses one atomic state transaction (nonce + two counters), with an extra state call for update/file capability recording. That is designed to stay below the published DO free quotas for one bot, but real traffic and row counts must be monitored. Free-plan overages fail closed (Workers request cap returns 1027); they do not create overage charges. Keep the account on Workers Free for a hard no-charge requirement. Moving the account to Workers Paid changes the billing boundary.

## Deploying a new Worker version

Do not deploy from this repository automatically. Review the diff, run `npm test`, configure bindings/secrets in the Cloudflare dashboard, then deploy only with explicit operator approval.

## Tests

```sh
cd cloudflare-worker
npm test
```
