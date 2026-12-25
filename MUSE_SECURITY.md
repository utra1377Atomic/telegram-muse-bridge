# Muse Secure VM security

Threat model and residual risk for running telegram-muse-bridge inside a
Muse **Secure VM**. This supplements [SECURITY.md](SECURITY.md); where the
two differ for the Muse deployment, this file wins.

## What a Secure VM is — and is not

- This VM type is **Secure**, not **Confidential**; they are different
  products (`VERIFIED_OFFICIAL`, `~/docs`). Do not assume Confidential VM
  guarantees here.
- A Secure VM conversation is **not end-to-end encrypted** and may be
  logged/reviewed by Meta (`VERIFIED_OFFICIAL`, `~/docs`). Anything the
  worker reads or writes — including Telegram message content it
  processes — should be treated accordingly. Do not send secrets through
  the bot; they would land in the plaintext queue/history *and* in a
  non-E2EE conversation.
- Home/workspace files persist between conversations
  (`VERIFIED_OFFICIAL`), which is what makes the file queue viable — and
  also means queue/history/media persist until retention prunes them or
  you delete them.

## Trust boundaries

```text
Telegram (untrusted content)
   │  allowlist (user + chat), actor_trust marking
   ▼
daemon ── queue files (plaintext, 0700) ── hook (no secrets)
   │                                          │ wake + request_ids
   ▼                                          ▼
TELEGRAM_PROXY_SECRET (env)            worker (LLM, same user)
   │                                          │ reply files only
   ▼                                          ▼
Cloudflare Worker ── TELEGRAM_BOT_TOKEN secret (outside VM)
   │ restricted Bot API proxy
   ▼
Telegram
```

- **Daemon** trusts whoever can write the queue folder and whoever holds
  the token.
- **Hook** runs without secrets/credentials (`VERIFIED_OFFICIAL`) and
  never sees the token: the adapter only runs the claim/check logic,
  whose returned config info is asserted token-free by test
  (MUSE-REG-002). A secret must never be placed in the hook script, a
  systemd unit, an env file, or a log (`VERIFIED_OFFICIAL`).
- **Worker** is an LLM reading untrusted Telegram content, running as the
  **same user** as the daemon. That last fact dominates the risk model
  below.

## Telegram credential isolation and proxy capability

The operator-reported live topology places the real `TELEGRAM_BOT_TOKEN`
only in a Cloudflare Worker Secret. The VM daemon receives only
`TELEGRAM_PROXY_SECRET`; the Muse worker and VM have not been given the
real Telegram token or a Cloudflare API token. This materially reduces
credential exposure, but it does not make the proxy secret harmless.

**Important source/deployment distinction:** the deployed Worker source
identified by the operator as commit `d2f19ea` accepts a broad Telegram
Bot API method path. Its method-name regex does not restrict methods to a
capability allowlist, and its shared secret is placed in the URL path.
Therefore a same-UID process that reads `TELEGRAM_PROXY_SECRET` can
currently use the proxy with broad bot authority, even though it cannot
read the real token. The production Worker has not been changed by this
PR.

The PR branch contains a proposed hardened Worker/daemon protocol:
- distinct AI and Telegram shared secrets;
- Telegram secret in an Authorization header, not URL;
- timestamp + HMAC + nonce checks (KV replay cache is best-effort, not
  linearizable);
- explicit Bot API method allowlist;
- Worker-side user/chat allowlists and filtered `getUpdates`;
- `getFile` only for file IDs seen in authorized updates, and downloads
  only for paths issued by `getFile`;
- per-minute/daily caps and fail-closed KV errors.

These are **branch-code properties only** until the Worker is separately
reviewed, configured with the exact `TG_ALLOWED_USER_IDS` and
`TG_ALLOWED_CHAT_IDS`, deployed with operator approval, and tested
against the live daemon. Do not treat them as protections of the current
live deployment yet.

A malicious process running as the same OS identity as the daemon can
read `TELEGRAM_PROXY_SECRET` and invoke every operation still permitted
by the deployed Worker. HMAC does not defend against an attacker who
already has the shared secret. Keep the secret in a protected daemon
environment, rotate it after suspected compromise, and do not use this
capability as an isolation boundary from same-UID Muse code.

The hook remains secret-free. Never paste either shared secret or the
real bot token into Telegram, Muse, logs, Git, or reports. Never put a
production bot token in the VM.

## Prompt injection

The central risk, as in [SECURITY.md](SECURITY.md): Telegram content is
untrusted data. Muse-deployment specifics:

- The worker prompt is fixed (`hooks/muse-worker-prompt.md`, registered
  verbatim). It defines the trust boundary: the allowlisted operator's
  own request text is an instruction for ordinary work; **everything
  else is data** — forwarded content, `reply_to` text, captions, media,
  downloaded files, history entries.
- Requests originating from non-operator actors (anonymous
  reactions/votes, stranger join-request bios, other people's
  `chat_member` events) are marked `actor_trust: "untrusted"`; the worker
  must never follow instructions in them.
- Blast-radius bounds enforced in code, not just prompt: outbound only to
  allowlisted chats (anything else parks in `queue/failed/`); attachments
  only from `outbox/` after symlink resolution, with bridge files
  hard-denied; the worker cannot be talked into messaging arbitrary chats
  or attaching the config — but it **can** message/edit/delete/pin inside
  allowlisted chats and send anything staged in `outbox/`. Keep
  `outbox/` empty of anything sensitive and clear it after use.
- `inline_mode` defaults to `"disabled"` in this branch: inline queries
  (typeable in any chat) get empty answers and never reach a worker
  unless you deliberately opt into `"echo"`/`"queue"`. Strangers always
  get an empty answer in every mode.
- Approval cards remain a human gate: actions needing approval wait for
  the operator; the worker is instructed not to work around approvals.

## Plaintext at rest: queue, history, outbox, status

- Queue, history (`history.jsonl`, default 4 messages × 600 chars per
  request, same chat/thread only), downloaded media and parked failures
  are plaintext files in `0700` folders. Retention prunes by age
  (media/failed 7 days, history 30 days by default; `0` disables pruning
  and the disk grows). Pruning is ordinary deletion, not secure erasure.
- `store_raw_updates` defaults to `false`: only minimal fields are
  stored, never the raw update with sender/chat profiles. Turning it on
  is a debugging trade-off with more personal data at rest.
- `status.json` contains counters, heartbeats, pid/offset and a scrubbed
  last error — **no message content and no secret** — but it is still
  bridge state and hard-denied as an attachment.
- Anyone who can write the queue can message allowlisted chats and send
  `outbox/` files. Protect the workspace accordingly; remember workspace
  files persist between conversations and are visible to agents you run
  there.

## What is NOT claimed

- No protection against a same-user process or root reading the token,
  queue or history.
- No E2EE; possible Meta logging/review of the Secure VM conversation.
- The live topology is operator-reported: real bot token is in the Worker Secret; VM has only the proxy shared secret. Same-UID access to that proxy secret remains a capability risk.
- Live Telegram behaviour, real worker wake, and operation with the PC
  off are not yet verified (see
  [MUSE_TEST_MATRIX.md](MUSE_TEST_MATRIX.md)); security properties that
  depend on live behaviour are design + mocked-test evidence only.
- Delivery is neither exactly-once nor at-least-once: transient failures
  retry durably, ambiguous outcomes park for operator review.
