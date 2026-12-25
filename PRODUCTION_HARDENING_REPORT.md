> **Addendum — durable delivery intent (2026-12-26; supersedes the older delivery-semantics paragraph below):** The PR branch now contains an append-only, fsync-backed intent journal in `delivery_intent.py`, wired into reply, outbound, draft, inline-answer/fallback and multipart delivery calls. It records `PREPARED` before `IN_FLIGHT`, then `CONFIRMED`, retryable `PREPARED`, or `AMBIGUOUS`. On process restart, unresolved `IN_FLIGHT` entries are persisted as `AMBIGUOUS`; matching confirmed operations are not resent, and ambiguous ones are returned as parked without retry. The journal stores method/fingerprint/operation metadata, not message content or media bytes. Six crash/retry regression tests were added, including crash after PREPARED, crash after possible acceptance before confirmation, restart with IN_FLIGHT, confirmed replay suppression, pre-send transient retry and fingerprint mismatch fail-closed. **These are source-level changes and authored tests, not yet CI-verified on the current HEAD.** Draft updates use unique ephemeral operation IDs because draft content is expected to change. Residual limitations: no Telegram idempotency key; a crash after IN_FLIGHT but just before the actual socket write is conservatively ambiguous and may require operator reconciliation; the append-only journal has no compaction/retention policy yet; delivery intent metadata is not encrypted by the optional queue encryption; Windows directory fsync is unavailable through this implementation; calls outside the decorated delivery scopes (e.g. typing indicators and unrelated administrative API calls) are not journaled. No Exactly Once or At Least Once guarantee is claimed.

# Production hardening report — Telegram Muse Bridge

## Scope and current revision

- Branch: `feat/production-hardening-1.2.0`
- Commit verified by current CI: `3bc2eb2d3ac2755787fb0b8251df0aeed3462e6e`
- CI: [run #70](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51819544830), **9/9 jobs passed** on Ubuntu/Windows/macOS × Python 3.11/3.12/3.13; 383 unittest cases per job.
- This is a hardening branch, not a stable release or a claim of 9.5/10.

## Improvements implemented in this branch

### Queue integrity and backpressure
- `max_pending_requests` defaults to 1,000.
- Counting capacity and publishing a request are under the same lock.
- If the queue is full or cannot be inspected, the current Telegram update is not acknowledged, does not increase poison/dead-letter counters, and is retried after capacity is freed.
- The operator status reports current queue capacity and backpressure.

### Request lifetime and claim fencing
- Unclaimed requests expire after seven days by default; `request_ttl_seconds: 0` disables the policy.
- Active leases are preserved using the larger of configured lease and Muse's `LEASE` environment value.
- TTL expiry serializes with the shared hook/daemon `claims.lock`, rechecks the claim generation, and persists cancellation before archival.
- Requests with an existing reply, a fresh claim, a newly-created claim, or queued/in-flight media work are not expired.
- Expired request payloads are archived in `queue/failed/`; late replies are suppressed by cancellation tombstones.

### Media disk/resource control
- `max_media_cache_mb` defaults to 512 MiB and cannot be configured below `max_download_mb`.
- Concurrent downloads reserve their worst-case per-file budget before streaming.
- Cache pressure leaves requests pending and retries later without consuming the download failure-attempt budget.
- `/status` reports actual cache usage and configured limit.
- Orphaned hidden `.tmp` media files older than one hour are pruned; fresh partials and valid recent media are preserved. Setting `media_retention_days: 0` disables time-based pruning.

### Recovery and user-visible behavior
- A rejected first album-member write under backpressure clears its in-memory manifest; Telegram redelivery can create the durable placeholder rather than being incorrectly ACKed as a duplicate.
- Typing checks Telegram's actual `ok` response, retries with bounded backoff/429 `retry_after`, advances success timestamps only after acceptance, and restarts a stopped renewal thread.
- Earlier hardening remains included: fail-closed corrupt cancellation state, handle-bound Windows attachment confinement, visible history persistence failures, safer POSIX Fast Path secret-file handling, and bounded/fail-closed Cloudflare Worker request/quota checks.

## Verification performed

- GitHub Actions run #70: all nine OS/Python jobs successful.
- 383 unittest cases executed in every matrix job.
- The workflow's offline regression checks reported `ALL PASS`.
- Test coverage includes concurrent queue admission, full-queue offset preservation, TTL/claim races, active media lease protection, aggregate cache reservations, media retry preservation, album redelivery, typing API failures, and previous security regressions.

## Remaining release blockers — not fixed by documentation

1. **Muse worker/daemon privilege boundary:** the documented Muse Secure VM runs both under the same root identity. The worker can read the bot token and other same-identity files. Prompt instructions and file mode 0600/0700 are not a security boundary. Fixing this requires a verified platform-supported process/user/container isolation model; the current Muse hook interface has not demonstrated one.
2. **Plaintext at rest:** queue requests/replies, history, downloaded media, outbox and failed archives are plaintext. No authenticated encryption/key-management migration has been implemented.
3. **Telegram delivery semantics:** Telegram send methods do not provide an idempotency key. A crash after Telegram accepts a send but before local progress is persisted leaves an unavoidable ambiguous window. Neither exactly-once nor at-least-once delivery is claimed.
4. **Live Muse/Telegram validation:** no live Test Bot E2E, real worker wake, or VM-stop/restart recovery has been performed by this branch's CI.
5. **Real desktop acceptance:** Windows GitHub-hosted CI is not a substitute for testing actual Windows 10/11 Task Scheduler, ACLs and user-session behaviour.
6. **Delivery throughput:** one sequential delivery worker means a long upload can delay later outbound replies.
7. **Fast Path cost/performance:** one inherited smoke measurement is not a controlled benchmark; request-count caps are not a Neuron/billing ceiling. Remote providers receive message text and recent history.

## Quality assessment

A numerical score of 9.5/10 across security, reliability, performance and release readiness is **not justified** while blockers 1–5 remain open. The CI result demonstrates cross-platform automated regression health, not production security or live service reliability. A 9.5 release decision requires the relevant acceptance gates to be closed with evidence, not merely a higher unit-test count.
