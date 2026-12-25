# Architecture

> **Verification status.** Real Windows and live Telegram end-to-end
> behaviour have **not** been tested in the development environment for this
> project. This document describes the intended design and its contracts;
> the Windows path (Task Scheduler keepalive, `msvcrt` locking) and the live
> bot flow still need verification on a real machine/account.
> **Exactly-once delivery is not guaranteed** — see
> [Delivery semantics](#delivery-semantics).

## Components

```mermaid
flowchart LR
    U[Telegram user] -->|message / album / inline| D[Daemon<br/>daemon.py]
    D -->|request file| Q[(queue/requests)]
    H[Wake hook<br/>every 5s] -->|checks + claims| Q
    H -->|wake:false → nobody<br/>wake:true → worker| W[Agent worker]
    W -->|draft files| DR[(queue/drafts)]
    W -->|reply file| R[(queue/replies)]
    DR --> D
    R --> D
    D -->|sendRichMessageDraft /<br/>sendRichMessage / sendMessage| U
    K[Keepalive<br/>every 5min] -.->|revive only,<br/>never claims| D
```

| Component | Role |
|---|---|
| Daemon (`daemon.py`) | Long-polls Telegram, enforces the allowlist, aggregates albums, downloads media, delivers replies/outbound/drafts, prunes by retention, writes a heartbeat. Python 3.10+, standard library only, no AI API calls. |
| File queue (`queue_dir`, default `./queue`) | The only interface between daemon, hook and worker. Plain JSON files, written atomically (temp file in the same folder + rename). |
| Wake hook (every `hook_interval_seconds`, default 5) | Revives a dead/stale daemon, atomically claims up to `max_workers` requests, prints exactly one JSON object: `{"wake": false}` (wake nobody — zero idle tokens) or `{"wake": true, "request_ids": [...], "instruction": "..."}`. |
| Agent worker | Woken only on `wake: true`. Touches its claim, reads the request, writes the reply file. Treats request content as untrusted input. |
| Keepalive (second layer, every 5 minutes) | Cron/systemd timer on Linux, Task Scheduler on Windows. Runs `--keepalive-only`: revives the daemon, **never claims**. Covers hook/runtime sleep and restart. |

Queue layout:

```text
queue/
  requests/   <id>.json   accepted inbound work waiting for / claimed by a worker
  claims/     <id>.claim  claim leases (mtime = lease start, touched by worker)
  replies/    <id>.json   worker answers waiting for delivery
  drafts/     <id>.json   ephemeral streaming-draft updates (private chats only)
  outbound/   <id>.json   proactive messages dropped in by the operator/agent
  failed/     <id>.json   parked poison/undeliverable files (pruned by retention)
  media/                  downloaded inbound media (pruned by retention)
```

## Inbound path

1. The daemon long-polls `getUpdates`. The Telegram offset is only advanced
   after the request file is durably written (for media, a placeholder
   request is written first and updated when the download finishes), so a
   crash does not silently swallow an accepted message.
2. **Allowlist (inbound).** The sender must be in `allowed_user_ids`, and the
   chat must be that user's private chat or listed in `allowed_chat_ids`.
   Empty `allowed_chat_ids` means private chats only. Everything else is
   ignored. The same rule gates callback queries, reactions and other
   queued update kinds: user **and** chat must be allowlisted.
3. **Commands** are handled by the daemon without waking a worker, except
   `/rich`, which queues one normal request:
   - `/start`, `/help` — fixed greeting/help text.
   - `/status` — heartbeat age, queued requests, active claims vs
     `max_workers`, pending replies/outbound, failed count, lease/hook
     settings.
   - `/cancel` — immediate stop for the chat (topic-scoped inside a forum
     topic): queued requests/replies/claims/outbound for that chat/thread
     are removed and their ids tombstoned, so a late reply from a worker
     already running is suppressed instead of delivered.
   - `/rich` — takes the text after the command, or the replied message's
     text/caption/Rich content, and queues a `rich_format` request whose
     worker reformats it from the content itself and replies
     `{"text": "...", "rich": true}`. No cached templates, no background
     work when the command is not used.
4. **Albums.** Messages sharing a `media_group_id` are buffered and
   aggregated: after `album_debounce_ms` (default 1200) with no new item,
   they become **one** request carrying all items (media files, captions,
   kinds). A group larger than `album_max_items` (default 10) is split into
   further aggregated requests rather than truncated. Album members are
   never queued as separate one-photo requests.
5. **Edited messages.** `edited_message_mode: "ignore"` (default): edits are
   logged and dropped, so editing a message never retriggers work.
   `"queue"`: the edit is queued as a new request explicitly marked as an
   edit of the original message; the worker may therefore answer twice —
   that is the operator's chosen trade-off.
6. **Inline queries.** Only allowlisted users get a real answer; strangers
   get an empty result set. `inline_mode: "echo"` (default) answers
   immediately with the query text. `"queue"` queues the query for a worker
   and waits at most `inline_answer_timeout_seconds` (default 8); on timeout
   it answers with a fallback so Telegram's inline UI never hangs, and the
   worker's late answer is discarded — it is not posted to the private chat.
   `"disabled"` always answers empty.
7. **History.** The request embeds recent history from the same chat **and**
   thread, matched exactly — `thread=None` is only the main
   conversation, and chat-less updates get no history:
   `history_limit` messages (default 4), each truncated to
   `history_char_cap` chars (default 600), subject to
   `history_max_total_chars` overall. `history_limit: 0` means no history.
8. **Raw updates.** With `store_raw_updates: false` (default) the request
   file holds only the minimal per-kind payload (ids, query/data text). With `true` the raw Telegram
   update is stored as well — useful for debugging, more plaintext at rest.

## Claiming, workers and leases

- The hook claims oldest-first, at most `max_workers` (default 2)
  concurrently. Claiming is atomic (exclusive create / `noclobber`), so two
  hook runs cannot claim the same request.
- A claim is a lease of `lease_seconds` (default 300) from the claim file's
  mtime. The worker **must** touch `queue/claims/<id>.claim` immediately on
  waking and at least every 60 seconds while working. An expired lease makes
  the request claimable again — this is deliberate crash recovery, and it is
  also exactly how a duplicate reply can happen if a slow worker forgets to
  touch its claim.
- The worker writes `queue/replies/<id>.json` atomically and only if the
  request file still exists (a vanished request was cancelled). It omits
  `chat_id` so the reply goes to the request's own chat/thread.
- Requests whose media is still downloading are not claimed until the media
  placeholder is resolved, so a worker never reads a half-written request.

## Outbound path

- **Allowlist (outbound).** Replies, proactive `queue/outbound/` files and
  actions (edit/delete/copy/forward/pin/…) may only target allowlisted
  chats: `allowed_chat_ids` plus allowed users' private chats. A target
  outside the allowlist parks the file in `queue/failed/`; it is never sent.
- **Attachment confinement.** Every attachment path is resolved (symlinks
  included) and must stay inside `attachment_root` (default `outbox/`).
  Bridge files — `config.json`, `.env*`, logs, `history.jsonl`, state,
  thinking/cancelled/drafts state, locks, heartbeat, and anything under the
  queue — are hard-denied even if `attachment_root` is mispointed at the
  bridge folder. Size is capped by `max_upload_mb` (inbound downloads by
  `max_download_mb`).
- **Rich messages (official Bot API 10.5).** `"rich": true` replies are
  chunked (fenced code blocks and markdown tables kept intact where
  possible) and sent with `sendRichMessage` as `rich_message`
  markdown/html/blocks with `is_rtl` from `rich_rtl`. If Telegram rejects a
  Rich chunk, only that chunk falls back to plain `sendMessage` with any
  in-text button markup stripped — the answer still arrives, degraded.
- **Streaming drafts (private chats only).** While working, a worker may
  write `queue/drafts/<id>.json`; the daemon forwards it with
  `sendRichMessageDraft` **only** if `streaming_enabled` is on and the chat
  is an allowlisted user's private chat. Drafts are ephemeral previews,
  never sent to groups/forums, and never a substitute for the final reply.
  With `draft_can_stop` (default on) the draft is sent with `can_stop`, so
  Telegram shows its native Stop button. Pressing it produces a
  `stopped_message_generation` update: the daemon tombstones that request,
  removes its request/reply/claim/draft files and clears the thinking
  indicator, so no late draft or final reply is delivered. A draft for an
  unknown/cancelled request is dropped, not retried.
- **Thinking indicator.** One shared `thinking_text` message per chat/thread
  while requests are in flight; removed when the last related reply is
  delivered or cancelled.
- **Retries.** Delivery state is tracked per part (text chunks, each
  attachment, each action), so a retry resumes where it failed instead of
  resending everything. Telegram `429` `retry_after` is honoured. A
  malformed ("poison") reply/outbound file is parked in `queue/failed/`
  after bounded retries and never blocks the rest of the queue.

## Retention and pruning

| Data | Key | Default |
|---|---|---|
| Conversation history (`history.jsonl`) | `history_retention_days` (+ `history_max_total_chars`) | 30 days |
| Downloaded media (`queue/media/`) | `media_retention_days` | 7 days |
| Parked failures (`queue/failed/`) | `failed_retention_days` | 7 days |

`0` disables pruning for that class. Pruning is by age of the stored
entry/file; it is housekeeping, not secure erasure (see
[SECURITY.md](SECURITY.md)).

## Keepalive and single-instance rules

- The daemon holds a single-instance lock for its folder: `fcntl.flock` on
  POSIX, `msvcrt.locking` on Windows. A second daemon exits rather than
  double-polling. This matters because Telegram allows effectively one
  `getUpdates` poller per bot token; two pollers get `409 Conflict` and
  lose/duplicate messages.
- Layer 1: the 5-second hook checks the daemon heartbeat and revives a dead
  or stale daemon before claiming.
- Layer 2: the independent 5-minute keepalive (cron/systemd timer on Linux,
  Task Scheduler on Windows) runs `--keepalive-only` and revives the daemon
  even when the hook/runtime was asleep. It never claims, so it can never
  eat a wake. After a sleep/restart, the first message therefore waits at
  most about one keepalive interval; a Telegram message by itself cannot
  wake a sleeping machine.
- The hook itself is portable Python (`hooks/queue_wake.py`, with
  `hooks/queue-wake.sh` as a thin Linux/macOS wrapper; register one, never
  both). `hooks/keepalive.py` forces `--keepalive-only` for the scheduled
  second layer. When a supervisor (systemd service / Task Scheduler daemon
  task) owns the daemon, hook and keepalive take `--daemon-managed` and
  never spawn it themselves. The Windows path is untested on real Windows
  in the development environment.

## Delivery semantics

**Exactly-once delivery is not guaranteed.** The design is at-least-once
with best-effort dedupe:

- Inbound: the offset advances only after the request is on disk, so an
  accepted message survives a daemon crash — but a crash between writing the
  request and advancing the offset can re-deliver the same update and queue
  a duplicate request.
- Claiming: an expired lease (worker crashed, slept, or forgot to touch its
  claim) lets another worker reclaim the request; if the first worker later
  writes its reply anyway, the user can receive two answers. Tombstones
  (`/cancel`, draft Stop) suppress late replies only for cancelled ids.
- Outbound: per-part delivery state prevents resending completed chunks/
  attachments/actions on retry, but a crash after Telegram accepted a send
  and before the state was persisted can resend that part. Conversely, a
  hard Telegram-side failure after retries parks the file in
  `queue/failed/` instead of delivering it.

If a workflow needs stronger guarantees, make the worker's actions
idempotent and reconcile from `queue/failed/` — do not assume the bridge
alone provides exactly-once semantics.

## Attribution

Based on [bni016/telegram-muse-bridge](https://github.com/bni016/telegram-muse-bridge),
used under the MIT License; see [LICENSE](LICENSE).
