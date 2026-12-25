# Architecture

> **Verification status.** Real Windows and live Telegram end-to-end
> behaviour have **not** been tested in the development environment for this
> project. This document describes the intended design and its contracts;
> the Windows path (Task Scheduler keepalive, `msvcrt` locking) and the live
> bot flow still need verification on a real machine/account.
> **Neither exactly-once nor at-least-once delivery is guaranteed** — see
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
| Daemon (`daemon.py`) | Long-polls Telegram, enforces the allowlist, aggregates albums, downloads media, delivers replies/outbound/drafts, prunes by retention, writes a heartbeat. Python 3.11+, standard library only, no AI API calls. |
| File queue (`queue_dir`, default `./queue`) | The only interface between daemon, hook and worker. Plain JSON files, written atomically (temp file in the same folder + rename). Backpressure defaults to 1,000 pending requests: the poller does not advance the Telegram offset when full, so the current update remains pending at Telegram. Unclaimed requests expire after 7 days by default and are tombstoned + archived in `queue/failed/`; set `request_ttl_seconds: 0` to disable expiry. Downloaded media is also bounded by an aggregate 512 MiB cache budget by default; cache pressure defers downloads without counting them as failed attempts. |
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
   crash does not silently swallow an accepted message. Request-creating
   updates get a deterministic request id derived from `update_id`
   (albums: the first member's), and the request stores `update_id`; a
   redelivery after a crash-before-offset-persist is recognised and
   skipped if the id already exists in requests/replies/claims/failed or
   was cancelled. Updates with an invalid `update_id`, or below the
   current offset, are skipped. Commands that create no request
   (`/start`, `/help`, `/status`, `/cancel`) cannot dedup this way: in
   that same crash window a redelivered command simply runs again (a
   repeated greeting/status, or `/cancel` finding an already-empty
   queue). `/rich` queues a request, so it dedups normally.
2. **Allowlist (inbound).** The sender must be in `allowed_user_ids`, and the
   chat must be that user's private chat or listed in `allowed_chat_ids`.
   Empty `allowed_chat_ids` means private chats only. Everything else is
   ignored. The same rule gates callback queries, reactions and other
   queued update kinds: user **and** chat must be allowlisted.
3. **Commands** are handled by the daemon without waking a worker, except
   `/rich`, which queues one normal request:
   - `/start`, `/help` — fixed greeting/help text.
   - `/status` — read from `status.json`: state (healthy/stale/error),
     per-thread heartbeat ages, queued requests, active claims vs
     `max_workers`, pending replies/outbound/media, retrying, oldest
     request, failed/dead-letter counts, pid/uptime/version/offset,
     lease/hook settings. Stale is reported as stale.
   - `/cancel` — immediate stop for the chat (topic-scoped inside a forum
     topic): queued requests/replies/claims/outbound for that chat/thread
     are removed and their ids tombstoned, so a late reply from a worker
     already running is suppressed instead of delivered.
   - `/rich` — takes the text after the command, or the replied message's
     text/caption/Rich content, and queues a `rich_format` request whose
     worker reformats it from the content itself and replies
     `{"text": "...", "rich": true}`. No cached templates, no background
     work when the command is not used.
4. **Albums.** Messages sharing a `media_group_id` are aggregated into
   **one** request. The placeholder manifest (`album_items`, each member's
   `media_source` `{kind, file_id, file_size}`, caption and `update_id`)
   is durable before each member's offset is acked and rewritten per
   member; members dedup by `message_id` and are ordered by it at flush.
   A generation-guarded debounce timer flushes after `album_debounce_ms`
   (default 1200) of quiet (or `album_max_items`, default 10; larger
   groups split into further aggregated requests rather than truncating).
   Album members are never queued as separate one-photo requests.
5. **Media recovery.** Single-media placeholders likewise store
   `media_source` before the offset is acked. `recover_media_pending()`
   runs at startup (after the single-instance lock) and periodically in
   the reply-loop sweeper: it resumes interrupted downloads from the
   manifest (an in-flight claim prevents duplicate downloads; cancelled
   or already-replied requests are untouched), re-registering recovered
   albums with a fresh debounce timer so redelivered members can still
   join. Attempts persist in the request (`media_attempts` /
   `media_next_try`, counted before downloading so a crash mid-download
   still counts); after 5 attempts, or immediately for a legacy
   placeholder without a `file_id`, the request reaches a terminal
   media-error state instead of pending forever. One failed album member
   records its own error; successful members are kept and not
   re-downloaded on retry. Downloads stream to a tmp file in the media
   directory, fsync, then `os.replace`.
6. **Edited messages.** `edited_message_mode: "ignore"` (default): edits are
   logged and dropped, so editing a message never retriggers work.
   `"queue"`: the edit is queued as a new request explicitly marked as an
   edit of the original message; the worker may therefore answer twice —
   that is the operator's chosen trade-off.
7. **Inline queries.** Only allowlisted users get a real answer; strangers
   get an empty result set. `inline_mode: "disabled"` is the default
   (empty answers, nothing reaches a worker). `"echo"` answers
   immediately with the query text. `"queue"` queues the query for a worker
   and waits at most `inline_answer_timeout_seconds` (default 8); on timeout
   it answers with a fallback so Telegram's inline UI never hangs, and the
   worker's late answer is discarded — it is not posted to the private chat.
   `"disabled"` always answers empty.
8. **History.** The request embeds recent history from the same chat **and**
   thread, matched exactly — `thread=None` is only the main
   conversation, and chat-less updates get no history:
   `history_limit` messages (default 4), each truncated to
   `history_char_cap` chars (default 600), subject to
   `history_max_total_chars` overall. `history_limit: 0` means no history.
9. **Raw updates.** With `store_raw_updates: false` (default) the request
   file holds only the minimal per-kind payload (ids, query/data text). With `true` the raw Telegram
   update is stored as well — useful for debugging, more plaintext at rest.


## Update types

Every official Bot API update type (29) has exactly one policy in
`daemon.UPDATE_POLICY`; `allowed_updates` is derived from that table,
so the requested set cannot drift from the policy. A test feeds a
synthetic update of every kind and checks the table against
`_ALLOWED_UPDATES`.

| Kind | Policy | Reply path / notes |
|---|---|---|
| `message` | queue | send to chat (thinking indicator) |
| `edited_message` | config | queued only with `edited_message_mode: "queue"` |
| `channel_post` | **unsupported** | not requested |
| `edited_channel_post` | **unsupported** | not requested |
| `business_connection` | notify | log + `status.json` `last_event`, no worker queue |
| `business_message` | queue | reply carries `business_connection_id` |
| `edited_business_message` | config | like `edited_message`, with `business_connection_id` |
| `deleted_business_messages` | **unsupported** | not requested (no actor/content to act on) |
| `message_reaction` | queue | correct `message_id`; `actor_chat` for anonymous reactions; no thinking |
| `message_reaction_count` | **unsupported** | not requested (anonymous counts) |
| `inline_query` | config | echo / queue-with-deadline / disabled |
| `chosen_inline_result` | notify | log + `last_event`, no worker queue |
| `callback_query` | queue | chat message, inline message (`editMessageText` by `inline_message_id`), inaccessible message (new message to its chat), game (answered with `game_url`, never queued), duplicate taps suppressed while pending |
| `shipping_query` | **unsupported** | not requested |
| `pre_checkout_query` | **unsupported** | not requested |
| `purchased_paid_media` | notify | log + `last_event`, no worker queue |
| `poll` | **unsupported** | not requested (votes arrive as `poll_answer`) |
| `poll_answer` | queue | reply to voter's private chat (or `voter_chat`); no thinking |
| `my_chat_member` | notify | bot membership changes: log + `last_event` with old/new status |
| `chat_member` | queue | old/new status payload; no thinking |
| `chat_join_request` | queue | `query_id`/`user_chat_id` preserved; worker answers with `approve_join` / `decline_join` actions |
| `chat_boost` | **unsupported** | not requested |
| `removed_chat_boost` | **unsupported** | not requested |
| `managed_bot` | **unsupported** | not requested |
| `guest_message` | **unsupported** | not requested |
| `stopped_message_generation` | internal | tombstones the request, suppresses late reply |
| `widget_query` | **unsupported** | **Widget is not supported**: `answerWidgetQuery`'s ~15 s deadline + `sign_data` do not fit the file-queue + worker model; never requested, logged and dropped if it arrives |
| `shared_widget_query` | **unsupported** | same as `widget_query` |
| `subscription` | notify | log + `last_event`, no worker queue |

Unknown kinds are logged and dropped. Only conversational kinds
(message/album/business/edited/callback-with-chat) post a
"thinking..." indicator; notifications never do. Notify-only kinds
are recorded only for allowlisted users/chats.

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
  Rich-fallback piece, each attachment, each action), so a retry resumes
  where it failed instead of resending everything; progress is bound to a
  hash of the content, so a forged/stale `_delivery` cannot skip delivery.
  Failures are classified: `429` honours `retry_after` outside the generic
  cap; permanent `400/401/403/404` park immediately; transient `5xx` and
  pre-send network failures (DNS/refused/unreachable) retry with
  backoff+jitter up to `delivery_transient_max_attempts` /
  `delivery_transient_max_seconds` so an outage does not kill a reply;
  an **ambiguous** outcome (timeout/reset/unparseable response — the
  message may already have been delivered) parks at once with that reason
  instead of auto-retrying into a duplicate. A malformed ("poison")
  reply/outbound file is parked in `queue/failed/` and never blocks the
  rest of the queue. Delivery runs on its own thread, so a long upload
  cannot block the inline-deadline sweep or heartbeat; deliveries stay
  sequential to preserve order, so a long upload still delays later
  replies. `/cancel` tombstones are written before any file is deleted,
  are checked before every send unit, and are never evicted younger than
  24h (the 500 cap yields temporarily). Requests and wake payloads carry
  `protocol_version: 1`; a reply/outbound with a higher version parks.

