# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions are only
cut once the behaviour below has been verified live.

> Real Windows and live Telegram end-to-end behaviour have **not** been
> tested in the development environment yet, and exactly-once delivery is
> not guaranteed. Entries below describe the intended design/config surface,
> not a verified release.

## [Unreleased]

### Fixed

- Retention `0` now truly disables time-based pruning for media, `failed/`
  and history (previously `0` deleted everything older than now).
- Inline queue mode has a real deadline (`inline_answer_timeout_seconds`
  from receipt): on timeout a fallback answer is sent and the late worker
  reply is discarded; an `answerInlineQuery` failure retries with backoff
  and finally parks in `failed/` instead of silently deleting the reply.
- History matching is exact on chat **and** thread: the main conversation
  no longer receives topic history, and chat-less updates get no history.
- Win32 `ctypes` calls in the wake hook declare exact `restype`/`argtypes`
  (pointer-sized `HANDLE` as `c_void_p`) for OpenProcess,
  GetExitCodeProcess, GetProcessTimes, TerminateProcess and CloseHandle.
- Rich buttons use the official Bot API markup
  (`type="callback_data" data=...`, `type="url" url=...`,
  `type="copy_text" text=...`; `link` style only for callback buttons).
- Rich HTML/blocks fallback extracts real plain text from the HTML/blocks
  instead of sending "…"; if nothing can be extracted the delivery fails
  and is parked rather than sending a placeholder.
- `store_raw_updates: false` now stores only the minimal per-kind payload
  (ids, query/data text), never the raw update object.
- Draft mappings use a composite `chat_id:draft_id` key and are cleaned up
  on completion, cancel and failure, with hourly expiry pruning.

### Added

- Documentation set: `README.md` (English), `README.fa.md` (Persian, RTL),
  `INSTALL.md` (Linux/systemd + cron, Windows/Task Scheduler),
  `ARCHITECTURE.md`, `SECURITY.md`, and this changelog. A test report will
  be added later, once real test results exist — it is intentionally absent
  for now.
- New configuration keys, all present in `config.example.json` with the
  defaults shown:
  - `max_workers` (`2`) and `lease_seconds` (`300`): bounded worker
    concurrency and claim-lease length.
  - `hook_interval_seconds` (`5`): wake-hook poll interval; idle polls
    return `{"wake": false}` and wake nobody.
  - `history_max_total_chars` (`20000`) and `history_retention_days` (`30`),
    alongside the existing `history_limit` (`4`) / `history_char_cap` (`600`)
    short-history defaults.
  - `media_retention_days` (`7`) and `failed_retention_days` (`7`): age-based
    pruning of downloaded media and parked failures.
  - `album_debounce_ms` (`1200`) and `album_max_items` (`10`): album
    (`media_group_id`) aggregation into a single request.
  - `edited_message_mode` (`"ignore"`; `"queue"` queues edits as new marked
    requests).
  - `inline_mode` (`"echo"`; `"queue"` waits at most
    `inline_answer_timeout_seconds`, default `8`, then falls back;
    `"disabled"` answers empty).
  - `streaming_enabled` (`true`) and `draft_can_stop` (`true`): private-chat
    `sendRichMessageDraft` streaming with `can_stop`; a
    `stopped_message_generation` update tombstones the request and
    suppresses late replies.
  - `store_raw_updates` (`false`): raw Telegram updates are not kept in
    queue files unless explicitly enabled.
- Official Telegram Rich messages (Bot API 10.5) via `sendRichMessage`,
  with per-chunk plain-text fallback if a Rich chunk is rejected.
- Bot commands `/start`, `/help`, `/status`, `/cancel` (tombstoning,
  topic-scoped) and `/rich` (reformat from the content itself).
- Two-way allowlist (inbound user+chat, outbound chats only) and outbox
  confinement: attachments must resolve inside `attachment_root`, with
  bridge config/logs/history/state/queue hard-denied.
- Second keepalive layer (5-minute cron/systemd timer on Linux, Task
  Scheduler on Windows, `--keepalive-only`, never claims) in addition to
  the 5-second wake hook reviving the daemon. Single-instance locking via
  `fcntl` on POSIX and `msvcrt` on Windows.
- `.gitignore` coverage for the new runtime artifacts (drafts state, claim
  files, atomic-write temp files, logs) alongside config/queue/outbox.

### Known limitations

- Not tested on real Windows or against live Telegram end to end in the
  development environment.
- Exactly-once delivery is not guaranteed: crash/lease-expiry windows can
  duplicate a reply, and hard Telegram-side failures park files in
  `queue/failed/` instead of delivering them.

## Attribution

Based on [bni016/telegram-muse-bridge](https://github.com/bni016/telegram-muse-bridge),
used under the MIT License; see [LICENSE](LICENSE).
