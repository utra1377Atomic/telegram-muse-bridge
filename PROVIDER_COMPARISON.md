# Provider Comparison — Zero-Cost Fast Path

Research date: 2026-12-25. Figures below are from provider
documentation/pricing pages consulted that day (Cloudflare
`developers.cloudflare.com` Workers AI pricing; Groq
`console.groq.com` rate-limit docs; OpenRouter `openrouter.ai`
free-model docs; Google AI `ai.google.dev` terms/region pages).
**No provider was called with a real key during this work**, so
every quota/latency figure is **UNVERIFIED** until the measurement
protocol in [PERFORMANCE_REPORT.md](PERFORMANCE_REPORT.md) runs with
an operator key. Free tiers change without notice; re-check before
relying on any number here.

| Provider | Free quota (2026-12-25 research) | Candidate model | Interface | Verdict |
|---|---|---|---|---|
| **Cloudflare Workers AI** | 10,000 Neurons/day free | Qwen3-30B-A3B class (exact catalog id: copy from dashboard, UNVERIFIED here); ~500 requests/day estimated from Neuron pricing — **estimate, UNVERIFIED** | OpenAI-compatible `POST /client/v4/accounts/<ACCOUNT_ID>/ai/v1/chat/completions` | **Best option**: largest effective daily budget, no card for the free allocation |
| Groq | ~10 RPM / 100 RPD on the candidate model | `qwen/qwen3.8-27b` | OpenAI-compatible `https://api.groq.com/openai/v1` | Good fallback; daily request cap is the binding limit |
| OpenRouter `:free` | ~20 RPM / 50 RPD | any `:free` model (copy exact id from catalog) | OpenAI-compatible `https://openrouter.ai/api/v1` | Usable; smallest daily budget, free-model availability varies |
| Local llama.cpp (`llama-server`) | No quota; bounded by VM CPU/RAM | 0.5B tested: fast in-VM but Persian quality poor; 1.5B/3B **NOT TESTED** | OpenAI-compatible `http://127.0.0.1:8080/v1` | Zero external dependency; quality unproven at usable sizes |
| Gemini (free tier) | — | — | — | **Rejected**: free-tier data may be used for training, and Iran is not in the supported-regions list (2026-12-25 research) |
| Cerebras / Mistral / GitHub Models / Hugging Face | — | — | — | **Rejected** in the 2026-12-25 research (quota, terms, or fit); details not re-verified in this branch |

Notes:

- All four accepted backends speak OpenAI-compatible chat
  completions, so one adapter (`fast_path.py`) serves all of them;
  switching provider is a config change, not code.
- Message text + recent per-chat history **leave the VM** to the
  chosen provider (except `local`). Eligibility is operator-only
  plain text, but the operator must still accept the provider's
  data policy; re-read it at key-creation time (UNVERIFIED here).
- The local daily cap (`fast_path_daily_request_cap`, default 400)
  is a safety brake below the estimated Cloudflare budget; provider
  429s additionally trigger cooldown + fallback to Muse.
- No speed claim is made for any provider: see
  [PERFORMANCE_REPORT.md](PERFORMANCE_REPORT.md) (NOT MEASURED).
