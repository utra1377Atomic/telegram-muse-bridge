# Telegram Muse Bridge 1.2.0

This document describes a pre-release candidate combining Muse Secure VM
runtime integration, the optional OpenAI-compatible Fast Path and the
production-hardening branch `feat/production-hardening-1.2.0`. It is not a
stable release announcement. The Muse queue remains the default; Fast Path
is disabled unless explicitly enabled.

## Highlights

- File-queue bridge between Telegram and Muse with bounded claims,
  heartbeat/status reporting, cancellation tombstones, media handling,
  Rich messages and operator allowlists.
- Optional Cloudflare Workers AI, Groq, OpenRouter or local llama.cpp
  Fast Path with manual routing, local request cap, timeout/cooldown and
  fallback to Muse.
- Typing indicator renewal with error visibility, retry/backoff and loop
  liveness recovery.
- Queue backpressure that leaves a full-queue Telegram update unacknowledged,
  plus 7-day default TTL for unclaimed requests with tombstoned archival.
- Aggregate 512 MiB default media-cache quota with retryable disk-pressure
  behavior, orphan partial cleanup and `/status` usage reporting.
- Claim-lock serialized TTL expiry with fresh-claim and active-media
  protection; album backpressure redelivery no longer leaves a ghost
  in-memory manifest.
- CI run #70 passed all 9 OS/Python jobs (383 tests per job); see
  `TEST_REPORT.md` for scope and known live-test exclusions.
- Hardening for corrupt cancellation state, outbound attachment
  confinement, secret-file handling and Worker proxy request/quota checks.
- History persistence failures are visible in operator status.
- Installation, recovery, security, provider and release documentation.

## Compatibility and operational notes

- Python 3.11 or newer. The daemon uses the Python standard library.
- Typing defaults to Telegram's `sendChatAction("typing")`; it is a
  best-effort transient indicator, not a persistent status.
- Fast Path is OFF by default. Existing configurations without Fast Path
  keys keep the Muse path.
- The default local/Worker cap is 150 requests/day; this is not a hard
  billing limit. Provider quotas/pricing and model availability can change.
- Remote Fast Path sends message text and recent history to the selected
  provider. Review the provider's current data terms before use.
- Queue, history and media remain plaintext at rest. In the documented
  Muse Secure VM deployment, daemon and worker share a root identity;
  this is not a secret-isolation boundary.
- Neither exactly-once nor at-least-once Telegram delivery is guaranteed.
  See SECURITY.md, ARCHITECTURE.md and RELEASE_CHECKLIST.md.

## Validation

Consult the exact tagged commit's GitHub Actions run and
RELEASE_CHECKLIST.md. Automated tests use mocked Telegram APIs; live Test
Bot, real Muse worker wake and real Windows desktop acceptance remain
separate gates.
