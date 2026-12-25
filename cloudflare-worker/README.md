# telegram-bridge (single Cloudflare Worker, two surfaces)

One Worker fronts both bridge proxies, so neither real credential
ever enters the daemon VM:

- `POST /ai/v1/chat/completions` — OpenAI-compatible Workers AI fast
  path. The model is called through the internal **AI binding**
  (`env.AI`); no Cloudflare API token exists in code, config, or VM.
- `/tg/botproxy/<method>` and `/tg/file/botproxy/<file_path>` with the
  shared secret in the `X-Bridge-Secret` header (legacy
  `/tg/bot<secret>/...` URL form still accepted) —
  Telegram Bot API proxy. The real bot token lives only as the
  `TELEGRAM_BOT_TOKEN` Worker secret, set by the owner in the
  Cloudflare dashboard (Workers & Pages > telegram-bridge >
  Settings > Variables and Secrets). The Worker forwards to
  `api.telegram.org` with the real token.

## Security model

- Two **distinct** shared secrets: `AI_SHARED_SECRET` (daemon env
  `FAST_PATH_API_KEY`) and `TG_SHARED_SECRET` (daemon env
  `TELEGRAM_PROXY_SECRET`). Leaking one does not grant the other
  surface. Both are random, single-purpose, revocable; compromise
  costs only the capped free AI quota / this bot's API access until
  rotated — never Cloudflare account access.
- Model is forced server-side (`MODEL` var); client `model` ignored.
- Caps in one KV namespace with `ai:`/`tg:` key prefixes: AI daily
  cap (`DAILY_CAP`, default 400/UTC day), AI rate
  (`AI_RATE_PER_MIN`, default 20), Telegram rate (`TG_RATE_PER_MIN`,
  default 600). KV counters are approximate (eventual consistency) —
  a quota brake, not a ledger; the daemon's own persistent cap stays
  primary.
- AI input validation: ≤40 messages, roles system/user/assistant,
  ≤16000 chars/message, ≤64000 total, body ≤256 KiB, no streaming,
  `max_tokens` clamped to ≤4096. Model thinking is ON by default;
  the daemon sends `thinking:false` only for simple short asks.
- Telegram routes enforce an exact allowlist of the 36 Bot API
  methods the daemon actually calls; everything else (setWebhook,
  banChatMember, getChat, ...) is 403 even with a valid shared
  secret. File downloads reject path traversal; bodies are capped
  at the Bot API upload ceiling.
- Residual risk: the shared secret is a bearer credential — its
  holder can replay allowlisted requests until it is rotated
  (no per-request signing/nonce). TLS protects it in transit, it
  travels in a header rather than the URL, and the allowlist +
  rate limit bound the blast radius. Rotate `TG_SHARED_SECRET`
  and the daemon env together if exposure is suspected.
- Message content and tokens are never logged; errors never echo
  content/secrets. `GET /health` reports only booleans.
- The previously created Workers AI API token is **not needed** by
  this design and can be deleted in the dashboard.

## Deploy (wrangler)

```sh
cd cloudflare-worker
wrangler kv namespace create LIMITS   # put the id in wrangler.toml
wrangler secret put AI_SHARED_SECRET  # random, e.g. openssl rand -hex 32
wrangler secret put TG_SHARED_SECRET  # a different random value
wrangler secret put TELEGRAM_BOT_TOKEN  # owner only, real bot token
wrangler deploy
```

Then point the daemon at it (see ../MIGRATION_GUIDE.md):
`fast_path_provider: "custom"`,
`fast_path_base_url: "https://telegram-bridge.<subdomain>.workers.dev/ai/v1"`,
`fast_path_model: "@cf/qwen/qwen3.8-27b"`,
`FAST_PATH_API_KEY=<AI_SHARED_SECRET>`,
`telegram_api_base: "https://telegram-bridge.<subdomain>.workers.dev/tg"`,
`TELEGRAM_PROXY_SECRET=<TG_SHARED_SECRET>`, and `bot_token: ""`.

## Tests

```sh
node --test worker.test.mjs
```
