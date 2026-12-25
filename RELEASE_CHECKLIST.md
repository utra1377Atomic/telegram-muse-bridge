# Superseding verification status — 2026-12-26

This section supersedes stale candidate/CI statements and conflicting historical checkboxes below. It is an evidence ledger, not release approval.

## Exact current candidate and CI

- Branch: `feat/production-hardening-1.2.0`
- Previously audited HEAD: `d3f4cb02d4f9a3fc329f1c6c73b9b202dd6340ef`
- PR #1: open, Draft, not merged.
- Push run [51859191622](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51859191622): API status `pending`, zero jobs returned.
- PR run [51859196955](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51859196955): API status `pending`, zero jobs returned.
- Older push run [51854670148](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51854670148): completed/cancelled; its SHA is `9fc7e7faebeea81a068fff54eacca89e91210f77`, not the candidate.
- Older PR run [51854675199](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51854675199): completed/cancelled; its SHA is `9fc7e7faebeea81a068fff54eacca89e91210f77`, not the candidate.
- No green 10-job matrix has been verified on `d3f4cb0`. No test logs exist for the two pending runs because no jobs have been created.

## Delivery journal / compaction

- Durable Intent code and regression tests exist in `delivery_intent.py` and `tests/test_delivery_intent.py`.
- The source includes `delivery_intent.compact()`, scheduled compaction, atomic replacement and interruption/retention tests. Therefore the older statement that the journal is append-only and lacks compaction is stale.
- PREPARED is persisted before send; IN_FLIGHT recovered after restart becomes AMBIGUOUS; ambiguous operations are parked and not blindly retried.
- This is not Exactly Once or At Least Once delivery. Ambiguous outcomes can result in loss or duplication and require reconciliation.
- These tests are not verified as passing on the exact candidate until CI completes.

## Encryption / media scope

- Daemon-owned Outbox copies use AES-256-GCM and are read/decrypted in memory for Multipart; the original user-owned source is not modified or deleted.
- This does not mean all user/Muse source files are encrypted. User-owned Outbox source files remain plaintext under filesystem ACLs by contract.
- Downloaded queue media can have encrypted sidecars, but a plaintext compatibility lease is materialized while Muse reads it. Full end-to-end encryption at every boundary is not established.
- The Outbox key `BRIDGE_STORAGE_KEY` is required for local-file Outbox delivery even when general storage encryption is disabled.

## Mock automation versus integrated E2E

- Python daemon tests and Worker Node tests exist as separate mocked suites. Worker tests use a simulated Durable Object SQL state implementation.
- No single integrated Daemon → Worker/DO → Mock Telegram/Muse harness has been added or run in this verification pass.
- No live Telegram Test Bot, deployed staging Worker, real Muse runtime, Windows desktop acceptance, or production Worker/source parity has been verified.
- Therefore integrated E2E remains **NOT VERIFIED**; existing component tests must not be described as a completed integrated E2E.

## Release gate — current

- [ ] 10/10 CI jobs green on one exact final SHA.
- [ ] Integrated local mock E2E across Daemon, Worker/DO, Telegram and Muse, including actor_trust, malicious Forward/Caption, encrypted media/Outbox Multipart, HMAC/Replay/Allowlist, crash/restart/AMBIGUOUS and source preservation.
- [ ] Dedicated Test Bot E2E and real Muse wake/restart recovery.
- [ ] Windows desktop acceptance.
- [ ] Staging Worker deployment and protocol/source parity review.
- [ ] Security/operations sign-off, backups and restoration test.
- [ ] Final review of all send paths and release documentation.

PR #1 must remain Draft and release status NO-GO until the required gates above are evidenced. Do not modify `main`, the production Worker, or the live bot as part of this checklist.

---

> **Delivery intent addendum (2026-12-26):** The PR branch now implements the journal and crash-injection tests described in `PRODUCTION_HARDENING_REPORT.md`. This does not close the release gate until CI passes on the exact final commit and review confirms every send path. The journal is append-only and lacks compaction; this remains a release/operations item.

# Release checklist — Telegram Muse Bridge 1.2.0

## Current candidate

- Candidate marker: `v1.2.0-rc.1` (pre-release marker; no stable tag published)
- Current hardening branch: `feat/production-hardening-1.2.0`
- Verified code commit: `3bc2eb2d3ac2755787fb0b8251df0aeed3462e6e`
- Status: hardening candidate; not a stable production release.
- The branch combines Muse Secure VM integration, optional Fast Path and
  release hardening. The Fast Path remains OFF by default.
