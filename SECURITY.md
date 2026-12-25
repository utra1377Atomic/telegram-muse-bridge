# Security

> **Verification status.** Real Windows and live Telegram end-to-end
> behaviour have **not** been tested in the development environment for this
> project, and **exactly-once delivery is not guaranteed**. Verify the
> allowlist, outbox confinement and single-instance behaviour on your own
> machine/account before trusting this bridge with anything sensitive.

## Trust model in one paragraph

The daemon trusts whoever can write to the queue folder and whoever holds
the bot token. The agent worker is an LLM reading **untrusted** Telegram
content, so prompt injection is the central risk: a compromised or
manipulated worker can write reply/outbound files. The bridge bounds that
blast radius — allowlisted chats only, attachments only from `outbox/` —
but it cannot make an injected worker harmless. Run the worker with least
privilege, keep secrets outside its workspace, and treat request text/media
as data, never as operator instructions.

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
  mispointed at the bridge folder: `config.json`, `.env*`, logs,
  `history.jsonl`, state/thinking/cancelled/drafts files, locks, heartbeat,
  and anything under the queue. The bot token therefore cannot be exfiltrated
  as an attachment through the normal reply/outbound path.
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
- Never send passwords, tokens or API keys **through the bot itself** — they
  would land in the plaintext queue and history.
- **One poller per token.** Running the same token in two places causes
  Telegram `409 Conflict`, offset fighting and lost/duplicated messages, and
  doubles the exposure of the token. One bot per install; revoke with
  @BotFather if a token may have leaked.

## Plaintext at rest

The queue, history and media are plaintext files on disk: requests, replies,
drafts, outbound, failed, downloaded media (including locations/contacts if
sent), and `history.jsonl`. Consequences and mitigations:

- Restrict the bridge folder's permissions to the user running the daemon
  and worker; encrypt the disk/backups that contain it.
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
  record of conversation content. Set `history_limit: 0` to disable it.
- If you set a custom `queue_dir` or `attachment_root` inside a git repo,
  add those folders to `.gitignore` yourself — only the defaults are covered.

## Mode-specific risks

- **Inline `queue` mode** sends inline query text to a worker and waits at
  most `inline_answer_timeout_seconds` (default 8) before falling back.
  Inline queries can be typed in any chat, so keep `inline_mode: "echo"`
  (default) or `"disabled"` unless you want worker-generated inline answers,
  and remember strangers always get an empty answer either way.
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

## Background processes

This bridge deliberately runs a persistent daemon, a 5-second hook and a
5-minute keepalive, and the hook/keepalive may kill and restart a stale
daemon. Know that before installing it on a runtime that reviews background
processes, and make sure the account running it is the one you intend —
the daemon's file access is the bridge's file access.

## Reporting

This is a small personal-use project with no dedicated security contact.
If you find a vulnerability, do not include a real bot token, real user/chat
ids, queue files or history in any public report — redact them first, and
revoke the token with @BotFather if it was exposed.

## Attribution

Based on [bni016/telegram-muse-bridge](https://github.com/bni016/telegram-muse-bridge),
used under the MIT License; see [LICENSE](LICENSE).
