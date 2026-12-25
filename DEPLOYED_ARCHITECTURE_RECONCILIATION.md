# Deployment architecture reconciliation — 2026-12-25

## Purpose and evidence boundary

This note records an operator-provided description of the currently live deployment and separates it from what is present in this repository. It contains no secret values, account identifiers, bot tokens, or live endpoint credentials.

**Operator-reported live topology (not independently verified from deployed source in this repository):**

- The real Telegram bot token is stored only as a Cloudflare Worker Secret in one Worker named `telegram-bridge`.
- That Worker acts as the Telegram Bot API proxy and invokes the model through Cloudflare's internal AI binding.
- Muse and the VM have never received the Telegram bot token or a Cloudflare API token.
- The daemon holds only two low-privilege, revocable/rotatable shared secrets.
- The live bot is reported to be operating normally.
- The deployment is intended to remain zero-cost and does not use a VPS.

These facts materially reduce the impact of a same-UID Muse worker reading local credentials: the Telegram bot token and Cloudflare account credential are not reported to be present in the VM. They do **not** eliminate the risk from compromise of the two shared secrets, nor access to queue/history/media files.

## Source reconciliation completed on the PR branch

The operator supplied the operational Worker source at
`feat/fast-path-zero-cost:d2f19ea` (`cloudflare-worker/worker.js`) and
reported the running daemon as local commit `f9c1725`, with content
identical to the uploaded `daemon.py`.

The source branch and PR branch were **diverged**, not a safe fast-forward:
the PR branch was 108 commits ahead and 3 behind the supplied Worker branch
at the comparison point (merge base `4c905586130360058cf0cd241775230883226865`).
The entire branch was not merged. The PR selectively incorporated the
single-Worker topology and daemon proxy protocol while preserving the
production-hardening work already on the PR branch.

PR-branch integration includes:
- unified Worker name `telegram-bridge`, AI route `/ai/v1`, Telegram
  proxy route `/tg`, Workers AI `AI` binding and SQLite Durable Object `STATE`;
- daemon proxy mode via `telegram_api_base` and
  `TELEGRAM_PROXY_SECRET`, while retaining direct-token mode for
  compatibility; in proxy mode the real `bot_token` must be empty;
- Worker tests and daemon proxy-signature regression tests;
- updated Wrangler config, migration guide and security documentation.

**Live/development boundary:** the operator-reported live Worker remains
the supplied `d2f19ea` revision until the operator explicitly deploys
a reviewed replacement. The PR has not deployed anything to Cloudflare
and has not touched the live bot. The PR daemon's new signed protocol
is not wire-compatible with the old `d2f19ea` path-secret protocol;
do not upgrade the live daemon independently of a coordinated Worker
upgrade. The Worker changes in this branch are proposed code, not live
protection.

## Revised threat model for the operator-reported topology

### Reduced risks, conditional on the report being accurate

- Theft of the Telegram bot token by a Muse/VM process is no longer the primary same-UID risk if that token is exclusively held by the Cloudflare Worker Secret store and is never sent to the VM.
- Theft of a Cloudflare account API token from the VM is not in scope if no such token is installed there.
- A leaked daemon shared secret should have only the explicitly bounded capability of its Worker endpoint, and should be independently revocable.

### Residual risks that remain

- A same-UID/root Muse worker may read the two shared secrets from process environments, files, process metadata, or other local state, depending on how they are injected. File mode 0600 does not isolate against the same UID.
- If either shared secret authorizes arbitrary Telegram proxy operations, arbitrary AI calls, or broad Worker control, its practical blast radius may be larger than the term “low-value” suggests. The exact method/path/scope restrictions must be verified from deployed source and tests.
- Queue requests, replies, history, downloaded media, drafts, outbound payloads and failed archives remain plaintext at rest in the current repository implementation.
- A prompt-injected worker with queue write access may forge replies or outbound actions inside allowlisted chats, read conversation history/media, or stage permitted outbox attachments. Allowlisting limits destinations; it does not make worker output trustworthy.
- The Cloudflare Worker receives message content needed for Telegram proxying and/or model inference. This is a data-processing trust boundary and must be documented; no claim of end-to-end encryption is made.
- The PR branch replaces per-request KV counters with a SQLite-backed Durable Object for atomic nonce, quota, cursor and capability state. Free-plan limits still apply; application caps do not guarantee zero cost if the account is moved to a paid plan.
- Same-UID compromise can still disrupt the daemon, alter queue state, or cause denial of service even if it cannot recover the Telegram token.

## Required verification before raising the security score above 9.5

1. Obtain the exact deployed Worker source/revision through a secret-free export or repository reference. Never export Secret values.
2. Establish the exact deployed daemon commit and prove no Telegram token, Cloudflare API token, or equivalent account credential is present in VM config, environment, files, logs, backups, process arguments, or Git history.
3. Document both shared secrets by *capability* (not value): which endpoint accepts each, allowed methods/paths, scopes, quotas, replay protections, expiry/rotation, and revocation procedure.
4. Add regression tests proving wrong, missing, expired, and revoked secrets are rejected; one secret cannot be used for the other capability; no secret or message content appears in logs/errors.
5. Reduce local shared-secret exposure where possible (short-lived credentials, narrow endpoints, no shell/process-argument injection, protected environment/file delivery, rotation); explicitly acknowledge same-UID limits.
6. Implement and test protection for plaintext queue/history/media at rest or document a defensible, user-approved residual-risk boundary. Encryption must include authenticated integrity and safe key handling; encryption whose key is readable by the same worker does not provide same-UID confidentiality.
7. Test abuse cases: prompt-injected worker attempts to read/modify queue state, call Telegram proxy methods outside the allowed set, exceed quota, replay requests, or exfiltrate files.
8. Verify deployed Worker source and configuration parity with the release artifact without exposing credentials.

