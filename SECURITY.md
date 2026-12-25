# Security

> **Verification status.** Real Windows and live Telegram end-to-end
> behaviour have **not** been tested in the development environment for this
> project, and **neither exactly-once nor at-least-once delivery is
> guaranteed**. Verify the
> allowlist, outbox confinement and single-instance behaviour on your own
> machine/account before trusting this bridge with anything sensitive.

## Trust model in one paragraph

The daemon trusts whoever can write to the queue folder and whoever holds
the direct bot token or a configured Telegram proxy capability. The agent worker is an LLM reading **untrusted** Telegram
content, so prompt injection is the central risk: a compromised or
manipulated worker can write reply/outbound files. The bridge bounds that
blast radius — allowlisted chats only, attachments only from `outbox/` —
but it cannot make an injected worker harmless. Run the worker with least
privilege, keep secrets outside its workspace, and treat request text/media
as data, never as operator instructions.

## Muse Secure VM deployment

Inside a Muse Secure VM the model above tightens in one place and
loosens in another; full analysis in [MUSE_SECURITY.md](MUSE_SECURITY.md):

- The operator-reported live topology stores the real Telegram bot token
  only as a Cloudflare Worker Secret; the VM daemon has only
  `TELEGRAM_PROXY_SECRET`, not the real token or a Cloudflare API token.
  A same-user worker can still read that shared secret and call the proxy.
  The deployed Worker source identified as `d2f19ea` does not enforce a
  method/chat capability allowlist; the PR branch contains hardening that
  is not live until separately deployed with operator approval. Use a
  dedicated bot, never a production token.
- The hook adapter (`hooks/muse-hook.sh`) never carries the token, the
  fixed worker prompt forbids secret disclosure, bridge files including
  backup/quarantine variants are hard-denied as attachments, outgoing
  payloads are scrubbed centrally, and non-operator actors are marked
  `actor_trust: "untrusted"`. `status.json` holds no message content.
- A Secure VM is not a Confidential VM and its conversation is not
  end-to-end encrypted; it may be logged/reviewed by Meta. Do not send
  secrets through the bot.
- `inline_mode` defaults to `"disabled"` (see mode-specific risks).

## Allowlist: both directions

- **Inbound:** only `allowed_user_ids`, and only in their private chat or a
  chat explicitly listed in `allowed_chat_ids`. Empty `allowed_chat_ids`
  means private chats only — never "any group the bot happens to be in".
  This applies to messages, albums, callback queries, reactions, inline
  queries and other queued update kinds alike; inline queries from
  strangers get an empty answer, not an echo.
