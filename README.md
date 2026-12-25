# Telegram Muse Bridge

A file-queue bridge between a Telegram bot and a personal agent (Muse or
any runtime that can wake a worker from a hook). A small Python daemon polls
Telegram and writes each accepted message as a JSON file in a queue folder; a
hook checks that folder every 5 seconds and wakes an agent worker **only**
when work exists. Idle time therefore costs zero agent tokens: no AI API is
called by the daemon, and `{"wake": false}` wakes nobody.

Persian documentation: [README.fa.md](README.fa.md) ·
Install: [INSTALL.md](INSTALL.md) ·
Design: [ARCHITECTURE.md](ARCHITECTURE.md) ·
Security: [SECURITY.md](SECURITY.md) ·
Changes: [CHANGELOG.md](CHANGELOG.md) ·
Audit: [AUDIT_REPORT.md](AUDIT_REPORT.md) ·
Bugs: [BUG_LEDGER.md](BUG_LEDGER.md) ·
Recovery: [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md) ·
Tests: [TEST_REPORT.md](TEST_REPORT.md) ·
Muse Secure VM: [MUSE_SETUP.md](MUSE_SETUP.md) ·
[MUSE_SECURITY.md](MUSE_SECURITY.md) ·
[MUSE_TROUBLESHOOTING.md](MUSE_TROUBLESHOOTING.md) ·
[MUSE_RECOVERY.md](MUSE_RECOVERY.md) ·
[MUSE_RUNTIME_COMPATIBILITY.md](MUSE_RUNTIME_COMPATIBILITY.md) ·
[MUSE_TEST_MATRIX.md](MUSE_TEST_MATRIX.md) ·
[MUSE_LIMITATIONS.md](MUSE_LIMITATIONS.md) · [PRODUCTION_HARDENING_REPORT.md](PRODUCTION_HARDENING_REPORT.md) · [RELEASE_CHECKLIST.md](RELEASE_CHECKLIST.md) · [RELEASE_NOTES.md](RELEASE_NOTES.md)