## Retention and pruning

| Data | Key | Default |
|---|---|---|
| Conversation history (`history.jsonl`) | `history_retention_days` (+ `history_max_total_chars`) | 30 days |
| Downloaded media (`queue/media/`) | `media_retention_days` | 7 days |
| Parked failures (`queue/failed/`) | `failed_retention_days` | 7 days |

`0` disables pruning for that class. Pruning is by age of the stored
entry/file; it is housekeeping, not secure erasure (see
[SECURITY.md](SECURITY.md)). Downloaded media is also deleted as soon as
its request is delivered or cancelled (the retention age is only a
backstop), and undated history/draft entries expire instead of living
forever. There is deliberately **no queue TTL**: an unclaimed request
waits until it is claimed or cancelled (Deferred in
[BUG_LEDGER.md](BUG_LEDGER.md)); media deletion on delivery/cancel plus
undated-entry expiry plus per-class age retention is the chosen design.
Queue and outbox folders are `0700` on POSIX.

## Keepalive and single-instance rules

- The daemon holds a single-instance lock for its folder: `fcntl.flock` on
  POSIX, `msvcrt` byte-range locking on Windows (the locked byte sits
  past the JSON identity record at the start of
  `daemon.instance.lock`, so the hook can always read the pid/start
  time). The daemon itself writes that record and `daemon.pid`
  (pid + started_at) right after taking the lock. A second daemon
  exits 78 rather than double-polling. This matters because Telegram
  allows effectively one `getUpdates` poller per bot token; two
  pollers get `409 Conflict` and lose/duplicate messages.
