# Release checklist — Telegram Muse Bridge 1.2.0

## Current candidate

- Candidate: `v1.2.0-rc.1`
- Branch: `release/v1.2.0-rc.1`
- Status: release candidate; not a stable production release.
- The branch combines Muse Secure VM integration, optional Fast Path and
  release hardening. The Fast Path remains OFF by default.

A green GitHub Actions matrix proves tests passed in GitHub-hosted runners.
It does not prove a user's Windows desktop, Muse account, Telegram bot or
deployed Cloudflare Worker works end to end.

## Required before stable 1.2.0

- [ ] All 9 CI jobs pass on the final commit: Ubuntu, Windows and macOS ×
  Python 3.11, 3.12 and 3.13.
- [ ] Queue backpressure is verified with a full synthetic queue: Telegram
  offset must not advance, the update must not be dead-lettered, and polling
  must resume after capacity is freed.
- [ ] Request TTL is verified with active/stale claims, existing replies,
  cancellation tombstones, archive retention and late-reply suppression.
- [ ] Aggregate media-cache quota is verified under concurrent downloads,
  including retry-without-consuming-attempts when the cache is full.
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
  fail-closed quota-service errors, and typing API response/retry/liveness.
- Fast Path is OFF by default; Muse remains the fallback path.
- Neither exactly-once nor at-least-once delivery is guaranteed.

## Explicit limitations in this RC

1. Plaintext at rest: requests, replies, drafts, outbound, failed files,
   history and downloaded media are not encrypted by the bridge.
2. Same identity is not isolation: the documented Muse Secure VM profile
   runs daemon and worker as root. File mode 0600/0700 does not prevent a
   same-identity worker from reading the bot token or Fast Path key.
3. DPAPI/Credential Manager integration is not implemented on Windows.
4. There is no queue TTL. Unclaimed requests can persist indefinitely;
   operators must monitor queue age and disk usage.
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
