# Performance Report — Fast Path

Date: 2026-12-25. Release candidate branch: `release/v1.2.0-rc.1`.

## Current path (Muse worker) — MEASURED

End-to-end latency observed live on 2026-12-25 in the Muse Secure
VM deployment: **~28 s** per message (dominated by hook poll
interval + worker wake + model time; single-operator observation,
not a controlled benchmark).

## Fast path — smoke-tested once; NOT BENCHMARKED

The earlier deployment report records a successful Cloudflare Worker
health check, wrong-secret rejection and one Persian completion: ~3.7 s
through curl and ~2.7 s through the bridge adapter, using ~41.9 Neurons.
These are inherited single-request smoke measurements, **not repeated
independently in this release pass and not a controlled benchmark**.
They do not establish median/p95 performance, sustained throughput or
quality across representative prompts.

The release candidate verifies adapter mechanics against mocked providers
and a local HTTP server: eligibility/routing, claim fencing, fallback,
cooldown, 429/timeout, cancellation and local quota state. Run the
20-request protocol below before enabling automatic routing.

Local model data point (2026-12-25 research): llama.cpp in the VM
is fast, but the tested 0.5B model's Persian quality was poor;
1.5B/3B were **NOT TESTED**, so local is not a quality-proven
option yet.

## Measurement protocol (run after adding a key)

1. Enable the fast path per [MIGRATION_GUIDE.md](MIGRATION_GUIDE.md)
   with `fast_path_routing: "manual"` first.
2. Send **20** representative Persian prompts alternating
   `/fast <prompt>` and `/muse <prompt>` (same prompt set both
   ways), spaced to stay under provider RPM limits.
3. From `daemon.log`, collect per-request stage timings
   (`fast_path model_start / first_response / model_end /
   replied elapsed_s=...`) — logs carry no message content.
4. Record: provider, exact model id, date/time (Asia/Tehran),
   median and p95 of (a) provider time, (b) end-to-end
   (message sent → reply visible), error/429 count, and daily-cap
   consumption in `fast_path_state.json`.
5. Compare against the ~28 s Muse baseline measured the same way;
   only then switch `fast_path_routing` to `auto` if quality and
   latency both hold. Append the table here with raw numbers —
   do not replace this section's NOT MEASURED note until then.