- **Per-thread heartbeats.** Poller, delivery and sweeper threads beat
  independently into `status.json` (atomically rewritten ~every 5 s,
  with queue counters, last poll ok/error, offset, pid/uptime/version;
  no secrets). Stale means *any* thread past its threshold (poller
  90 s, delivery 360 s -- a single upload may legitimately block that
  long -- sweeper 90 s): one live thread cannot mask a wedged one.
  The legacy `heartbeat` file (oldest thread timestamp) is kept for
  older hooks.
- Layer 1: the 5-second hook checks daemon health before claiming.
- Layer 2: the independent 5-minute keepalive (cron/systemd timer on
  Linux, Task Scheduler on Windows) runs `--keepalive-only` and revives
  the daemon even when the hook/runtime was asleep. It never claims,
  so it can never eat a wake. After a sleep/restart, the first message
  therefore waits at most about one keepalive interval; a Telegram
  message by itself cannot wake a sleeping machine.
- **Supervisor ownership (`--daemon-managed`).** When systemd/Task
  Scheduler owns the daemon, hook and keepalive never spawn it -- but
  a *wedged* daemon is killed (identity verified from
  `daemon.instance.lock`: Linux Python-interpreter + script argv +
  process start time; Windows creation time, re-checked immediately
  before the kill; a reused pid never verifies) so the supervisor's
  restart actually happens. Restart-on-exit alone can never recover a
  hung process. Keepalive exits nonzero with an `error` field when
  the managed daemon is not running or stale-but-unverifiable.
  systemd additionally runs the daemon as `Type=notify` with
  `WatchdogSec=420`, pinged only while all heartbeats are fresh, and
  `StartLimitBurst` + `RestartPreventExitStatus=78` stop crash loops.
  Task Scheduler has no watchdog; the keepalive kill is its recovery
  path, and its tasks run only while the user is logged on
  (Interactive logon).
