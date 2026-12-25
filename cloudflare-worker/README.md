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
- Daily request cap (`DAILY_CAP`, default **150/UTC day**) and
  per-minute cap (`RATE_PER_MIN`, default 20) in KV. KV is eventually
  consistent and same-key writes are limited to one/second; counters
  are a best-effort brake, **not an atomic ledger**. If KV throttles or
  is unavailable, the Worker returns 503 without calling the model and
  the bridge falls back to Muse. The daemon's persistent local cap stays
  primary.
- This is a request-count limit, not a Neuron/billing ceiling. Workers AI
  currently documents a 10,000-Neuron daily free allocation. Above that,
  a Paid Workers plan is billed; prompt/output size changes consumption.
  No request-count cap can guarantee $0. Keep the Cloudflare account on
  the Free plan and monitor usage if paid use is unacceptable.
- The current model ID is `@cf/qwen/qwen3.8-27b`; verify the live model
  catalog and price before deployment.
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
