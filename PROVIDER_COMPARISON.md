# Provider Comparison — Zero-Cost Fast Path

Research date: 2026-12-25. Figures below are from provider
documentation/pricing pages consulted that day (Cloudflare
`developers.cloudflare.com` Workers AI pricing; Groq
`console.groq.com` rate-limit docs; OpenRouter `openrouter.ai`
free-model docs; Google AI `ai.google.dev` terms/region pages).
The repository records a live Cloudflare Worker smoke test in
[TEST_REPORT.md](TEST_REPORT.md); this was not a controlled benchmark.
Other providers were not tested with real keys. Re-check free-tier
limits, model availability and data terms before use; they change
without notice.

| Provider | Free quota (2026-12-25 research) | Candidate model | Interface | Verdict |
|---|---|---|---|---|
| **Cloudflare Workers AI** | 10,000 Neurons/day free allocation; above this, a Paid Workers plan is billed | `@cf/qwen/qwen3.8-27b` (official model ID) | Worker proxy with internal AI binding; daemon uses a Worker-specific shared secret | **Best-supported option in this repo**, but not guaranteed $0: usage varies with prompt/output and request count is not a billing ceiling |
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
- The local and Worker daily request cap now default to **150**. The
  recorded single smoke request used ~41.9 Neurons, which would imply
  ~6,285 Neurons for 150 identical requests. This is an extrapolation
  from one request, not a safe bound: longer prompts or outputs can use
  more. KV counters are best-effort, not a billing ledger. On a Cloudflare
  Paid plan, usage beyond the daily free allocation can be billed. If $0
  is a hard requirement, keep the account on the Free plan (where usage
  beyond the allocation is rejected) and monitor the usage dashboard.
- No speed claim is made for any provider: see
  [PERFORMANCE_REPORT.md](PERFORMANCE_REPORT.md) (NOT MEASURED).
