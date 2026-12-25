## [Unreleased]

- Add opt-in versioned AES-256-GCM encryption for daemon-owned queue JSON
  (replies, outbound, failed, drafts) and history.jsonl, with restart-safe
  per-file atomic migration from legacy plaintext.
- Preserve the plaintext queue/requests contract because Muse reads those
  files directly; raw downloaded media and staged outbox attachments are
  also not encrypted in this first subset.
- Require BRIDGE_STORAGE_KEY (base64 32 random bytes) when encryption is
  enabled; wrong-key startup fails closed, authenticated tampering is treated
  as corrupt, and same-UID isolation is not claimed.

# Changelog

## Worker proxy hardening — PR branch only, not deployed

Integrated the operator-supplied single Worker source (`d2f19ea`) selectively
into `feat/production-hardening-1.2.0`; did not merge the divergent source
branch wholesale and did not deploy to Cloudflare.

- Unified the Worker deployment as `telegram-bridge`, with Workers AI at
  `/ai/v1` and Telegram proxy at `/tg`.
- Added daemon proxy mode using `TELEGRAM_PROXY_SECRET`, Authorization
  headers, timestamp/HMAC signatures and per-request nonces; the real
  `TELEGRAM_BOT_TOKEN` remains a Worker Secret and is not placed in the
  daemon URL.
- Restricted Telegram methods, HTTP verbs, user/chat destinations, inbound
  `getUpdates`, file IDs/paths and inline/callback/join capabilities.
- Added per-minute/daily caps and fail-closed SQLite Durable Object state. Nonce replay, counters, update cursor and file/query capabilities are atomic within the single bot state object.
- Added Worker abuse/regression tests, daemon signature tests, migration
  documentation and a full-history Gitleaks CI job.

The old deployed Worker (`d2f19ea`) is not modified. The new daemon proxy
protocol is not compatible with that old Worker revision; a coordinated,
operator-approved deployment is required. CI is the only evidence for
branch code; no live Telegram/Cloudflare test is claimed.


## Production-hardening branch — 2026-12-25