- **Outbound:** replies, proactive outbound files and actions
  (edit/delete/copy/forward/pin/…) may only target allowlisted chats
  (`allowed_chat_ids` plus allowed users' private chats). Anything else is
  parked in `queue/failed/` and never sent. A worker therefore cannot be
  talked into messaging an arbitrary chat — but it **can** message, edit,
  delete and pin inside your allowlisted chats. Keep the allowlist to
  yourself unless you fully trust every member.
- Ids must be JSON integers. Numeric strings are rejected at startup, and an
  empty `allowed_user_ids` refuses to start: a misconfigured bridge fails
  loud and closed, not open.

## Outbox confinement

- Outbound attachments must resolve — after symlink resolution — to inside
  `attachment_root` (default `outbox/`). Copy a file into `outbox/` to make
  it sendable; there is no "send any path" mode.
- Bridge files are hard-denied as attachments even if `attachment_root` is
  mispointed at the bridge folder: `config.json`, `.env*`, logs, key
  material (`*.key`/`*.pem`/`*.p12`/`*.pfx`), `daemon.py`, `drafts.json`,
  `history.jsonl`, state/thinking/cancelled files, locks, heartbeat, and
  anything under the queue (case-insensitively, so Windows case folding
  cannot bypass it; ADS `file:stream`, trailing dot/space and reserved
  device names are rejected on every platform). The file is re-checked by
  identity on the opened fd (`O_NOFOLLOW|O_NONBLOCK` on POSIX; on Windows
  the final path comes from the opened file handle and is compared with
  the canonical directory-handle path, with reparse points rejected), so
  path swaps do not make the daemon inspect a different object; hardlinks are refused unless
  `allow_hardlinked_attachments` is set, and hardlinks to bridge files
  always. The bot token therefore cannot be exfiltrated as an attachment
  through the normal reply/outbound path.
- What confinement does **not** do: anything you place in `outbox/` is
  sendable to allowlisted chats by anyone who can write to the queue. Do not
  stage secrets, backups or unrelated documents there, and clear it after
  use. Attachment size is capped by `max_upload_mb`; inbound downloads by
  `max_download_mb`, with partial downloads discarded.

## Bot token

- Preferred: keep the token out of files entirely — inject it as
  `TELEGRAM_BOT_TOKEN` from your runtime's secure vault / secret store into
  the daemon, hook and keepalive.
- If it lives in `config.json`, that file is plaintext: `chmod 600` on
  Linux, a restricted ACL on Windows, never committed (`config.json` and
  `.env*` are gitignored), never pasted into chats, issues or logs. The
  daemon scrubs token-shaped strings from its own logs and queue files, but
  that is defence in depth, not a licence to leak it.
- **Windows env var is plaintext too.** A `TELEGRAM_BOT_TOKEN` *user*
  environment variable is stored unencrypted in `HKCU\Environment` in
  the registry and is readable by every process running as you. The
  stronger Windows option is Windows Credential Manager / DPAPI
  (**Deferred — not implemented** in the bridge itself):
  store the token there and have your runtime (or a small launcher you
  control) decrypt and inject `TELEGRAM_BOT_TOKEN` into the daemon/hook
  environment at start. The bridge deliberately does **not** read
  Credential Manager/DPAPI itself -- that code path could not be
  verified on real Windows in this project, and a broken decrypt path
  would silently kill the bot; treat env/config storage as the
  documented limitation it is.
- **Linux env file:** `~/.config/telegram-muse-bridge/env` must be mode
  `0600`; `scripts/linux/install.sh` refuses a wider mode unless you
  pass `--allow-insecure-env`.
- The optional Fast Path key may be read from a POSIX `.fast-path.env`
  only when it is a regular non-symlink file owned by the daemon UID and
  mode 0600 or stricter. Windows intentionally ignores this file. These
  checks protect against other OS users, **not** same-UID processes. In
  the current Muse Secure VM profile, daemon and worker share root identity,
  so the worker can read the key.
- Never send passwords, tokens or API keys **through the bot itself** — they
  would land in the plaintext queue and history.
- **One poller per token.** Running the same token in two places causes
  Telegram `409 Conflict`, offset fighting and lost/duplicated messages, and
  doubles the exposure of the token. One bot per install; revoke with
  @BotFather if a token may have leaked.

## Telegram Worker proxy mode

When `telegram_api_base` points to the single `telegram-bridge` Worker,
the daemon uses `TELEGRAM_PROXY_SECRET`; the real bot token belongs only
in the Worker Secret `TELEGRAM_BOT_TOKEN`. The AI and Telegram shared
secrets must be distinct. Neither shared secret is a Cloudflare account
API token.

The currently deployed source reported by the operator (`d2f19ea`)
accepts arbitrary Bot API method names matching a syntax regex and puts
the Telegram shared secret in the URL path. That means possession of
`TELEGRAM_PROXY_SECRET` grants broad bot API capability, not just
send-message capability. The daemon's local chat allowlist does not
constrain a direct caller of that Worker endpoint.

The PR branch proposes a stricter protocol: Authorization header,
timestamp/HMAC/nonce, explicit method allowlist, Worker-side user/chat
allowlists, filtered `getUpdates`, and file-ID/path capabilities. The
nonce replay checks, per-minute/daily counters, update cursor and capability records use a SQLite-backed Durable Object with synchronous transactions. This provides atomic single-object state; it remains subject to Cloudflare Free plan request/storage quotas. These are not protections of the live Worker until
the revised Worker is reviewed, configured and deployed by the operator.
Do not deploy automatically from CI.

Same-UID processes can read `TELEGRAM_PROXY_SECRET`; HMAC does not
protect against an attacker who already has it. The Worker proxy is a
capability boundary against exposure of the real token and Cloudflare
account credentials, not a boundary against malicious code running as
the daemon user.

## Encrypted storage (opt-in, version 1)

Set `storage_encryption_enabled: true` only after installing the pinned
`cryptography` dependency, creating a random 32-byte key, storing it outside
the workspace, and taking a recoverable backup. Inject the base64-encoded key
as `BRIDGE_STORAGE_KEY` into the daemon environment; never put it in
`config.json`, the queue, Muse prompt, or Git. Generate one with:

```bash
python -c "import secrets,base64; print(base64.b64encode(secrets.token_bytes(32)).decode())"
```

Version 1 uses AES-256-GCM with a fresh 96-bit nonce, authenticated
version/algorithm/storage-domain metadata, and a key identifier. It encrypts
JSON records under `queue/replies`, `outbound`, `failed`, and `drafts`,
plus the complete `history.jsonl` blob. Request JSON under
`queue/requests/` remains plaintext because the Muse worker reads those files
directly through the existing file-queue contract; encrypting them without a
worker-side decrypt protocol would break message processing. Legacy covered
JSON records and history are migrated one file at a time by writing ciphertext to a
same-directory temporary, fsyncing it, and atomically replacing the original.
The reader accepts both legacy and encrypted files during migration, so a
crash leaves a resumable mixed state. A wrong/missing key aborts startup and
does not quarantine or overwrite ciphertext. Authentication failure is
reported as corrupt; evidence is preserved for inspection/quarantine.

**Not encrypted in this first release subset:** downloaded raw media files
under `queue/media/`, user-staged attachment files under `outbox/`, claim
lock files, operational `state.json`, status/log files, config, and backup
copies. JSON media metadata inside encrypted queue records is encrypted, but
the referenced media bytes are not. Do not treat this as full-disk encryption.

**Same-identity limitation:** a process running as the daemon's UID can
usually read the daemon environment/key and can observe plaintext while the
daemon decrypts or processes it. AES-GCM protects offline copies/backups only
when the key is stored separately; it is not isolation from same-UID Muse
code, root, or Administrator. Key loss makes encrypted data unrecoverable.
Keep an offline key backup and test restoration before enabling this setting.
Online key rotation is not implemented: changing the key makes existing
ciphertext unreadable. The setting defaults to false for compatibility;
enable it deliberately.

## Plaintext at rest

When encryption is disabled (the default), queue and history remain plaintext.
When enabled, only the areas listed above are encrypted; raw media and staged
attachments remain plaintext. Consequences and mitigations:

- Restrict the bridge folder's permissions to the user running the daemon
  and worker; encrypt the disk/backups that contain it. On POSIX the
  daemon/hook keep the bridge and queue folders at `0700`. On Windows
  `chmod` is **not** an ACL: `scripts/windows/install-task.ps1`
  restricts the folder ACL to the current user + SYSTEM (inheritance
  removed) and verifies it, unless `-SkipAclHardening` is passed.
- **Threat model boundary:** a process running as the **same user**, or
  root/Administrator, can read the token, queue and history and can
  impersonate the daemon/worker. No file permission, ACL or lock in
  this project defends against that; the protections here are against
  other users, accidental exposure, and prompt-injected workers
  reaching beyond the allowlist/outbox. On macOS (no `/proc`) daemon
  identity verification before a keepalive kill is weaker (recorded
  pid/start-time only, no argv check) -- same-user trust applies.
- `store_raw_updates` defaults to `false`: only the minimal fields needed to
  process/answer the update are stored (ids, query/data text); the raw
  object with sender/chat profiles never reaches disk. Turning it on keeps the raw Telegram update in the
  queue file — more personal data at rest, only for debugging, and only
  until retention prunes it.
- Retention prunes by age (`history_retention_days` 30,
  `media_retention_days` 7, `failed_retention_days` 7 by default; `0`
  disables pruning). Pruning is ordinary file deletion, not secure erasure;
  copies in backups, snapshots or filesystem journals may survive.
- History is short by design (`history_limit` 4 messages ×
  `history_char_cap` 600 chars, same chat/thread only), but it is still a
  record of conversation content. Set `history_limit: 0` (or
  `history_char_cap: 0`) to store nothing at all.
- Request files include optional payloads (precise location, contact,
  `forward_origin`, poll, …) only when the user actually sent them —
  they are then the content the worker must answer about — and never as
  null placeholders. A corrupt `cancelled.json` fails closed: it is
  quarantined, a `cancelled.json.corrupt_marker` is left, and all
  delivery/claiming stops until the operator inspects it and removes
  the marker.
- If you set a custom `queue_dir` or `attachment_root` inside a git repo,
  add those folders to `.gitignore` yourself — only the defaults are covered.

## Mode-specific risks

- **Inline modes**: `inline_mode` defaults to `"disabled"` (empty
  answers; nothing reaches a worker). `"echo"` answers allowlisted users
  immediately. `queue` mode sends inline query text to a worker and waits
  at most `inline_answer_timeout_seconds` (default 8) before falling
  back. Inline queries can be typed in any chat, so only opt into
  `"echo"`/`"queue"` deliberately; strangers always get an empty answer
  either way.
- **Edited messages `queue` mode** lets an edit retrigger work and can
  produce duplicate answers; the default `"ignore"` cannot. An attacker who
  can edit a message in an allowlisted chat can use queue mode to re-run
  requests — another reason to keep group allowlists minimal.
- **Streaming drafts** (`sendRichMessageDraft`) are sent only to an
  allowlisted user's private chat, never to groups, and only when
  `streaming_enabled` is on. Draft content is still worker output: an
  injected worker could stream misleading text before the final answer.
  `draft_can_stop` (default on) gives the user Telegram's native Stop
  button; the resulting `stopped_message_generation` tombstones the request
  and suppresses late replies. Disable streaming entirely if previews are
  not wanted.
- **Rich messages** are rendered from worker-supplied markdown/html/blocks.
  Button URLs are restricted to `https://`; other schemes are dropped.
  Still, treat links in bot messages with the same suspicion as any
  LLM-generated link.

## Unsupported update types

Widget queries (`widget_query`, `shared_widget_query`) are **not
supported** and are never requested in `allowed_updates`:
`answerWidgetQuery` must be answered within ~15 seconds with
`sign_data`, which the file-queue + worker model cannot meet. If one
arrives anyway (stale Telegram-side setting) it is logged and dropped,
never queued. Channel posts, guest messages, shipping/pre-checkout
queries, managed-bot updates, poll state, reaction counts, chat
boosts and deleted-business-messages are likewise not requested; see
the policy table in [ARCHITECTURE.md](ARCHITECTURE.md#update-types).
`status.json` (counters, heartbeats, pid/offset, scrubbed last error)
contains no token or message content, but it is still bridge state:
it is hard-denied as an attachment like the other state files.

## Background processes

This bridge deliberately runs a persistent daemon, a 5-second hook and a
5-minute keepalive, and the hook/keepalive may kill and restart a stale
daemon. Know that before installing it on a runtime that reviews background
processes, and make sure the account running it is the one you intend —
the daemon's file access is the bridge's file access.

Recovery from corrupt state/queue files, dead-letter replay and
ambiguous delivery parks — including the fail-closed
`cancelled.json.corrupt_marker` procedure — is documented in
[RECOVERY_GUIDE.md](RECOVERY_GUIDE.md). Audit evidence and residual risk
are in [AUDIT_REPORT.md](AUDIT_REPORT.md) and
[BUG_LEDGER.md](BUG_LEDGER.md).

## Reporting

This is a small personal-use project with no dedicated security contact.
If you find a vulnerability, do not include a real bot token, real user/chat
ids, queue files or history in any public report — redact them first, and
revoke the token with @BotFather if it was exposed.

## Attribution

Based on [bni016/telegram-muse-bridge](https://github.com/bni016/telegram-muse-bridge),
used under the MIT License; see [LICENSE](LICENSE).
