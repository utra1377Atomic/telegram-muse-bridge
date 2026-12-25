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
- `getUpdates` is filtered to allowlisted users/chats. `getFile` accepts only file IDs observed in an allowlisted update, and file downloads accept only paths issued by an authorized `getFile` call. Inline/callback answers are similarly bound to query IDs observed in authorized updates.
- Method routes require POST; file routes require GET. Telegram request bodies are streamed and capped at 64 MiB.
- Telegram calls are limited by per-minute and daily KV counters. KV is eventually consistent: rate, daily and nonce controls are best-effort brakes, not a linearizable ledger. A Durable Object or transactional store would be required for strict global replay exclusion and exact counters.
- The shared secret is still a bearer capability for the methods and IDs in the allowlist. Anyone running malicious code as the same OS identity as the daemon can read it and use those capabilities; HMAC does not defend against that attacker. Rotate the secret after suspected compromise.

## AI surface

- `AI_SHARED_SECRET` is separate from the Telegram credential.
- The model is forced server-side. Inputs are limited to 40 messages, 16,000 chars/message, 64,000 total chars and 256 KiB body.
- Thinking is enabled by default; only explicit `thinking:false` disables it.
- Prompt injection remains a model/application concern: this Worker is a transport proxy, does not execute model output as tools, and does not send its environment secrets in the model payload. It cannot guarantee that model output is free of manipulative or unsafe content.
- AI rate/daily KV counters are approximate and the daemon's own cap remains a second brake.

## Bindings and secrets

Bindings: `AI` (Workers AI), `LIMITS` (KV namespace).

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

## Deploying a new Worker version

Do not deploy from this repository automatically. Review the diff, run `npm test`, configure bindings/secrets in the Cloudflare dashboard, then deploy only with explicit operator approval.

## Tests

```sh
cd cloudflare-worker
npm test
```