Current branch: `feat/production-hardening-1.2.0`.
Verified code commit: `3bc2eb2d3ac2755787fb0b8251df0aeed3462e6e`.
CI run [#70](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51819544830)
passed all nine OS/Python jobs (383 tests per matrix job).

This branch adds atomic queue backpressure, seven-day unclaimed-request TTL
with claim-lock fencing and active-media protection, aggregate media-cache
limits, orphan partial cleanup, album redelivery recovery and typing
indicator retry/liveness hardening. See
[PRODUCTION_HARDENING_REPORT.md](PRODUCTION_HARDENING_REPORT.md).

This is not a stable release: live Muse/Telegram and desktop acceptance
remain open, and the same-root/plaintext and ambiguous-delivery limitations
remain explicit.

## [1.2.0-rc.1] - 2026-12-25

Release candidate combining the Muse Secure VM runtime and optional Fast Path.
See [RELEASE_NOTES.md](RELEASE_NOTES.md) and [RELEASE_CHECKLIST.md](RELEASE_CHECKLIST.md).


All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

> Real Windows and live Telegram end-to-end behaviour have **not** been
> tested in the development environment yet, and neither exactly-once nor
> at-least-once delivery is guaranteed. Entries below describe behaviour verified by the local
> mocked suites and the CI evidence named in
> [TEST_REPORT.md](TEST_REPORT.md) — not live verification.

### Aggregate media cache quota

- Added a default 512 MiB aggregate media-cache ceiling with concurrent
  in-flight reservations, in addition to the per-file download limit.
- Cache pressure leaves requests pending and retries later without
  consuming the media-download failure-attempt budget.
- `/status` reports cache usage and configured limit.

### Queue backpressure and request lifetime

- Added a configurable queue ceiling (default 1,000 pending requests).
  When full, the poller does not advance the Telegram update offset; the
  current update remains pending at Telegram and is retried after capacity
  frees. Capacity pressure is not treated as a poison update and is not
  dead-lettered.
- Added a configurable 7-day TTL for unclaimed requests. Active leases are
  respected; expired requests are cancellation-tombstoned before archival,
  retained in `queue/failed/` under existing retention, and any late worker
  reply is suppressed.
- `/status` reports queue capacity, expired request count and active
  backpressure.

### Typing indicator reliability

- Telegram `sendChatAction(typing)` responses are now checked; API rejections
  and request failures are visible in sanitized daemon logs rather than
  silently ignored.
- The renewal loop advances its last-success timestamp only after Telegram
  confirms success, honors `retry_after`, uses bounded backoff, and recovers
  from transient loop errors.
- The renewal thread is checked for liveness on each new request and can be
  restarted if it has stopped.
- Added regression tests for API rejection, rate-limit backoff, renew timing,
  reply-queued shutdown and renewal-loop survival.

### Fast Path implementation (integrated into 1.2.0-rc.1)

Opt-in zero-cost fast path (default OFF; old configs unchanged and
still valid). In-daemon worker races the 5 s hook using the same
claim protocol and reply chain; OpenAI-compatible providers
(Cloudflare Workers AI / Groq / OpenRouter / local llama-server /
custom), key only from `FAST_PATH_API_KEY` env, conservative
eligibility, `/fast`//`/muse` manual routing, daily cap with UTC
reset, 429/error/timeout fallback to Muse. Tests: **339**
unittest (306 + 33 new) + 38 offline, PASS locally; CI not run
(not pushed). Fast-path latency **NOT MEASURED** (no key) — see
PERFORMANCE_REPORT.md; provider figures UNVERIFIED — see
PROVIDER_COMPARISON.md. New docs: PROVIDER_COMPARISON.md,
MIGRATION_GUIDE.md, PERFORMANCE_REPORT.md.

### Muse Secure VM runtime integration (integrated into 1.2.0-rc.1)

Muse Secure VM deployment. Tests on this branch: **305** unittest
(120 + 49 + 65 + 44 + 16 new `tests/test_muse_runtime.py`) + 38 offline
checks. Final branch [CI run #31, attempt 2](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51766640115) (head `aab82e7`) passed
all 9 jobs (history: run #29 failed the 3 Windows jobs on the WSL
`bash` stub; CI #22/#23 cover the pre-branch tree, main CI #24 passed
all 9 jobs). Runtime probe in a Secure VM
(2026-12-25): harmless test hook registered disabled, dry run OK with
workspace visible, adapter dry run `silent` with `pending=1` and no claim
created (temporary queue, fake token; hook and test data removed),
`api.telegram.org` egress verified (404 on invalid token), detached
`setsid` process survived shell exit (PPID 1), guest systemd `running`
with minimal `default.target` but user manager/bus not working and no
system cron. Real worker wake, live Telegram end-to-end, PC-off
operation, logout/sleep behaviour, 24/7 guarantee and VM-restart
recovery remain **UNVERIFIED**; delivery remains neither exactly-once
nor at-least-once (transient retry, ambiguous park for operator).

### Added

- Muse hook adapter `hooks/muse-hook.sh` (inline Bash contract:
  `source "$HATCH_HOOK_RUNTIME"`, exactly one `silent`/`wake`,
  `poll_interval_secs=5`, `script_timeout_secs=60`, read-only dry-run
  branch because Muse dry runs do not isolate state, error wakes
  rate-limited to 1/30 min). The hook owns the daemon — every poll
  revives it, so no keepalive/cron — and claims one request per wake
  (`MAX_WORKERS=1`, `LEASE=900`).
- Fixed worker prompt `hooks/muse-worker-prompt.md` with explicit trust
  boundary (`actor_trust`, forwarded/history/media as data, never reveal
  token/config/secrets).
- Idempotent installer `scripts/muse/install-muse.sh`
  (`--check` read-only, `--uninstall` deletes nothing, never prints the
  token, backs up existing `config.json`, locks it 0600, queue/outbox
  0700).
- Documentation set: `MUSE_SETUP.md`, `MUSE_TROUBLESHOOTING.md`,
  `MUSE_SECURITY.md`, `MUSE_RECOVERY.md`,
  `MUSE_RUNTIME_COMPATIBILITY.md`, `MUSE_TEST_MATRIX.md`,
  `MUSE_LIMITATIONS.md`, with VERIFIED_OFFICIAL / VERIFIED_RUNTIME /
  UNVERIFIED / BLOCKED / NOT_SUPPORTED evidence labels.
- `tests/test_muse_runtime.py` (16 tests, MUSE-REG-001…008): check/dry-run
  side-effect freedom, token-free config info, adapter silent/wake
  mapping, outgoing scrubbing, attachment denylist variants,
  conservative defaults, installer idempotence, static contract.
- `actor_trust` marking for non-operator actors; central outgoing
  payload scrubbing; attachment denylist extended to
  backup/rotation/quarantine variants and key/credential files;
  `status.json` carries no message content.

### Changed

- `inline_mode` default is now `"disabled"` (was `"echo"`); `"echo"` and
  `"queue"` are explicit opt-ins. `config.example.json` updated to match.
- Token storage for Muse: `config.json` (0600, folder 0700) as an
  explicitly accepted limitation — hooks run without secrets and no
  official secret injection into a long-lived daemon is verified. No
  `WAKE_CMD` and no vault claim apply to the Muse deployment.
- `hook_interval_seconds` is display-only in the Muse deployment; the
  hook's `poll_interval_secs` is authoritative.
- README/README.fa/INSTALL/SECURITY/RECOVERY_GUIDE/ARCHITECTURE/
  TEST_REPORT/BUG_LEDGER updated for the Muse path and 305 tests.

## [1.1.0] - 2026-12-25

Comprehensive audit mission A–U (see [AUDIT_REPORT.md](AUDIT_REPORT.md)
and [BUG_LEDGER.md](BUG_LEDGER.md)); operator procedures in
[RECOVERY_GUIDE.md](RECOVERY_GUIDE.md). Local verification at release:
278 mocked tests (120 baseline + 49 input/recovery + 65 output/security
+ 44 supervisor/update/status) and `test_offline.py` ALL PASS (38
checks). Baseline CI #9 on GitHub commit `67c5d6b` (local `e39d15f`)
passed 4 jobs in 56 s and is historical baseline evidence only. Final
code CI run #22 (commit `41279a6`) and documentation CI run #23 (commit
`456186a`) both passed all 9 jobs; see
[TEST_REPORT.md](TEST_REPORT.md), "Final CI".

### Fixed

- Input/recovery audit (A/B/C/D/E/K/L): single-media placeholders store a
  durable `media_source` manifest before the offset is acked and
  `recover_media_pending()` resumes interrupted downloads at startup and
  in the sweeper, with persisted attempts/backoff and a terminal
  media-error state after 5 attempts (immediately for a legacy
  placeholder without `file_id`). Albums keep a durable `album_items`
  manifest with generation-guarded debounce, dedup and ordering by
  `message_id`, late-member join after restart, and per-member
  error/retry. Request-creating updates get a deterministic `uuid5`
  request id and stored `update_id`, so crash-before-offset redelivery
  dedups; invalid or below-offset `update_id`s are skipped. Corrupt
  `state.json` is quarantined (`state.json.corrupt-<ts>`) and the daemon
  exits 78 with manual-offset guidance — it never probes `offset=-1`
  over corrupt state; a missing state file probes only on a well-formed
  `ok` response. Poison updates persist a failure counter/backoff in
  `state.json` and, after 3 failures, land in a scrubbed dead letter
  (`queue/failed/update-<uid>.json`) before acking, replayable via
  `replay_dead_letter(uid)` under the same dedup. History appends and
  rotation are lock-serialised and malformed lines no longer empty the
  tail. Atomic writes fsync the directory (POSIX), `load_json_status`
  distinguishes missing/ok/corrupt, and corrupt critical files are
  quarantined before any rewrite.

- Supervisor/OS/update-types/status/CI audit (F/J/M/N/P/S/T/U):
  the daemon now writes its own pid + start time to
  `daemon.instance.lock`/`daemon.pid`; per-thread heartbeats
  (poller/delivery/sweeper) in atomic `status.json`, stale if any
  thread is past threshold; `--daemon-managed` keepalive really
  kills a verified wedged daemon for systemd/Task Scheduler to
  restart (PID-reuse-safe identity, creation/start time re-checked
  before the kill, lock probe never writes); systemd
  `Type=notify` + watchdog + `StartLimitBurst` +
  `RestartPreventExitStatus=78`, external queue/attachment
  `ReadWritePaths`, path escaping in units/install.sh; Task
  Scheduler Interactive-logon limitation documented, real-Python
  (Store-stub) rejection, keepalive log rotation, folder ACL
  hardening + verify via icacls; POSIX bridge/queue `0700`, systemd
  env-file mode check; Windows token plaintext/DPAPI limitation
  documented. Inline-mode callbacks edit the inline message, game
  callbacks answer with `game_url`, duplicate taps are suppressed,
  inaccessible messages queue against their chat. Widget queries
  are explicitly unsupported and no longer requested. All 29 update
  types have one policy (queue/notify/unsupported) driving
  `allowed_updates`; join requests carry `query_id` and
  `approve_join`/`decline_join` actions; business replies carry
  `business_connection_id`; thinking only for conversational kinds.
  `/status` reads `status.json`; keepalive exits nonzero with an
  error field when the managed daemon is down/unverifiable; log
  rotation is standard size-based. `getUpdates` 429 honours
  `retry_after` in full, network/5xx backoff is exponential with
  jitter, a revoked token exits 78 after 5 auth failures, media
  downloads have an overall deadline. Idle cost: inline sweep,
  delivery next-try peek, history tail read, bounded media pool and
  cached log handle no longer scan/parse/open per tick. Minimum
  Python is officially 3.11 everywhere; CI covers
  3.11/3.12/3.13 on Ubuntu/Windows/macOS with SHA-pinned actions,
  shell/PowerShell parse, hook entry points and
  `systemd-analyze verify`.

### Fixed

- Output/security/protocol audit (G/H/I/O/Q/R): cancellation is checked
  before every send unit and tombstones are written before deletion
  (never evicted under 24h; corrupt `cancelled.json` fails closed);
  ambiguous delivery outcomes park instead of duplicating, `429` is
  outside the generic cap, permanent errors park at once and transient
  failures get a long configurable budget; Rich-fallback progress is
  persisted per piece; forged/mistyped `_delivery` state cannot skip
  delivery; outbound `rich_html`/`rich_blocks`/`file_id` work and empty
  payloads park; attachments are identity-checked on the opened fd
  (symlink/FIFO/hardlink/Windows-path tricks refused); oversized table
  rows, button/rich/action caps, UTF-16 captions and link-preserving
  plain fallback; `protocol_version: 1` in requests/wake payloads with
  half-written-file grace, reply byte cap and chat binding; broader
  secret scrubbing, media deletion on delivery/cancel, undated-entry
  expiry and `0700` queue/outbox folders. Delivery uses durable retries
  for identifiable transient failures, best-effort duplicate suppression,
  and operator-review parking for ambiguous outcomes; neither
  exactly-once nor at-least-once delivery is guaranteed.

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
  `ARCHITECTURE.md`, `SECURITY.md`, `TEST_REPORT.md` (278 tests, baseline
  CI #9, final CI runs #22/#23, explicit NOT TESTED list),
  `AUDIT_REPORT.md` (A–U), `BUG_LEDGER.md`, `RECOVERY_GUIDE.md`, and this
  changelog.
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

- Not tested on real Windows 10/11, under a real Task Scheduler, under a
  real systemd user manager, or against live Telegram end to end in the
  development environment (mocked suites + CI parse/fake-kernel checks
  only; see TEST_REPORT.md).
- Neither exactly-once nor at-least-once delivery is guaranteed:
  crash/lease-expiry windows can duplicate a reply, while ambiguous
  outcomes and hard Telegram-side failures park files in `queue/failed/`
  for operator review instead of being resent or delivered automatically.
- Deferred, explicitly not implemented: DPAPI/Credential Manager token
  storage on Windows (token via env var or ACL-restricted config,
  plaintext either way); queue TTL (media deletion on delivery/cancel +
  undated-entry expiry + age retention chosen instead); parallel
  delivery (sequential by design, so a long upload delays later
  replies); Widget queries (deliberately unsupported — never requested).
- Minimum platforms: Python 3.11+, systemd 240+ on Linux, Windows 10
  22H2/11; Task Scheduler tasks run only while the user is logged on
  (Interactive logon).

## Attribution

Based on [bni016/telegram-muse-bridge](https://github.com/bni016/telegram-muse-bridge),
used under the MIT License; see [LICENSE](LICENSE).