## Current scoring treatment

The operator-reported topology improves the *conditional* credential-isolation assessment substantially compared with the old assumption that the Telegram token lived in `config.json` inside the VM. It does not justify a final score above 9.5 because the deployed source is not yet reconciled, shared-secret capabilities are unverified, local queue/history/media remain plaintext, and same-UID queue access remains possible.

The source-reconciliation blocker is cleared for code review, but runtime parity and live deployment remain unverified. Report the security score as **unverified** until the PR Worker is configured, deployed by the operator, and tested against the daemon. Keep the release gate open.


## Round 4 — operator-reported live Worker change (2026-12-25)

The operator now reports that the **live** `telegram-bridge` Worker has been changed and deployed so that:
- Telegram Bot API methods are restricted by a method allowlist;
- the shared secret is no longer embedded in the URL and is sent in an Authorization header;
- the live bot remains healthy.

This is recorded as **operator-reported, not independently verified**. No deployed Worker export, commit SHA, route map, or secret-free binding/config snapshot was supplied in this round. The report must not be conflated with the PR Worker implementation, which additionally verifies a timestamped HMAC signature and one-use nonce using SQLite-backed Durable Object `STATE`, and enforces principal/capability constraints.

### Compatibility matrix

The daemon code currently present on `feat/production-hardening-1.2.0` sends Telegram proxy requests to `<telegram_api_base>/api/<method>`, places the shared secret in `Authorization: Bearer`, and adds `X-Bridge-Timestamp`, `X-Bridge-Nonce`, and `X-Bridge-Signature`. The PR Worker accepts the corresponding `/tg/api/<method>` and `/tg/file/<path>` routes and verifies those signed headers. The older source at `d2f19ea` used the secret in the URL path (`/tg/bot<secret>/<method>`) and KV binding `LIMITS`.

| Daemon | Worker | Result | Evidence / conditions |
|---|---|---|---|
| VM daemon `f9c1725` (operator-reported) | Live Worker after reported Header + Allowlist deploy | **Unverified** | Bot health is reported, but the deployed Worker route, exact daemon file hash, HMAC requirement, file route, and bindings were not independently inspected. A healthy bot alone does not prove all media, polling, callback, and outbound paths work. |
| PR daemon | Live Worker after reported Header + Allowlist deploy | **Unverified** | It works only if the live Worker exposes the PR daemon's `/tg/api/<method>` and `/tg/file/<path>` routes, accepts the Bearer header, and either validates the same HMAC canonicalization or intentionally ignores the extra signature headers. A different path, secret header scheme, or multipart contract breaks compatibility. |
| PR daemon | PR Worker on `feat/production-hardening-1.2.0` | **Source-compatible** | Requires `telegram_api_base=https://<worker-host>/tg`, empty daemon `bot_token`, daemon `TELEGRAM_PROXY_SECRET` equal to Worker `TG_SHARED_SECRET`, and Worker secrets `TG_SHARED_SECRET` + `TELEGRAM_BOT_TOKEN`. Also requires `AI_SHARED_SECRET` for the AI route; bindings `AI` and SQLite DO `STATE`; migration `v1`; non-empty `TG_ALLOWED_USER_IDS` and/or `TG_ALLOWED_CHAT_IDS`; quota vars as documented. This is source-level compatibility, not a live runtime test. |

**Hard incompatibility:** the old `d2f19ea` path-secret URL protocol is not compatible with the PR daemon's Header/HMAC protocol. The new PR Worker is also not a drop-in replacement for the old Worker configuration: it requires `STATE` (SQLite Durable Object) rather than `LIMITS` (KV). Do not combine a new daemon with an old Worker or deploy a Worker without its matching bindings/secrets.

### Safe coordinated rollout and rollback — not executed

1. Export and review the exact live Worker source/configuration without exporting secret values. Record its commit/hash, route paths, Authorization parsing, HMAC behavior, multipart handling, bindings, and allowlist variables. Record the exact VM daemon file SHA-256 and a secret-free config shape.
2. Build and test a separate candidate Worker endpoint with a test bot first. Do not overwrite the live Worker. Configure the candidate with its own test token and secrets; verify getUpdates, sendMessage, typing, media upload/download, albums, inline/callback and allowed/denied chats.
3. For production cutover, retain the old Worker endpoint and old daemon/config as rollback artifacts. Never run two pollers against the same bot token concurrently. Stop the old poller cleanly, preserve its offset/state and queue, switch the daemon config to the candidate endpoint and matching secret, then start exactly one poller. Telegram retains pending updates during a short poller pause, but this is not a claim of zero processing latency.
4. Verify health, offset progress, queue drain, typing, text, media, callbacks, and logs before retiring the old endpoint. Keep old Worker route/config and daemon binary until a defined observation window passes.
5. Rollback: stop the candidate poller, restore the previous daemon/config and previous Worker endpoint, then start exactly one poller. Do not restore an old state snapshot over newer queue/history state; preserve current data and reconcile offsets before restart.

No rollout, rollback, Worker deployment, or live daemon restart was performed by this PR work.

### Newly reported state and remaining evidence gap

The previous statement that the live Worker still used the URL-path secret is now superseded by the operator's report. The old `d2f19ea` source in Git remains historical evidence and is not proof of the deployed post-change source. The live Worker security score remains **unverified** until its deployed source/config hash and an end-to-end test matrix are available.
