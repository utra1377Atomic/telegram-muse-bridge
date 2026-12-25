# Migration Guide — Enabling the Zero-Cost Fast Path

The fast path is **off by default**; an existing `config.json`
without any `fast_path_*` fields stays valid and behaviour is
unchanged (covered by tests). Code changes take effect only on
daemon restart. Nothing here requires touching the hook.

## 1. Get a free key (pick one provider)

- **Cloudflare Workers AI via Worker proxy (recommended, no API
  token in the VM):** deploy `cloudflare-worker/` (see its README).
  The Worker calls the model through the internal AI binding; the
  daemon only holds a random shared secret for that Worker.
  Model `@cf/qwen/qwen3.8-27b` (the earlier Qwen3-30B-A3B class was
  deprecated/removed from the catalog, verified 2026-12-25).
  Free allocation at research time: 10,000 Neurons/day
  (UNVERIFIED — see [PROVIDER_COMPARISON.md](PROVIDER_COMPARISON.md)).
  A Workers AI API token is **not** needed for this route and any
  previously created one can be deleted.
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
export FAST_PATH_API_KEY="<your key>"
```

- Never in `config.json` (the validator rejects
  `fast_path_api_key` and friends), never in the hook script,
  never in git.
- The variable must be present in the environment of the
  **daemon process**. systemd: `EnvironmentFile=` (0600 file).
  Windows Task Scheduler: set it in the task's environment /
  user environment and restart the task.
  Muse Secure VM: the hook spawns the daemon, so the key must be
  in that spawn environment — the exact persistent mechanism is
  **UNVERIFIED**; after restart check `daemon.log` for
  `fast_path workers started` vs the `FAST_PATH_API_KEY is not
  set` warning. If the warning appears, the fast path stays off
  and the Muse path is untouched (fail-safe, by design).
- In this VM everything runs as root, so the key is readable by
  any same-identity process (`/proc/<pid>/environ`); see
  [SECURITY_AUDIT.md](SECURITY_AUDIT.md). Use a dedicated,
  revocable, quota-limited free key — nothing else.

## 3. Configure (start in manual routing)

Add to `config.json` (keep the file 0600; back it up first):

Single-Worker route (AI at `/ai/...`, Telegram proxy at `/tg/...`;
owner sets `TELEGRAM_BOT_TOKEN` as a Worker secret in the dashboard,
daemon env holds only `FAST_PATH_API_KEY` + `TELEGRAM_PROXY_SECRET`):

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
"fast_path_daily_request_cap": 400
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
"fast_path_daily_request_cap": 400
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
