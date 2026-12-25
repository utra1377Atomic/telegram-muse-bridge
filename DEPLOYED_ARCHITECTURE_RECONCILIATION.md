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

## Repository/deployment drift that must be reconciled

The checked-in branch `feat/production-hardening-1.2.0` currently contains a different or older topology:

- `daemon.py` documents and implements Telegram token loading from `TELEGRAM_BOT_TOKEN` or `config.json`.
- `SECURITY.md` and `MUSE_SECURITY.md` describe the bot token as stored in the VM's `config.json`.
- `cloudflare-worker/worker.js` is an OpenAI-compatible Workers AI proxy using `env.AI`; it does not, in the checked-in source, implement the reported Telegram Bot API proxy.
- `cloudflare-worker/wrangler.toml` names that Worker `telegram-bridge-ai`, not `telegram-bridge`.
- The checked-in Fast Path documentation describes a daemon-side shared secret for the AI proxy.

Therefore the live topology cannot yet be treated as source-verified or reproducible from this branch. Do not infer that the running deployment matches this repository's current code. Before release, reconcile the deployed Worker source/revision and daemon revision with this branch, without exporting or pasting any secret values.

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
- Cloudflare KV counters in the checked-in AI proxy are explicitly approximate and are not an atomic spend ledger. A request cap is not a guaranteed zero-cost ceiling.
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

Until the evidence above is supplied and the relevant regression tests pass, report the security score as **provisional** and keep the release gate open. Do not claim that the live Worker topology is implemented by this repository merely because it is reported to be running.