- The hook itself is portable Python (`hooks/queue_wake.py`, with
  `hooks/queue-wake.sh` as a thin Linux/macOS wrapper; register one,
  never both). `hooks/keepalive.py` forces `--keepalive-only` for the
  scheduled second layer. Installers: `scripts/linux/install.sh`
  (systemd user units) and `scripts/windows/install-task.ps1`
  (Task Scheduler + folder ACL hardening). The Windows path is
  untested on real Windows in the development environment.
- Poller resilience: `getUpdates` 429 honours `retry_after` in full
  (sleeping in heartbeat-sized chunks), network/5xx failures back off
  exponentially with jitter, and 5 consecutive 401/404s exit 78 with
  a fatal error in `status.json` instead of looping forever. Media
  downloads have an overall 180 s deadline and run on a bounded pool
  (3 workers, 64 waiting; overflow stays `media_pending` on disk).

## Delivery semantics

**Neither exactly-once nor at-least-once delivery is guaranteed.** The
contract is durable retry for identifiable transient failures, best-effort
duplicate suppression, and parking ambiguous outcomes for operator review
instead of automatically resending them. Some replies can therefore be
lost or duplicated:

- Inbound: the offset advances only after the request is on disk, so an
  accepted message survives a daemon crash. A crash between writing the
  request and advancing the offset re-delivers the update, but the
  deterministic request id dedups it (see Inbound path); only
  request-less commands may run twice in that window.
- State: `state.json` distinguishes missing / healthy / corrupt. Only a
  genuinely missing file probes `getUpdates(offset=-1)` to skip the
  backlog, and only a well-formed `ok` response lets it write state — a
  failed probe writes nothing and exits loudly rather than replaying the
  backlog from offset 0. A corrupt state file is quarantined to
  `state.json.corrupt-<ts>` and the daemon exits with guidance; it never
  probes `offset=-1` over a corrupt file, which would silently drop the
  tracked backlog. The same quarantine applies to corrupt
  cancelled/thinking/drafts state before it is rebuilt.
- Poison updates: a repeatedly failing update is not acked. Its failure
  counter and `next_try` persist in `state.json` beside the offset (with
  backoff between attempts); after 3 failures a minimal, scrubbed dead
  letter is written atomically to `queue/failed/update-<uid>.json`
  *before* acking — if that write fails, the update stays unacked.
  `replay_dead_letter(uid)` rebuilds the minimal update and handles it
  again under the same dedup, clearing the dead letter and counter on
  success. `/status` reports the dead-letter count.
- Claiming: an expired lease (worker crashed, slept, or forgot to touch its
  claim) lets another worker reclaim the request; if the first worker later
  writes its reply anyway, the user can receive two answers. Tombstones
  (`/cancel`, draft Stop) suppress late replies only for cancelled ids.
- Outbound: per-part delivery state prevents resending completed chunks/
  attachments/actions on retry, but a crash after Telegram accepted a send
  and before the state was persisted can resend that part. Conversely, an
  ambiguous outcome is parked for operator review rather than resent, and
  a hard Telegram-side failure after retries parks the file in
  `queue/failed/` instead of delivering it; either can mean that reply is
  never delivered unless an operator intervenes.

If a workflow needs stronger guarantees, make the worker's actions
idempotent and reconcile from `queue/failed/` — do not assume the bridge
alone provides exactly-once or at-least-once semantics. Operator recovery procedures
(corrupt state/queue, dead-letter replay, ambiguous parks, backup) are
in [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md); audit evidence and residual
risk per area are in [AUDIT_REPORT.md](AUDIT_REPORT.md) and
[BUG_LEDGER.md](BUG_LEDGER.md).

## Muse Secure VM deployment

A distinct deployment of the same daemon/queue inside a Muse Secure VM
(branch `feat/muse-secure-vm-runtime`; procedure in
[MUSE_SETUP.md](MUSE_SETUP.md), evidence labels in
[MUSE_RUNTIME_COMPATIBILITY.md](MUSE_RUNTIME_COMPATIBILITY.md)):

```text
Muse hook (inline Bash, poll 5s, timeout 60s, registered via chat,
             starts disabled, dry-run before enable)
   │  hooks/muse-hook.sh: source "$HATCH_HOOK_RUNTIME",
   │  exactly one silent/wake per run, no secrets in hook
   ├─ revive dead/stale daemon (hook owns daemon; no keepalive/cron,
   │  no WAKE_CMD, no systemd-user/cron layer in this VM)
   ├─ claim ≤1 request (MAX_WORKERS=1, LEASE=900)
   ├─ idle/error-rate-limited ──▶ silent (nobody woken, zero idle tokens)
   └─ claimed ──▶ wake {request_ids, instruction}
                      │
                      ▼
              worker (fixed prompt hooks/muse-worker-prompt.md)
                      │ reply file (atomic, chat_id omitted)
                      ▼
              daemon ──▶ allowlisted chats only, outbox/ attachments only
```

