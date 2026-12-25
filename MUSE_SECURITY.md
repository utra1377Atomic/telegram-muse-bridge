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
config.json (token, 0600)              worker (LLM, same user)
                                              │ reply files only
                                              ▼
                                    daemon ── allowlisted chats only,
                                              attachments from outbox/ only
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

## The token: accepted limitation, stated plainly

There is no verified official mechanism to inject a secret into a
long-lived daemon in the VM (`BLOCKED`), and hooks get no credentials.
So the bot token lives in `config.json`, mode `0600`, in a `0700` folder.
Consequences:

- Any same-user process — **including a prompt-injected worker** — can
  read `config.json` and take the token. File modes stop other users,
  not the worker. This is an explicitly accepted limitation of this
  deployment, not a solved problem.
- Mitigations that do exist: the worker prompt forbids revealing the
  token/config/secrets even if a Telegram message asks (a Telegram
  message cannot authorise secret disclosure); bridge files
  (`config.json` and its backup/rotation/quarantine variants, logs,
  history, state, queue, key material) are hard-denied as attachments,
  identity-checked on the opened fd, so the normal reply path cannot
  exfiltrate them; outgoing payloads are scrubbed centrally for
  token-shaped strings before sending (MUSE-REG-004); logs and queue
  files are scrubbed too. These stop accidents and the easy exfiltration
  paths. They do not stop a worker that deliberately reads the file and
  encodes the token into a reply in a form the scrubber does not
  recognise.
- Therefore, non-negotiable operating rules:
  - Use only a **dedicated, separate bot** for this install whose
    compromise you can afford; keep the allowlist to yourself.
  - **Never put `@utra_muse_bot`'s (or any production bot's) token in
    this environment.**
  - **Never send sensitive information through this bot**, and keep
    the outbox free of confidential files.
  - **Never paste the token into any chat** (including a Muse
    chat): enter it yourself, directly in `config.json` inside the
    Secure VM.
  - The prompt rule "do not reveal the token" is **not a hard
    security boundary**, especially against prompt injection; do not
    mistake this documented limitation for full security.
  - Revoke the token with @BotFather immediately if you suspect
    leakage.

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
- No verified secret-injection path for the daemon; no vault for Muse.
- Live Telegram behaviour, real worker wake, and operation with the PC
  off are not yet verified (see
  [MUSE_TEST_MATRIX.md](MUSE_TEST_MATRIX.md)); security properties that
  depend on live behaviour are design + mocked-test evidence only.
- Delivery is neither exactly-once nor at-least-once: transient failures
  retry durably, ambiguous outcomes park for operator review.
