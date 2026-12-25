# telegram-bridge-ai (Cloudflare Worker proxy)

OpenAI-compatible `POST /v1/chat/completions` in front of Workers AI,
so the bridge daemon never holds a Cloudflare API token. The model is
called through the internal **AI binding** (`env.AI`) — no token in
code, config, or the VM.

## Security model

- The daemon authenticates with `SHARED_SECRET`: a random,
  single-purpose secret. Compromise costs only this Worker's capped
  free quota; it grants no Cloudflare account access. Revoke/rotate
  by changing the Worker secret and the daemon env value.
- Model is forced server-side (`MODEL` var); client `model` is ignored.
- Daily cap (`DAILY_CAP`, default 400/UTC day) and per-minute rate
  limit (`RATE_PER_MIN`, default 20) in KV. KV counters are
  approximate (eventual consistency) — a quota brake, not a ledger;
  the daemon's own persistent cap stays primary.
- Input validation: ≤40 messages, roles system/user/assistant,
  ≤16000 chars/message, ≤64000 total, body ≤256 KiB, no streaming,
  `max_tokens` clamped to ≤4096. Model thinking is ON by default;
  the daemon sends `thinking:false` only for simple short asks.
- Message content is never logged; errors never echo content/secrets.
- The previously created Workers AI API token is **not needed** by
  this design and can be deleted in the dashboard.

## Deploy (wrangler)

```sh
cd cloudflare-worker
wrangler kv namespace create LIMITS   # put the id in wrangler.toml
wrangler secret put SHARED_SECRET     # random value, e.g. openssl rand -hex 32
wrangler deploy
```

Then point the daemon at it (see ../MIGRATION_GUIDE.md):
`fast_path_provider: "custom"`,
`fast_path_base_url: "https://telegram-bridge-ai.<subdomain>.workers.dev/v1"`,
`fast_path_model: "@cf/qwen/qwen3.8-27b"`, and
`FAST_PATH_API_KEY=<the shared secret>` in the daemon environment only.

## Tests

```sh
node --test worker.test.mjs
```