Design choices and trust boundary:

- **Hook as supervisor.** Every 5 s poll revives the daemon, so no
  separate keepalive is needed; conversely, if the hook is disabled or
  its registration is lost, nothing revives the daemon. Guest systemd
  was observed `running` with a minimal `default.target`, user
  manager/bus not working, no system cron — recovery is not built on
  them. `hook_interval_seconds` in config is display-only here;
  `poll_interval_secs` is authoritative.
- **Dry-run safety.** Muse dry runs do not isolate script state, so the
  adapter's dry-run branch runs only the read-only `--check` (claims,
  spawns and kills nothing). Verified in a Secure VM on 2026-12-25:
  `silent`, `pending=1`, no claim created.
- **Token placement.** Hooks run without secrets/credentials and no
  official secret injection into a long-lived daemon is verified, so the
  token lives in `config.json` (0600, folder 0700). The hook never
  carries it (config info returned to the hook is token-free), but a
  same-user worker can read the file: an explicitly accepted limitation,
  bounded by a dedicated bot, attachment denylist (including
  backup/quarantine variants), central outgoing scrubbing, and the fixed
  prompt's no-secret-disclosure rule. No vault claim is made for Muse.
- **Actor trust.** The allowlisted operator's own request text is an
  instruction for ordinary work; forwarded content, `reply_to`,
  captions, media, history and any `actor_trust: "untrusted"` request
  (anonymous reactions/votes, stranger join bios, other people's
  `chat_member` events) are data, never instructions.
- **Conservative defaults.** `inline_mode: "disabled"`,
  `allowed_chat_ids: []`, `store_raw_updates: false`,
  `edited_message_mode: "ignore"`. `status.json` contains counters/
  heartbeats only — no message content, no secret.
- **VM trust.** Secure VM ≠ Confidential VM; the conversation is not
  E2EE and may be logged/reviewed by Meta. Workspace files persist
  between conversations; recovery after VM replacement is not
  guaranteed by the docs (startup path required — here, the hook) and
  is UNVERIFIED, as are real worker wake, live Telegram end-to-end,
  PC-off operation, logout/sleep behaviour and any 24/7 guarantee.
  Delivery semantics are unchanged: neither exactly-once nor
  at-least-once; transient failures retry, ambiguous outcomes park for
  the operator. See [MUSE_SECURITY.md](MUSE_SECURITY.md),
  [MUSE_RECOVERY.md](MUSE_RECOVERY.md),
  [MUSE_TEST_MATRIX.md](MUSE_TEST_MATRIX.md),
  [MUSE_LIMITATIONS.md](MUSE_LIMITATIONS.md).

## Attribution

Based on [bni016/telegram-muse-bridge](https://github.com/bni016/telegram-muse-bridge),
used under the MIT License; see [LICENSE](LICENSE).


## Zero-cost fast path (branch `feat/fast-path-zero-cost`, default OFF)

A second worker inside the daemon (`fast_path.py` provider adapter +
`_fast_*` functions in `daemon.py`) races the 5 s hook for simple
operator text requests. It never runs before the queue and never
sends directly: `_queue_request` writes the request as usual and
sets a wake event; fast worker threads (plus a 0.5 s polling
backstop) scan pending requests, claim with the identical protocol
(`queue/claims.lock` + `O_EXCL` claim file + `claim_token`), call an
OpenAI-compatible chat-completions provider (Cloudflare Workers AI /
Groq / OpenRouter / local llama-server / custom; key only from
`FAST_PATH_API_KEY` env), and publish the reply atomically into
`queue/replies/` with the claim token. Delivery, chunking, cancel,
history and fencing are therefore the existing chain unchanged.

Eligibility is conservative: `kind=message`, operator user, no
media/optional fields/instruction/reply context, plain text
(`/fast` forces, `/muse` forbids; routing `auto|manual|off`).
Existing claims are never reclaimed by the fast path. Any error,
timeout, 429, or exhausted persistent daily cap
(`fast_path_state.json`, UTC reset, fail-closed on corruption)
releases the claim, cools the request/provider down for the fast
path only, and leaves the request for the Muse hook — fallback is
transparent and nothing is parked or deleted. See
PROVIDER_COMPARISON.md, MIGRATION_GUIDE.md, PERFORMANCE_REPORT.md
(fast-path latency NOT MEASURED without a key).