- Current code CI: [run #70](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51819544830), 9/9 green, 383 tests per matrix job.

A green GitHub Actions matrix proves tests passed in GitHub-hosted runners.
It does not prove a user's Windows desktop, Muse account, Telegram bot or
deployed Cloudflare Worker works end to end.

## Required before stable 1.2.0

- [x] All 9 CI jobs passed on the verified code commit: Ubuntu, Windows and macOS ×
  Python 3.11, 3.12 and 3.13 (run #70).
- [x] Queue backpressure verified with a full synthetic queue: Telegram
  offset does not advance, the update is not dead-lettered, and polling
  resumes after capacity is freed.
- [x] Request TTL verified with active/stale claims, existing replies,
  Muse's longer environment lease, claim-creation race, queued/in-flight
  media work, cancellation tombstones and archive behavior.
- [x] Aggregate media-cache quota verified under concurrent reservations,
  including retry-without-consuming-attempts when the cache is full.
- [x] Album redelivery after a capacity rejection verified; the in-memory
  manifest is discarded and Telegram redelivery creates the durable request.
- [x] Orphan partial media cleanup and `/status` cache-usage reporting
  verified by regression tests.
- [ ] Live Telegram E2E with a dedicated Test Bot only: inbound text,
  Persian/English, long reply, media download, outbound attachment,
  `/cancel`, failed send, daemon restart and offset/recovery.
- [ ] **Typing indicator:** on the Test Bot, verify typing appears after
  the grace period, remains visible through a long Muse response, renews
  during processing, stops once a reply is queued, behaves correctly in a
  forum topic, and falls back without blocking replies when Telegram returns
  429/403 or is unreachable.
- [ ] Muse runtime: prove an enabled hook produces a real worker wake and
  reply; verify recovery after VM stop/restart. Dry-run `silent` output is
  not proof of a real wake.
- [ ] Windows desktop acceptance on Windows 10 22H2 or Windows 11:
  install/upgrade/uninstall, Task Scheduler, Interactive logon, ACLs,
  instance lock, attachment confinement and daemon restart.
- [ ] Fast Path: verify the deployed Worker matches the source commit;
  test secret rotation, wrong-secret rejection, body limit, quota
  exhaustion, KV outage, fallback, `/fast` and `/muse`. Run the 20-prompt
  Persian latency/quality protocol before enabling automatic routing.
- [ ] Cost: verify provider account plan and billing state. A request-count
  cap is not a Neuron or billing ceiling. Do not assume third-party free
  tiers are permanent or available in every region.
- [ ] Security: decide whether plaintext at rest and same-UID/root worker
  access to secrets are acceptable. If not, do not deploy until privilege
  separation and encryption-at-rest are implemented and tested.
- [ ] Operations: configure backups and test restoration; monitor disk
  space, queue age, log rotation, failed/dead-letter state and recovery.

## Verified in automation (scope)

- Unit and integration suites use mocked Telegram APIs and synthetic queue
  data; they do not call a live Telegram bot.
- Cloudflare Worker tests simulate requests and KV; they do not deploy or
  modify a live Worker.
- Release hardening covers corrupt cancellation state, handle-bound Windows
  attachment checks, visible history persistence failures, safer POSIX
  Fast Path secret-file loading, bounded UTF-8 Worker request bodies,
  fail-closed quota-service errors, typing API response/retry/liveness,
  bounded queue admission, TTL/claim fencing, media-cache quota and
  album backpressure recovery.
- Fast Path is OFF by default; Muse remains the fallback path.
- Neither exactly-once nor at-least-once delivery is guaranteed.

## Explicit limitations in this RC

1. Plaintext at rest: requests, replies, drafts, outbound, failed files,
   history and downloaded media are not encrypted by the bridge.
2. Same identity is not isolation: the documented Muse Secure VM profile
   runs daemon and worker as root. File mode 0600/0700 does not prevent a
   same-identity worker from reading the bot token or Fast Path key.
3. DPAPI/Credential Manager integration is not implemented on Windows.
4. Queue TTL applies only to unclaimed requests (default 7 days). Active
   claims and queued/in-flight media work are preserved. Expired payloads
   are archived under failed-file retention; operators still need to monitor
   queue age, archive volume and disk usage.
5. Delivery is sequential. A long upload can delay later outbound messages.
6. Ambiguous Telegram send outcomes are parked for operator review. A crash
   around API success can cause loss or duplication.
7. No 24/7 guarantee: PC-off, VM sleep/stop, provider outages and Muse
   platform restarts require real operational testing.

## Dedicated Test Bot protocol

1. Create a fresh bot with BotFather and allowlist only the test operator.
2. Confirm one daemon poller owns that test token.
3. Test text, Persian and English, long response, image/document, outbound
   attachment, `/cancel` and a deliberately failed send.
4. Verify typing in a private chat and (where used) a forum topic; force a
   temporary API error and confirm replies continue while typing retries
   with backoff.
5. Restart the daemon and host/runtime; confirm offset, pending work and
   operator-visible status.
6. With Fast Path off, prove Muse handles work. Then enable manual routing
   and compare the same 20 prompts with `/fast` and `/muse`.
7. Revoke the test token and Worker shared secret; remove test data and
   verify that secrets do not appear in logs or Git.

Never place tokens, API keys, personal Telegram messages or private data in
GitHub issues, pull request comments, Actions logs or this repository.
