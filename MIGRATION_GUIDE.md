# Migration Guide — Enabling the Zero-Cost Fast Path

The optional fast path is **off by default**; an existing `config.json`
without any `fast_path_*` fields stays valid and behaviour is
unchanged (covered by tests). Code changes take effect only on
daemon restart. Nothing here requires touching the hook.

## 1. Get a free key (pick one provider)

- **Cloudflare Workers AI via Worker proxy:** deploy
  `cloudflare-worker/` (see its README). The Worker calls the model
  through Cloudflare internal AI binding; the daemon holds only a
  random Worker-specific shared secret, not a Cloudflare account token.
  The current model ID is `@cf/qwen/qwen3.8-27b` (see the
  [official model page](https://developers.cloudflare.com/workers-ai/models/qwen3.8-27b/)).
  Cloudflare currently documents 10,000 Neurons/day as the free
  Workers AI allocation; usage above that on a Paid Workers plan is
  billed. Neuron cost varies with prompt/output, so the 150-request/day
  sample cap is only a safety brake, not a billing guarantee. Keep the
  account on the Workers Free plan and monitor usage if paid usage is
  unacceptable. A Workers AI API token is not needed for this proxy.
- **Cloudflare Workers AI direct (alternative):** dashboard → AI →
  Workers AI → create an API token with Workers AI permission; note
  your **Account ID** (part of the base URL). This puts a real
  account credential in the daemon environment — prefer the proxy.
- **Groq:** `console.groq.com` → API Keys → create key. Candidate
  model `qwen/qwen3.8-27b` (verify it still exists in the console).
- **OpenRouter:** `openrouter.ai` → Keys → create key; pick a
  `:free` model id from the catalog.
- **Local:** run `llama-server` (llama.cpp) on the same machine;
  no key needed. Persian quality at 0.5B was poor; test your size.

Re-read the provider's data policy before sending real messages:
request text + recent history go to that provider.

## 2. Put the key ONLY in the daemon environment

```sh
export FAST_PATH_API_KEY="<AI_SHARED_SECRET>"
export TELEGRAM_PROXY_SECRET="<TG_SHARED_SECRET>"
```

For the single Worker deployment, set `TELEGRAM_BOT_TOKEN` only as a
Cloudflare Worker Secret. Never set it in the VM. Configure
`TG_ALLOWED_USER_IDS` and `TG_ALLOWED_CHAT_IDS` as comma-separated numeric
IDs matching `allowed_user_ids` and `allowed_chat_ids` in `config.json`.
The Worker fails closed when both allowlists are empty.

- Never in `config.json` (the validator rejects
  `fast_path_api_key` and friends), never in the hook script,
  never in git.
- Both variables must be present in the environment of the
  **daemon process**. On POSIX `.fast-path.env` can supply only
  `FAST_PATH_API_KEY`; `TELEGRAM_PROXY_SECRET` must be injected separately
  through the protected service environment. The `.fast-path.env` file
  must be regular, non-symlink, owned by the daemon UID and mode `0600` or stricter. Use `umask 077`
  before creating it, then `chmod 600 .fast-path.env`.
- On Windows, `.fast-path.env` is deliberately ignored; inject both values
  into the daemon process through a protected launcher/task environment.
  A regular user environment variable is plaintext in the user profile.
- In Muse Secure VM the daemon and worker run as the same root identity;
  the worker can still read both shared secrets from the daemon environment.
  This is not a same-identity isolation boundary. The real Telegram bot
  token remains only in the Cloudflare Worker Secret. If the key is absent or unsafe, Fast Path stays off and Muse
  remains available.

## 3. Configure (start in manual routing)

Add to `config.json` (keep the file 0600; back it up first):

Single-Worker proxy route (AI and Telegram API; requires `AI_SHARED_SECRET`, `TG_SHARED_SECRET`, `TELEGRAM_BOT_TOKEN` Worker Secret, and the two Worker allowlist vars):

The Worker uses a SQLite-backed Durable Object binding named `STATE`
(migration `v1`) for atomic nonce replay protection, rate/daily counters,
update cursors and file/query capabilities. It does not use a KV namespace
for per-request state. Keep the Cloudflare account on Workers Free if a
hard no-charge boundary is required; the documented free quotas cause
operations to fail when exceeded rather than creating overage charges.


```json
"fast_path_enabled": true,
"fast_path_provider": "custom",
"fast_path_model": "@cf/qwen/qwen3.8-27b",
"fast_path_base_url": "https://telegram-bridge.<subdomain>.workers.dev/ai/v1",
"telegram_api_base": "https://telegram-bridge.<subdomain>.workers.dev/tg",
"bot_token": "",
"fast_path_timeout_seconds": 20,
"fast_path_max_concurrency": 2,
"fast_path_max_output_tokens": 1024,
"fast_path_routing": "manual",
"fast_path_daily_request_cap": 150
```

Direct Cloudflare route instead uses `"fast_path_provider":
"cloudflare"` and `"fast_path_base_url":
"https://api.cloudflare.com/client/v4/accounts/<ACCOUNT_ID>/ai/v1"`.

```json
"fast_path_enabled": true,
"fast_path_provider": "cloudflare",
"fast_path_model": "<exact model id from the catalog>",
"fast_path_base_url": "https://api.cloudflare.com/client/v4/accounts/<ACCOUNT_ID>/ai/v1",
"fast_path_timeout_seconds": 20,
"fast_path_max_concurrency": 2,
"fast_path_max_output_tokens": 1024,
"fast_path_routing": "manual",
"fast_path_daily_request_cap": 150
```

Groq/OpenRouter may omit `fast_path_base_url` (preset default).
Local: `"fast_path_provider": "local"` and
`"fast_path_base_url": "http://127.0.0.1:8080/v1"` (plaintext HTTP
is accepted only for localhost + provider `local`).

## 4. Restart the daemon and verify

Restart the daemon the usual way for your deployment, then check
`daemon.log` for `fast_path workers started ...`. Send:

- `/fast سلام` → answered by the fast provider.
- `/muse سلام` → answered by the Muse worker (always).
- A photo / forwarded message / reply → Muse path (ineligible).

Any provider error, timeout, 429 or exhausted daily cap releases
the claim and the request is answered by Muse instead — the user
sees a slower reply, never a lost one.

## 5. Measure, then (optionally) auto routing

Run the 20-request protocol in
[PERFORMANCE_REPORT.md](PERFORMANCE_REPORT.md). If latency and
Persian quality hold, set `"fast_path_routing": "auto"` so plain
operator text uses the fast path and everything else (media,
commands, replies, instructions, non-operator actors, `/muse`)
stays on Muse. `"off"` disables routing without removing config.

## Rollback

Set `"fast_path_enabled": false` (or routing `"off"`) and restart
the daemon: behaviour returns exactly to the pre-fast-path bridge.
Removing `FAST_PATH_API_KEY` from the environment also disables it
at next restart. `fast_path_state.json` (daily counter) can be
deleted safely; it is recreated. No queue format changed, so
rolling back the code branch is equally safe.