> **Status — production-hardening branch (pre-release, not stable)
>
> - **Current branch:** `feat/production-hardening-1.2.0` at commit `3bc2eb2d3ac2755787fb0b8251df0aeed3462e6e`; based on the Muse runtime + optional Fast Path RC.
> - **CI run [#70](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51819544830) passed 9/9 jobs** on Ubuntu, Windows and macOS with Python 3.11, 3.12 and 3.13. Each job ran 383 unittest cases; platform-specific skips are recorded in `TEST_REPORT.md`.
> - New hardening in this branch: atomic request-queue backpressure (default 1,000), 7-day unclaimed-request TTL with claim-lock fencing and active-media protection, 512 MiB aggregate media-cache reservations, orphan partial cleanup, album redelivery recovery, typing retry/liveness fixes, and previous cancellation/attachment/Worker hardening.
> - CI uses mocked Telegram APIs. A live Test Bot end-to-end run, real Muse worker wake, VM restart recovery, real Windows desktop/Task Scheduler acceptance and a deployed Worker/source parity check remain unverified.
> - **Neither exactly-once nor at-least-once delivery is guaranteed.** Ambiguous outcomes can be parked for operator review; a crash around Telegram acceptance can still cause loss or duplication.
> - The documented Muse VM runs daemon and worker as the same root identity. File modes do not isolate the bot token from that worker. Queue, history and media are plaintext at rest.
> - Fast Path remains OFF by default. Remote routing sends message text and history outside the VM. Request-count limits are not billing guarantees.
> - This branch is a hardening candidate, not a 9.5/10 or production-readiness claim. See `PRODUCTION_HARDENING_REPORT.md` and `RELEASE_CHECKLIST.md`
## How it works

```text
Telegram user ──message──▶ daemon ──▶ queue/requests/<id>.json
hook (every 5s) ──claims──▶ {"wake": true, "request_ids": [...]} ──▶ agent worker
agent worker ──▶ queue/replies/<id>.json ──▶ daemon ──▶ Telegram user
```

- **Daemon + file queue.** `daemon.py` (Python 3.11+, standard library only)
  long-polls `getUpdates`, applies the allowlist, downloads media, aggregates
  albums, and delivers replies/outbound files from the queue.
- **5-second wake hook.** The hook atomically claims pending requests and
  prints one JSON object. On `{"wake": false}` no worker is woken; on
  `{"wake": true, ...}` one worker is woken with the claimed request ids.
- **Bounded concurrency.** At most `max_workers` (default **2**) requests are
  claimed at once. Each claim is a lease of `lease_seconds` (default **300**)
  measured from the claim file's mtime; the worker must touch its claim
  immediately and at least every 60 seconds, or another worker may reclaim
  the request (and duplicate the reply).
- **Second keepalive layer.** The 5-second hook revives a dead/stale daemon;
  an independent 5-minute keepalive (cron/systemd timer on Linux, Task
  Scheduler on Windows, `--keepalive-only`) revives it even if the
  hook/runtime slept. The keepalive never claims requests. When a
  supervisor owns the daemon (`--daemon-managed`), a wedged daemon --
  any thread heartbeat in `status.json` past its threshold -- is killed
  (identity verified from `daemon.instance.lock`) so the supervisor
  restarts it; systemd additionally gets a native watchdog
  (`Type=notify` + `WatchdogSec`).
- **One poller per token.** Never run the same bot token in two places:
  Telegram answers `409 Conflict` and messages are lost or duplicated. Use a
  separate bot per install.

## Features

- **Two-way allowlist.** Inbound: only `allowed_user_ids`, and only in their
  private chat or an explicitly listed `allowed_chat_ids` chat (empty means
  private chats only, never "any group"). Outbound: replies, proactive
  messages and actions may only target allowlisted chats (allowed chats plus
  allowed users' private chats); anything else is parked in `queue/failed/`.
- **Commands:** `/start`, `/help`, `/status` (queue/claim/heartbeat summary),
  `/cancel` (immediate stop; tombstones suppress late replies, topic-scoped
  inside a forum topic), `/rich` (reformat the following text — or the replied
  message — as a Rich message, chosen from the content itself).
- **Album aggregation.** Photos/videos sent as an album (`media_group_id`) are
  debounced (`album_debounce_ms`, default 1200 ms after the last item) and
  delivered to the worker as **one** request with all items, capped at
  `album_max_items` (default 10); overflow starts a further aggregated
  request instead of being dropped.
- **Official Rich messages (Bot API 10.5).** Replies with `"rich": true` are
  sent with `sendRichMessage` (`rich_message` markdown/html/blocks,
  `is_rtl` from `rich_rtl`). If Telegram rejects a Rich chunk, that chunk
  falls back to plain text so the answer still arrives.
- **Streaming drafts, private chats only.** With `streaming_enabled`, a worker
  can stream progress via `sendRichMessageDraft`. Drafts are ephemeral
  previews and are only ever sent to an allowlisted user's **private** chat —
  never to groups. With `draft_can_stop` the draft carries `can_stop`, so
  Telegram shows its native Stop button; a resulting
  `stopped_message_generation` update tombstones the request and suppresses
  any late draft/reply. The final answer is still sent as a normal
  (Rich or plain) message.
- **Inline queries.** `inline_mode` defaults to `"disabled"` (empty
  answers; inline text typed in any chat never reaches a worker unless
  you opt in). `"echo"` answers allowlisted users immediately by echoing
  the query; strangers get an empty answer in every mode.
  `inline_mode: "queue"` queues the query for a worker but waits at most
  `inline_answer_timeout_seconds` (default 8) before answering with a
  fallback, so the inline UI never hangs; a late worker answer is discarded,
  not posted to the private chat. `"disabled"` answers empty.
- **Edited messages.** `edited_message_mode: "ignore"` (default): edits never
  retrigger work. `"queue"`: an edit is queued as a new, clearly marked
  request — expect possible duplicate answers.
- **Short history.** Each request carries recent history from the same
  chat/thread: `history_limit` messages (default **4**), each capped at
  `history_char_cap` characters (default **600**), with an overall
  `history_max_total_chars` cap and `history_retention_days` pruning.
- **Outbox confinement.** Outbound attachments must resolve (symlinks
  included) to inside `attachment_root` (default `outbox/`). Bridge files —
  config, logs, history, state, queue — are hard-denied even if
  `attachment_root` is mispointed at the bridge folder.
- **Retention.** Downloaded media, failed deliveries and history are pruned
  after `media_retention_days` / `failed_retention_days` /
  `history_retention_days` (defaults 7 / 7 / 30; `0` disables pruning for
  that class — the disk then grows until you clean it).
- **Update-type policy.** Every official update type has one explicit
  policy (queue / notify-only / unsupported; see the table in
  [ARCHITECTURE.md](ARCHITECTURE.md#update-types)). Inline-mode callback
  replies edit the inline message (`editMessageText` by
  `inline_message_id`); game callbacks are answered with the configured
  `game_url`; join requests can be answered with `approve_join` /
  `decline_join` actions; business messages are answered on their
  `business_connection_id`. **Widget queries are not supported**
  (`widget_query` / `shared_widget_query` are never requested:
  `answerWidgetQuery`'s ~15 s deadline and `sign_data` do not fit the
  file-queue + worker model), and neither are channel posts, guest
  messages, shipping/pre-checkout queries or managed-bot updates.
- **Status file.** The daemon atomically writes `status.json` (per-thread
  heartbeats, last poll ok/error, queue counters, oldest request,
  pid/uptime/version/offset; no secrets). `/status` reads the same file
  and reports stale as stale.
- **Raw updates off by default.** `store_raw_updates: false` stores only the
  minimal fields needed to process/answer the update (ids, query/data
  text — never the raw object with sender/chat profiles); enabling it keeps the raw Telegram update in
  the queue file (more plaintext on disk — see [SECURITY.md](SECURITY.md)).

## Quick start

1. Create a bot with [@BotFather](https://t.me/BotFather) and note your
   numeric Telegram user id (a number, not your username).
2. Copy `config.example.json` to `config.json`, set `allowed_user_ids` to
   your id as a JSON number. Choose either direct Bot API mode (set
   `TELEGRAM_BOT_TOKEN` in the daemon environment or `bot_token` in config)
   or the single-Worker proxy mode described in
   [MIGRATION_GUIDE.md](MIGRATION_GUIDE.md).
3. Register the 5-second wake hook and the 5-minute keepalive for your
   platform — Linux: `scripts/linux/install.sh` (systemd user units) or
   cron; Windows: `scripts/windows/install-task.ps1` (Task Scheduler).
   Full steps, requirements (Python 3.11+, systemd 240+, Windows 10
   22H2/11) and the `--daemon-managed` ownership rule are in
   [INSTALL.md](INSTALL.md).
4. Message the bot without opening the agent app; a request should appear in
   `queue/requests/`, a worker should wake, and the reply should arrive in
   Telegram. (This live flow is exactly the part not yet verified in the
   development environment — see Status above.)

## Muse Secure VM

Running inside a Muse Secure VM is a distinct deployment: the Muse hook
(inline Bash, `poll_interval_secs=5`, `script_timeout_secs=60`, registered
through chat — UI registration is not documented) runs
`hooks/muse-hook.sh`, which revives the daemon and claims one request per
wake (`MAX_WORKERS=1`, `LEASE=900`); idle polls end `silent` and wake
nobody, so no keepalive/cron layer is used. The worker follows the fixed
prompt in `hooks/muse-worker-prompt.md`; install with
`scripts/muse/install-muse.sh`. The operator-reported live topology keeps
the real bot token only in the Cloudflare Worker Secret; the VM holds
`TELEGRAM_PROXY_SECRET` and the AI shared secret, not the bot token or a
Cloudflare account token. A same-UID worker can still read and use those
shared-secret capabilities. The supplied live Worker revision
(`d2f19ea`) has broad Bot API proxy authority; the hardened Worker in this
PR is not live until explicitly deployed and configured. The PR Worker
uses a SQLite Durable Object for atomic replay/quota state rather than
per-request KV writes; Free-plan quotas fail closed if exceeded. See
[MUSE_SECURITY.md](MUSE_SECURITY.md). `inline_mode` defaults to
`"disabled"`. Full procedure, evidence labels
and honest NOT TESTED list: [MUSE_SETUP.md](MUSE_SETUP.md),
[MUSE_RUNTIME_COMPATIBILITY.md](MUSE_RUNTIME_COMPATIBILITY.md),
[MUSE_TEST_MATRIX.md](MUSE_TEST_MATRIX.md),
[MUSE_LIMITATIONS.md](MUSE_LIMITATIONS.md). Tests on this branch: 305
Historical Muse Secure VM branch validation: [CI run #31, attempt 2](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51766640115) passed all 9 jobs. The current production-hardening branch has separate evidence in the status block above and in `TEST_REPORT.md`.

## Optional Fast Path (OFF by default)

The existing Muse queue/worker path remains the default and is always
available as fallback. The optional OpenAI-compatible Fast Path can
answer eligible operator text through Cloudflare Workers AI, Groq,
OpenRouter or a local llama.cpp server. It is disabled until
`fast_path_enabled: true`; use `/fast` and `/muse` for manual routing.
Automatic routing should be enabled only after quality and latency tests.

- **Privacy:** on a remote provider, message text and recent history leave
  the VM. Do not use remote routing for confidential content unless the
  provider's data policy is acceptable.
- **Secrets:** never put `FAST_PATH_API_KEY` in `config.json`, the hook, Git,
  an issue or a chat. POSIX supports a private `.fast-path.env` owned by
  the daemon user with mode 0600; Windows requires protected process-
  environment injection. In Muse Secure VM the worker shares root identity
  and can still read the key.
- **Cost:** the default cap is 150 requests/day, not a Neuron or billing
  ceiling. Cloudflare documents 10,000 Neurons/day as a free allocation;
  usage varies with prompts and outputs. Above the free allocation, a Paid
  plan is billable. Keep the account on the Free plan if paid usage is
  unacceptable.
- **Fallback:** provider errors, timeouts, 429/503 and exhausted local quota
  leave the request on Muse. No provider is contacted while idle.

See [MIGRATION_GUIDE.md](MIGRATION_GUIDE.md),
[PROVIDER_COMPARISON.md](PROVIDER_COMPARISON.md) and
[PERFORMANCE_REPORT.md](PERFORMANCE_REPORT.md).
## Configuration

All keys live in `config.json` (see `config.example.json`); startup
validation is strict and fails loudly on a placeholder token, a non-integer
or empty allowlist, or out-of-range values.

| Key | Default | Meaning |
|---|---|---|
| `allowed_user_ids` | — (required) | Numeric Telegram user ids allowed to use the bot |
| `allowed_chat_ids` | `[]` | Extra allowed group/forum chats; empty = private only |
| `bot_token` | `""` | Direct mode only; proxy mode requires empty token and `TELEGRAM_PROXY_SECRET` env |
| `telegram_api_base` | `https://api.telegram.org` | Set to `https://<worker>/tg` for the single-Worker Telegram proxy |
| `queue_dir` | `./queue` | Queue folder (requests/replies/claims/drafts/outbound/failed/media) |
| `attachment_root` | `outbox` | Only root outbound attachments may come from |
| `history_limit` / `history_char_cap` | `4` / `600` | History messages per request / chars per message |
| `history_max_total_chars` | `20000` | Overall history size cap |
| `history_retention_days` | `30` | Prune history older than this (`0` = keep) |
| `media_retention_days` / `failed_retention_days` | `7` / `7` | Prune media / failed files (`0` = keep) |
| `max_workers` | `2` | Max concurrently claimed requests |
| `max_pending_requests` | `1000` | Maximum queued requests; when full, the current Telegram update remains unacknowledged and is retried after capacity frees |
| `request_ttl_seconds` | `604800` | Age limit for unclaimed requests (7 days); expired requests are tombstoned and archived in `queue/failed/`; `0` disables expiry |
| `lease_seconds` | `300` | Claim lease from claim-file mtime |
| `hook_interval_seconds` | `5` | Wake-hook poll interval (display-only in the Muse deployment; the hook's `poll_interval_secs` is authoritative there) |
| `album_debounce_ms` / `album_max_items` | `1200` / `10` | Album aggregation wait / items per request |
| `edited_message_mode` | `"ignore"` | `"ignore"` or `"queue"` |
| `inline_mode` | `"disabled"` | `"disabled"` (default), `"echo"` or `"queue"` |
| `inline_answer_timeout_seconds` | `8` | Max wait for a queued inline answer |
| `streaming_enabled` | `true` | Allow `sendRichMessageDraft` streaming (private only) |
| `draft_can_stop` | `true` | Send `can_stop` so the user can stop generation |
| `store_raw_updates` | `false` | Keep raw Telegram updates in queue files |
| `delivery_transient_max_attempts` / `delivery_transient_max_seconds` | `60` / `86400` | Retry budget for transient (5xx / pre-send network) delivery failures |
| `allow_hardlinked_attachments` | `false` | Permit hardlinked files in the outbox (bridge-file hardlinks always refused) |
| `thinking_indicator` | `"typing"` | `"typing"` (Telegram chat action, renewed while work is pending), `"message"` (legacy thinking message), or `"off"` |
| `thinking_text` | `"thinking..."` | Text used only when `thinking_indicator: "message"` |
| `rich_rtl` | `false` | `is_rtl` for Rich messages/drafts |
| `max_download_mb` / `max_upload_mb` | `20` / `50` | Per-file media size caps |
| `max_media_cache_mb` | `512` | Aggregate downloaded-media cache ceiling. If full, downloads stay pending and retry without consuming media-failure attempts. |
| `game_url` | `""` | https URL answering game callbacks (`answerCallbackQuery` url); empty = games answered "not configured" |
| `bot_commands` | start/help/status/cancel/rich | Command menu (registration overwrites the whole menu) |

## Worker reply format

The woken worker touches `queue/claims/<id>.claim` first (and at least every
60 s), reads `queue/requests/<id>.json`, then atomically writes
`queue/replies/<id>.json` (temp file in the same folder + rename). If the
request file no longer exists, it was cancelled — write nothing. Omit
`chat_id` so the reply goes to the request's own chat. Copy the exact `claim_token` from the wake instruction into the reply — it is required; without it the daemon parks the reply as stale and never delivers it.

```json
{
  "text": "hello",
  "rich": false,
  "claim_token": "<exact claim_token from the instruction>",
  "reply_to_message_id": 42,
  "buttons": [[{"text": "OK", "callback_data": "ok"}]],
  "attachments": [{"type": "photo", "file_path": "/path/to/bridge/outbox/img.jpg"}]
}
```

Proactive messages are JSON files dropped in `queue/outbound/` with an
allowlisted `chat_id` and `text` (attachments/actions follow the same rules).

## Security in one paragraph

The queue is plaintext on disk, the worker is an LLM reading untrusted
Telegram content, and anyone who can write to the queue can message
allowlisted chats and send files from `outbox/` — but cannot reach arbitrary
chats or attach files outside `outbox/` (including the config/token). Keep
the token in a secret store, run the worker with least privilege, and read
[SECURITY.md](SECURITY.md) before installing.

## Attribution & license

Based on [bni016/telegram-muse-bridge](https://github.com/bni016/telegram-muse-bridge),
used under the MIT License. This project is likewise MIT-licensed; see
[LICENSE](LICENSE).
