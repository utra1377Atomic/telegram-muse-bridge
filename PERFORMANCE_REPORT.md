# Performance Report — Fast Path

Date: 2026-12-25. Branch: `feat/fast-path-zero-cost`.

## Current path (Muse worker) — MEASURED

End-to-end latency observed live on 2026-12-25 in the Muse Secure
VM deployment: **~28 s** per message (dominated by hook poll
interval + worker wake + model time; single-operator observation,
not a controlled benchmark).

## Fast path — NOT MEASURED

No provider API key was available during implementation, so
**no fast-path latency number exists yet**. Any claim like "replies
in ~2 s" would be fabricated. What is verified locally is only the
mechanics: claim race vs the 5 s hook, fallback, cooldown, quota
cap, fencing and cancel — against mock providers and a local HTTP
server (`tests/test_fast_path.py`, 33 tests).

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
