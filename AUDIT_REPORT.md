# Audit Report — comprehensive mission (A–U)

Date: 2026-12-25 (Asia/Tehran). Version audited: **1.1.0**.
Baseline: local commit `e39d15f`, corresponding to GitHub commit `67c5d6b`
on <https://github.com/utra1377Atomic/telegram-muse-bridge>. The fixes
described here were subsequently pushed: final code CI run #22 (commit
`41279a6`) and documentation CI run #23 (commit `456186a`) both passed all
9 jobs (see [TEST_REPORT.md](TEST_REPORT.md), "Final CI").

> **Honesty rule for this report.** "Verified" below means verified by the
> local mocked test suites (278 unit/integration tests + 38 offline checks,
> all green) or by static checks named explicitly. It does
> **not** mean verified against live Telegram, on a real Windows 10/11
> machine, under a real Task Scheduler, or under a real systemd user
> manager. Those remain **NOT TESTED** and are listed as such wherever they
> apply. No untested behaviour is reported as PASS anywhere in this
> document.

## Architecture (as audited)

```text
Telegram user ──getUpdates──▶ daemon.py ──▶ queue/requests/<id>.json
hook (every 5s) ──atomic claim──▶ {"wake": true/false, ...} ──▶ agent worker
agent worker ──▶ queue/replies/<id>.json / queue/drafts/<id>.json
daemon delivery thread ──▶ Telegram user        (queue/outbound/ for proactive)
keepalive (5 min) ──▶ revives/kills wedged daemon, never claims
supervisor: systemd (Type=notify + watchdog) or Windows Task Scheduler
            (Interactive logon only), or hook-owned with no supervisor
```

- `daemon.py` — Python **3.11+**, standard library only. Three threads with
  independent heartbeats: poller (`getUpdates`), delivery (replies /
  outbound / drafts, sequential to preserve order), sweeper (media
  recovery, retention, inline deadlines, `status.json`).
- File queue is the only daemon↔hook↔worker interface: `requests/`,
  `claims/`, `replies/`, `drafts/`, `outbound/`, `failed/` (parked /
  dead-letter), `media/`. Writes are atomic (temp file in the same folder,
  fsync, rename, directory fsync where supported).
- `hooks/queue_wake.py` — portable wake hook + keepalive logic
  (`fcntl` POSIX / `msvcrt` Windows locking); `hooks/keepalive.py` forces
  `--keepalive-only`; `hooks/queue-wake.sh` is a thin POSIX wrapper.
- Single-instance lock `daemon.instance.lock` carries a JSON identity
  record (pid + start time); `daemon.pid` mirrors it; `status.json` is
  written atomically (~every 5 s) with per-thread heartbeats, queue
  counters, last poll ok/error, pid/uptime/version/offset — no secrets.
- Delivery semantics guarantee **neither exactly-once nor at-least-once**:
  identifiable transient failures get durable retries and duplicate
  suppression is best-effort, but ambiguous outcomes are parked for
  operator review instead of being resent automatically. Telegram has no
  idempotency keys, so a crash between API success and the local progress
  write can duplicate one part, while a parked ambiguous or hard failure
  can leave a reply undelivered.
- Minimum platforms: Python 3.11+, Linux with systemd **240+** (or cron
  keepalive), Windows **10 22H2 (build 19045+) / 11**. macOS runs the
  daemon/hook as plain Python (no launchd installer).

## Summary table

| ID | Area | Severity | Status |
|---|---|---|---|
| A | Single-media download recovery | High | Fixed, verified (mocked) |
| B | Album aggregation recovery | High | Fixed, verified (mocked) |
| C | Inbound dedup / deterministic request id | High | Fixed, verified (mocked) |
| D | Corrupt `state.json` handling | Critical | Fixed, verified (mocked) |
| E | Poison-update dead letter | High | Fixed, verified (mocked) |
| F | Supervisor / wedged-daemon recovery | High | Fixed; real systemd/Task Scheduler NOT TESTED |
| G | Cancellation mid-delivery | High | Fixed, verified (mocked) |
| H | Delivery error classification | High | Fixed, verified (mocked) |
| I | Attachment confinement (TOCTOU etc.) | Critical | Fixed, verified (mocked) |
| J | Filesystem permissions / ACL | High | Fixed; real Windows ACL NOT TESTED |
| K | History concurrency | Medium | Fixed, verified (mocked) |
| L | Atomic write durability / corrupt JSON | High | Fixed, verified (mocked) |
| M | Callback queries (inline/game/…) | Medium | Fixed, verified (mocked) |
| N | Widget queries | Medium | Deliberately unsupported (Deferred by design) |
| O | Chunking, caps, draft registration | Medium | Fixed, verified (mocked) |
| P | Update-type policy (29 kinds) | Medium | Fixed, verified (mocked) |
| Q | Queue protocol versioning / parse safety | Medium | Fixed, verified (mocked) |
| R | Privacy: scrubbing, retention, media deletion | High | Fixed, verified (mocked) |
| S | `status.json` observability | Medium | Fixed, verified (mocked) |
| T | Poller resilience (429/backoff/token) | High | Fixed, verified (mocked) |
| U | Idle cost | Low | Fixed, measured locally |

Severity = worst credible impact before the fix (data loss, duplicate or
lost messages, secret exfiltration, silent wedge), not likelihood.

---

## A. Single-media download recovery — High

- **Root cause:** the media placeholder request did not durably store
  everything needed to resume (`file_id`/`file_size`/kind), and nothing
  re-drove an interrupted download after a restart, so a crash mid-download
  left `media_pending` forever (never claimed, never answered).
- **Reproduction:** send a photo, kill the daemon during the download,
  restart: request stayed pending indefinitely; legacy placeholders without
  a `file_id` also pended forever.
- **Impact:** silently lost user messages with media; queue wedged on that
  request.
- **Fix:** placeholder stores a `media_source` manifest **before** the
  Telegram offset is acked; `recover_media_pending()` runs at startup
  (after the single-instance lock) and periodically in the sweeper;
  attempts persist in the request (`media_attempts`/`media_next_try`,
  counted *before* downloading so a crash mid-download still counts) with
  backoff; after **5 attempts** — or immediately for a legacy placeholder
  with no `file_id` — the request reaches a terminal media-error state
  instead of pending forever. Downloads stream to a tmp file in the media
  directory, fsync, then `os.replace`; partial/tmp files are discarded on
  failure. An in-flight claim prevents duplicate downloads; cancelled or
  already-replied requests are untouched.
- **Verification:** `tests/test_input_recovery.py::MediaRecoveryTests`
  (manifest before download, crash-during-download recovery, retry then
  terminal after 5, legacy terminal, cancelled/replied untouched,
  in-flight guard, tmp-then-replace, no partial left, startup+sweeper
  wiring).
- **Remaining:** real Telegram file download (large files, real network
  drops) NOT TESTED; mocked API only.

## B. Album aggregation recovery — High

- **Root cause:** album state lived in memory (debounce timer + member
  list); a restart lost the grouping, members could flush early from a
  stale timer, arrive duplicated, or out of order.
- **Reproduction:** send an album, restart the daemon inside the debounce
  window: members were dropped, split into one-photo requests, or flushed
  incomplete.
- **Impact:** lost/duplicated/split album requests; wrong captions/order.
- **Fix:** durable album manifest (`album_items`, each member's
  `media_source`, caption, `update_id`) rewritten per member before that
  member's offset is acked; members dedup by `message_id` and are ordered
  by it at flush; a generation counter guards the debounce timer so a
  stale timer cannot flush early; recovered albums are re-registered with
  a fresh debounce timer so redelivered members can still join; one failed
  member records its own error, successful members are kept and not
  re-downloaded on retry; overflow past `album_max_items` starts a further
  aggregated request instead of truncating.
- **Verification:** `tests/test_input_recovery.py::AlbumRecoveryTests`
  (manifest per item, recovery after restart, late member joins, stale
  timer generation, dedup + sort, one-member failure keeps others,
  partial retry only failed member) plus album tests in
  `tests/test_bridge.py`.
- **Remaining:** live album delivery from a real Telegram client NOT
  TESTED.

## C. Inbound dedup / deterministic request id — High

- **Root cause:** request ids were random per attempt, so a crash between
  writing the request and persisting the offset caused Telegram to
  redeliver the update and the bridge queued (and answered) it twice;
  malformed `update_id` values were not validated.
- **Reproduction:** kill the daemon after the request file lands but before
  the offset write; on restart the same update is fetched and queued again.
- **Impact:** duplicate worker runs and duplicate replies.
- **Fix:** request-creating updates get a deterministic request id
  (`uuid5` over the update identity; albums use the first member's), the
  request stores `update_id`, and a redelivery is skipped if that id
  already exists in requests/replies/claims/failed or was cancelled.
  Updates with an invalid `update_id` (non-int, bool, negative) or below
  the current offset are skipped. Request-less commands
  (`/start`/`/help`/`/status`/`/cancel`) cannot dedup this way and may
  simply run again in that crash window — documented, accepted.
- **Verification:** `tests/test_input_recovery.py::DedupTests` (duplicate
  queues once with deterministic rid; duplicate after reply/claim/failed/
  cancel; invalid ids skipped; below-offset skipped; generic-kind dedup;
  offset-write failure stops the batch without killing the daemon).
- **Remaining:** neither exactly-once nor at-least-once is claimed (see
  Architecture);
  dedup covers the redelivery window, not every crash point.

## D. Corrupt `state.json` — Critical

- **Root cause:** missing and corrupt state were conflated. Treating a
  corrupt file as "first run" probes `getUpdates(offset=-1)`, which
  silently drops the whole tracked backlog; writing offset 0 instead
  replays it.
- **Reproduction:** truncate/corrupt `state.json`, restart: backlog
  silently skipped (or replayed), no operator signal.
- **Impact:** silent, unrecoverable message loss (or a duplicate flood).
- **Fix:** three-state load (missing / healthy / corrupt, via
  `load_json_status`; a non-object file or an offset that is not an
  int ≥ 0 — bool included — is corrupt). Only a genuinely missing file
  probes `offset=-1`, and only a well-formed `ok` response lets it write
  state; a failed probe writes nothing and exits loudly (75). A corrupt
  file is quarantined to `state.json.corrupt-<ts>` and the daemon raises
  `SystemExit` (exit code **78**) with recovery guidance; it never probes
  over a corrupt file. Recovery is manual: inspect the quarantined file,
  write a new `state.json` with the correct next offset, restart (see
  [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md)).
- **Verification:** `tests/test_input_recovery.py::StateTests` (probe skips
  backlog, empty backlog → offset 0, probe failure writes no state,
  corrupt quarantined and never probes, invalid offsets are corrupt,
  healthy state used without probe).
- **Remaining:** choosing the correct manual offset is an operator
  decision; a wrong offset still drops or replays — by design there is no
  automatic guess.

## E. Poison-update dead letter — High

- **Root cause:** a repeatedly failing update was either acked (lost) or
  retried at the head of the batch forever (blocking every later update).
- **Reproduction:** feed an update whose handler always raises: either it
  vanished or the poller wedged on it.
- **Impact:** lost messages, or total inbound stall.
- **Fix:** the update is not acked; its failure counter and `next_try`
  persist in `state.json` beside the offset, with backoff between
  attempts; after **3 failures** a minimal, scrubbed dead letter is
  written atomically to `queue/failed/update-<uid>.json` **before**
  acking — if that write fails, the update stays unacked.
  `replay_dead_letter(uid)` rebuilds the minimal update and handles it
  again under the same deterministic-rid dedup, clearing the dead letter
  and counter on success (and keeping both on failure). `/status` reports
  the dead-letter count.
- **Verification:** `tests/test_input_recovery.py::DeadLetterTests`
  (counter persists, backoff, then dead letter; write failure means no
  ack; replay handles once with dedup; replay dedups when the request
  already exists; `write_state` merges offset and failures).
- **Remaining:** replay is an operator action (no CLI wrapper yet — call
  the function, see RECOVERY_GUIDE); the dead letter holds only the
  minimal payload, so replay fidelity is limited to what was stored.

## F. Supervisor / wedged-daemon recovery — High

- **Root cause:** restart-on-exit cannot recover a *hung* process; the
  hook could not reliably tell "daemon dead" from "daemon wedged", nor
  verify that a pid still belonged to this daemon before killing it
  (PID-reuse risk); a single heartbeat let one live thread mask a wedged
  one.
- **Reproduction:** wedge one daemon thread (e.g. block delivery) while
  the poller keeps beating: nothing restarted it; or reuse a dead
  daemon's pid for an unrelated process and watch a naive kill hit it.
- **Impact:** silent permanent outage, or killing an innocent process.
- **Fix:** the daemon writes its own pid + start time to
  `daemon.instance.lock` (JSON identity record) and `daemon.pid`;
  per-thread heartbeats (poller/delivery/sweeper) in `status.json`, stale
  if **any** thread is past its threshold. With `--daemon-managed`
  (systemd/Task Scheduler owns the daemon) the keepalive really kills a
  verified wedged daemon so the supervisor restarts it: identity is
  verified (Linux: Python interpreter + script argv + process start time;
  Windows: creation time) and re-checked immediately before the kill; a
  reused pid never verifies; the lock probe never writes. systemd unit is
  `Type=notify` with watchdog (`WatchdogSec=420`, pinged only while all
  heartbeats are fresh), `StartLimitBurst`, and
  `RestartPreventExitStatus=78`; external queue/attachment paths get
  `ReadWritePaths`; unit/install paths are escaped (spaces/`%`/`$`).
  Task Scheduler: Interactive-logon limitation documented, real-Python
  (Microsoft Store stub) rejection, keepalive log rotation, folder ACL
  hardening + verify via icacls (see J). Keepalive exits nonzero with an
  `error` field when the managed daemon is down or unverifiable.
- **Verification:** `tests/test_supervisor_updates.py`
  (`InstanceLockTests`, `HookSupervisorTests`, `ScriptStaticTests`:
  pid/start record, argv identity rejects an editor, lock probe never
  writes, one stale thread = stale, managed stale daemon actually killed,
  managed fresh daemon left alone, keepalive managed-not-running is an
  error, systemd unit contents, Windows script hardening contents,
  `install.sh --render-units` escaping + external-queue `ReadWritePaths`);
  locally also `bash -n` and `systemd-analyze verify` on rendered units.
- **Remaining:** **real systemd** (user manager, `Type=notify` watchdog
  restart, `StartLimitBurst` behaviour) NOT TESTED; **real Windows Task
  Scheduler** (registration, Interactive logon, icacls, Store-stub
  rejection, keepalive kill + task restart) NOT TESTED — PowerShell is
  parse-checked in CI only, and CI's `windows-latest` is not a real
  Windows 10 desktop. Task Scheduler runs only while the user is logged
  on (Interactive logon); that limitation is accepted and documented, not
  fixed.

## G. Cancellation mid-delivery — High

- **Root cause:** `/cancel` (and draft Stop) deleted files but delivery
  did not re-check cancellation between send units, and tombstones could
  be evicted young under a count cap; a corrupt `cancelled.json` was
  treated as "nothing cancelled".
- **Reproduction:** `/cancel` while a multi-chunk reply is sending: later
  chunks still arrived. Corrupt `cancelled.json`: cancelled replies were
  delivered anyway.
- **Impact:** messages delivered after an explicit stop — the exact
  failure `/cancel` exists to prevent.
- **Fix:** cancellation is checked before **every** send unit (text chunk,
  Rich-fallback piece, attachment, action); tombstones are written
  **before** any file is deleted, are never evicted younger than **24 h**
  (the 500 cap yields temporarily), and a corrupt `cancelled.json` fails
  closed: it is quarantined, a `cancelled.json.corrupt_marker` is left,
  and all delivery/claiming stops until the operator inspects it and
  removes the marker.
- **Verification:** `tests/test_output_security.py::CancelMidDeliveryTests`
  (cancel between chunks, before first chunk, between fallback pieces,
  before action API call, outbound cancelled before text, tombstone
  before deleting for both `/cancel` and stopped-generation, eviction
  only over 24 h, corrupt cancelled fails closed) and
  `WakeProtocolTests::test_corrupt_cancelled_claims_nothing`.
- **Remaining:** a send already accepted by Telegram before the cancel
  lands cannot be recalled; cancellation is best-effort at unit
  granularity, not retroactive.

## H. Delivery error classification — High

- **Root cause:** all delivery failures shared one small retry cap and one
  path: ambiguous outcomes (timeout/reset after Telegram may have
  accepted the send) were auto-retried into duplicates; permanent errors
  burned retries; transient outages (5xx, DNS/refused) exhausted the cap
  and parked deliverable replies; `429` counted toward the generic cap;
  Rich-fallback progress was not persisted, so a retry re-attempted Rich
  (or resent fallback pieces); forged/mistyped `_delivery` state in a
  reply file could skip delivery entirely.
- **Reproduction:** mock a timeout after a successful send → duplicate on
  retry; mock a 30-minute outage → reply parked undelivered; hand-write
  `_delivery` claiming all parts sent → nothing delivered, no error.
- **Impact:** duplicates, lost replies, silent non-delivery.
- **Fix:** failures are classified — **ambiguous** parks at once with that
  reason (never auto-retried); permanent `400/401/403/404` park
  immediately; `429` honours `retry_after` outside the generic cap;
  transient `5xx` and pre-send network failures retry with backoff+jitter
  up to `delivery_transient_max_attempts` (default **60**) /
  `delivery_transient_max_seconds` (default **86400**, 24 h). Per-part
  progress (chunks, each Rich-fallback piece, attachments, actions) is
  persisted and bound to a content hash (`_delivery` hash), so
  forged/stale/mistyped state cannot skip delivery and a fallback retry
  resumes the fallback, not Rich. Fallback and reply-to-removal happen
  only on a definite `400`. Outbound `rich_html`/`rich_blocks`/`file_id`
  work; empty payloads park; a missing attachment short-retries then
  parks. If persisting progress fails, in-memory state prevents a hot
  loop. Delivery runs on its own thread (a long upload cannot block the
  inline sweep or heartbeat) but stays **sequential** to preserve order.
- **Verification:** `tests/test_output_security.py`
  (`DeliveryClassificationTests`, `RealApiClassificationTests`,
  `ExtraOutputTests`: garbage-response normalisation, ambiguous parks,
  permanent parks, 429 outside cap, transient long budget + exhaustion,
  fallback only on definite 400, fallback progress resume, forged/mistyped
  `_delivery`, persist-failure no hot loop, outbound rich/file_id/empty,
  missing attachment, delivery thread does not block inline sweep,
  timeout=ambiguous vs DNS=transient, 500-garbage ambiguous vs 400
  definite).
- **Remaining:** sequential delivery means **a long upload still delays
  later replies** (accepted trade-off for ordering; Deferred, see
  BUG_LEDGER). Ambiguous parks need operator judgement before any manual
  resend (RECOVERY_GUIDE); without that intervention the reply may remain
  undelivered, so at-least-once is not guaranteed.

## I. Attachment confinement — Critical

- **Root cause:** path validation and file opening were separate steps
  (TOCTOU): a symlink/FIFO swapped in after validation, a hardlink
  aliasing `config.json` into the outbox, or Windows path tricks (ADS
  `file:stream`, trailing dot/space, reserved device names, case folding)
  could smuggle bridge files out as attachments.
- **Reproduction:** validate `outbox/x.jpg`, swap it for a symlink to
  `config.json` (or a hardlink to it, or a FIFO) before the send: the
  token file is uploaded to an allowlisted chat.
- **Impact:** bot-token / config / history exfiltration by anyone who can
  write to the queue (including a prompt-injected worker).
- **Fix:** attachments are identity-checked on the **opened fd**
  (`O_NOFOLLOW|O_NONBLOCK` on POSIX, final-path and reparse checks on
  Windows), so a post-validation swap does not help; symlink/FIFO/
  hardlink tricks are refused (hardlinks only with
  `allow_hardlinked_attachments`, and hardlinks to bridge files always
  refused); the denylist is expanded (config, `.env*`, logs, key material,
  `daemon.py`, drafts/history/state/thinking/cancelled, locks, heartbeat,
  `status.json`, `cancelled.json.corrupt_marker`, anything under the
  queue; case-insensitive); ADS/trailing-dot/space/reserved names are
  rejected on every platform; relative paths resolve against the
  attachment root; caption `parse_mode` is validated; button URLs reject
  userinfo/control characters and non-https schemes.
- **Verification:** `tests/test_output_security.py::AttachmentSecurityTests`
  (relative path, expanded denylist, Windows path forms, hardlink to
  config, generic hardlink opt-in, FIFO without blocking, symlink swap,
  FIFO swap, caption parse mode) plus attachment tests in
  `tests/test_bridge.py`.
- **Remaining:** anything deliberately placed in `outbox/` is sendable to
  allowlisted chats by queue writers — confinement bounds the blast
  radius, it does not make `outbox/` safe for secrets. Windows final-path
  checks are exercised via fakes/CI parse, not on a real Windows machine
  (NOT TESTED there).

## J. Filesystem permissions / ACL — High

- **Root cause:** queue/bridge folders could be world-readable (plaintext
  queue, history, media, possibly the token in `config.json`); on Windows
  `chmod` is not an ACL, so a POSIX-style fix silently did nothing; a
  systemd env file with a wide mode exposed the token.
- **Reproduction:** default umask install on a multi-user machine: another
  local user reads `queue/` and `config.json`.
- **Impact:** plaintext conversation + token disclosure to other local
  users.
- **Fix:** POSIX bridge/queue/outbox folders kept at `0700`, state/status
  files `0600`; `scripts/windows/install-task.ps1` restricts the bridge
  folder ACL to the current user + SYSTEM via icacls (inheritance
  removed) and verifies it afterwards (`-SkipAclHardening` opts out);
  `scripts/linux/install.sh` refuses a token env file wider than mode
  `0600` unless `--allow-insecure-env`. The Windows token limitation is
  documented: a user env var is plaintext in `HKCU\Environment`, and
  **DPAPI/Credential Manager reading is not implemented** (see Deferred).
- **Verification:** `tests/test_output_security.py::RetentionPrivacyTests`
  (`0700` queue/outbox), `StatusFileTests` (`status.json` 0600),
  `ScriptStaticTests` (Windows script hardening contents, install.sh env
  mode/rendering).
- **Remaining:** **DPAPI is Deferred — not implemented.** Real icacls ACL
  behaviour on Windows 10/11 NOT TESTED. A same-user process or
  root/Administrator can still read everything; that is the stated threat
  boundary, not a bug this audit claims to fix.

## K. History concurrency — Medium

- **Root cause:** concurrent `history.jsonl` appends/rotation could
  interleave or lose lines, and one non-dict line could empty the tail
  read (history silently disappearing from requests).
- **Reproduction:** parallel workers finishing together + rotation: torn
  or lost history lines; a single malformed line → empty history.
- **Impact:** lost context, corrupt history file growth.
- **Fix:** history appends/rotation are serialised under a lock; rotation
  uses replace and keeps the newest entries; tail reads skip non-dict
  lines instead of emptying; cleanup skips non-dict lines; exact
  chat+thread matching is preserved (main conversation never receives
  topic history, chat-less updates get none).
- **Verification:** `tests/test_input_recovery.py::HistoryTests`
  (non-dict line, concurrent adds all land as valid lines, rotation keeps
  newest, cleanup skips non-dict) and history tests in
  `tests/test_bridge.py`.
- **Remaining:** history is still plaintext at rest (see R/SECURITY.md).

## L. Atomic write durability / corrupt JSON — High

- **Root cause:** atomic rename without fsync of the containing directory
  can lose the rename itself on power loss; corrupt JSON state files were
  silently replaced with defaults (destroying the evidence and, for
  cancelled/state, the safety property); tmp-name collisions could delete
  a stranger's file; a failed write could leak tmp files or clobber the
  original.
- **Reproduction:** power-cut after a state write → state reverts;
  corrupt `thinking.json`/`drafts.json`/`cancelled.json` → silently reset.
- **Impact:** offset/tombstone loss (duplicates or post-cancel delivery),
  destroyed forensic evidence.
- **Fix:** `atomic_write` fsyncs the file and the **directory** (POSIX;
  skipped where unsupported, e.g. Windows); `load_json_status` returns a
  three-state result (missing/ok/corrupt) so callers decide explicitly;
  corrupt critical files are quarantined to `<name>.corrupt-<ts>` before
  any rewrite, never deleted; tmp-name collision retries without deleting
  the stranger's file; a failed write leaks no tmp and keeps the original.
- **Verification:** `tests/test_input_recovery.py::AtomicWriteTests`
  (three-state load, directory fsync, POSIX/Windows fsync behaviour,
  failed write keeps original, tmp collision, corrupt critical files
  quarantined before rewrite).
- **Remaining:** directory fsync is unavailable/meaningless on some
  filesystems and on Windows; durability there rests on the OS.

## M. Callback queries — Medium

- **Root cause:** inline-mode callbacks had no reply path (the worker's
  answer went nowhere or to the wrong place); game callbacks were queued
  as work; inaccessible messages were dropped; duplicate taps queued
  duplicate work.
- **Reproduction:** press a button on an inline-mode message: no edit
  happened. Press a game button: a worker was woken for nothing.
- **Impact:** broken inline UX, wasted worker runs, duplicate answers.
- **Fix:** inline-mode callback replies edit the inline message
  (`editMessageText` by `inline_message_id`, plus an explicit edit
  action); game callbacks are answered with the configured `game_url`
  (`answerCallbackQuery` url) and never queued — empty `game_url` answers
  "not configured"; inaccessible messages queue against their chat;
  duplicate identical taps are suppressed while the first request is
  pending (acked, not re-queued; pagination still works after the reply);
  a callback with no reply path is acked, not queued; stranger callbacks
  are never queued.
- **Verification:** `tests/test_supervisor_updates.py::CallbackTests`
  (inline callback queue + edit delivery, inline edit action,
  inaccessible message, game url / not-configured, duplicate-tap
  suppression, no-reply-path acked, stranger not queued).
- **Remaining:** live inline/game callback behaviour against real
  Telegram NOT TESTED (mocked only).

## N. Widget queries — Medium (deliberately unsupported)

- **Root cause:** `widget_query`/`shared_widget_query` were neither
  properly supported nor explicitly excluded, risking unanswered widgets
  if Telegram sent them.
- **Reproduction:** enable a widget for the bot: queries arrive, nothing
  answers within `answerWidgetQuery`'s ~15 s deadline.
- **Impact:** broken widget UX; misleading "supported" impression.
- **Fix (by decision, not implementation):** Widget is **deliberately
  disabled/unsupported** — never requested in `allowed_updates`; if one
  arrives anyway (stale Telegram-side setting) it is logged and dropped,
  never queued or answered. Rationale: the ~15 s deadline plus `sign_data`
  do not fit the file-queue + worker model. Documented in README,
  README.fa, ARCHITECTURE and SECURITY.
- **Verification:** `UpdatePolicyTests::test_widget_update_never_queued_or_answered`
  and the policy-table test (widget kinds `allowed: False`).
- **Remaining:** Deferred by design. Supporting Widget would need a
  synchronous fast path outside the queue model; not planned in 1.1.0.

## O. Chunking, caps, draft registration — Medium

- **Root cause:** oversized markdown table rows could exceed Telegram
  limits unsplit; blank lines were lost in chunking; buttons+Rich
  combinations failed obscurely; button/Rich/action counts and caption
  length (UTF-16 units) were uncapped; plain-text fallback dropped link
  targets; a draft was registered only after the API call, so a crash or
  Stop in between orphaned it.
- **Reproduction:** reply with a >limit table row / many buttons / long
  caption: Telegram rejects, delivery parks or truncates silently.
- **Impact:** lost or mangled replies, orphaned drafts.
- **Fix:** table-aware chunking keeps fenced blocks/tables intact where
  possible and splits oversized rows within the limit; blank lines are
  preserved; buttons+Rich is an explicit error; button/Rich/action caps
  park oversized payloads with a reason; captions truncate by UTF-16
  units; plain fallback preserves link hrefs; drafts are **registered
  before** the API call with a unique id (composite `chat_id:draft_id`
  mapping, cleaned up on completion/cancel/failure, expiry-pruned), and a
  draft failure clears the pre-registration.
- **Verification:** `tests/test_output_security.py::RichOutputTests` +
  `ExtraOutputTests` (oversized table row, blank lines, buttons+Rich
  error, caps park, UTF-16 caption, href preserved, draft registered
  before API + unique id, draft failure clears pre-registration) and
  chunk/Rich/draft tests in `tests/test_bridge.py`.
- **Remaining:** real Rich rendering/draft streaming in a Telegram client
  NOT TESTED.

## P. Update-type policy — Medium

- **Root cause:** update kinds were handled ad hoc; `allowed_updates`
  could drift from what the handler actually supported; several kinds
  (reactions, poll answers, chat-member, join requests, business) queued
  with wrong ids, wrong reply paths, or a spurious "thinking" indicator.
- **Reproduction:** send a reaction / poll answer / join request: wrong
  `message_id`, reply to the wrong chat, missing `query_id`, or a
  thinking message in a chat that should never get one.
- **Impact:** misrouted replies, unanswerable join requests, noise.
- **Fix:** one policy table (`daemon.UPDATE_POLICY`) covers all **29**
  official update kinds (queue / config / notify / internal /
  unsupported); `allowed_updates` is derived from it — **16 kinds** are
  requested, 13 unsupported kinds are never requested and are logged and
  dropped if they arrive. Reaction payloads carry the correct
  `message_id` and `actor_chat` for anonymous reactions; poll answers
  reply to the voter's private chat (or `voter_chat`); chat-member
  carries old/new status; join requests preserve `query_id`/`user_chat_id`
  and are answered with `approve_join`/`decline_join` actions; business
  replies carry `business_connection_id`; notify kinds only log +
  `status.json` `last_event`, never queue; "thinking" is posted only for
  conversational kinds. Unknown kinds are logged and dropped.
- **Verification:** `tests/test_supervisor_updates.py`
  (`UpdatePolicyTests`: table covers 29 kinds and drives `allowed_updates`,
  a synthetic update of every kind follows its policy, unknown kind
  dropped; `GenericKindTests`: reaction, poll answer, chat-member, join
  approve, business reply, notify never queues).
- **Remaining:** live behaviour of the new kinds (join approve, business
  reply, reaction) NOT TESTED against real Telegram.

## Q. Queue protocol versioning / parse safety — Medium

- **Root cause:** queue files had no protocol version, so a newer worker's
  reply could be silently misread by an older daemon; a half-written
  reply file could be parsed (and parked) mid-write; an oversized reply
  was parsed unbounded; a reply could redirect itself to another chat;
  malformed inline-result/poll/entity schemas reached the API.
- **Reproduction:** drop a reply with a future field meaning / write it
  non-atomically / make it huge / set a foreign `chat_id`.
- **Impact:** silent misdelivery, poisoned queue, memory abuse, chat
  redirection.
- **Fix:** requests and wake payloads carry `protocol_version: 1`; a
  reply/outbound with a higher version parks (missing = legacy v1);
  unknown top-level fields warn but still deliver; a half-written file
  gets a grace period before parking; a reply byte cap parks oversized
  files **unparsed**; a reply is bound to its request's chat; a request
  with a newer protocol is not claimed; inline-result/poll/entity schemas
  are validated before the API call.
- **Verification:** `tests/test_output_security.py::ProtocolTests` +
  `WakeProtocolTests` (protocol version in request/wake, newer reply
  parks, unknown field warns, half-written grace then park, oversized
  parked unparsed, chat binding, schema validation, newer request not
  claimed).
- **Remaining:** protocol v2 does not exist; the version gate is
  forward-protection only.

## R. Privacy: scrubbing, retention, media deletion — High

- **Root cause:** token-shaped strings and JSON secrets could reach logs,
  queue files and history; history truncation happened before scrubbing
  (a secret could survive the cut); `history_limit: 0` still stored;
  undated history/draft entries never expired; downloaded media lingered
  until the retention TTL even after delivery/cancel; optional request
  fields were stored as null placeholders (extra plaintext surface);
  there is **no queue TTL** — see Remaining.
- **Reproduction:** paste a token-shaped string in a message: it landed in
  `history.jsonl`/logs. Deliver a photo reply: the downloaded media stayed
  on disk for `media_retention_days`.
- **Impact:** secret/plaintext exposure at rest beyond need.
- **Fix:** broader secret scrubbing (bare token shape and JSON secret
  fields) applied to logs, queue files, dead letters and status;
  history is scrubbed **before** truncation; `history_limit: 0` or
  `history_char_cap: 0` stores nothing; undated history/draft entries
  expire instead of living forever; downloaded media is **deleted on
  delivery and on cancel** (retention TTL is only a backstop); optional
  payload fields are stored only when actually sent, never as nulls;
  `store_raw_updates: false` (default) stores only the minimal per-kind
  payload. Retention `0` truly disables pruning per class (fixed earlier
  in this release line).
- **Verification:** `tests/test_output_security.py::RetentionPrivacyTests`
  (scrub bare token + JSON secrets, scrub before truncate, zero
  limit/cap stores nothing, undated entries expire, media deleted on
  delivery and cancel, `0700` folders, optional fields minimised) and
  retention/raw-update tests in `tests/test_bridge.py`.
- **Remaining:** **queue TTL is Deferred — not implemented.** The chosen
  design instead: media deletion on delivery/cancel + undated-entry
  expiry + age retention per class. A request that is never claimed still
  waits indefinitely (by design: work must not silently expire); the
  operator clears it via `/cancel` or manually. Plaintext at rest remains
  the documented model (SECURITY.md).

## S. `status.json` observability — Medium

- **Root cause:** health was a single heartbeat timestamp: no per-thread
  state, no queue counters, no last-error, and `/status` could report a
  wedged daemon as healthy.
- **Reproduction:** wedge the delivery thread: heartbeat (poller) stayed
  fresh, `/status` said fine while replies piled up.
- **Impact:** undetectable partial outages; blind operation.
- **Fix:** `status.json` is written atomically (0600, no secrets) with
  per-thread heartbeats, last poll ok/error, queue counters (requests,
  claims, replies/outbound/media pending, retrying, failed/dead-letter),
  oldest request, pid/uptime/version/offset; stale = any thread past
  threshold; `/status` reads the same file and reports stale as stale,
  healthy vs stale distinctly.
- **Verification:** `tests/test_supervisor_updates.py::StatusFileTests`
  (fields, no secret, 0600, one stale thread makes status stale, `/status`
  healthy from `status.json`) and status tests in `tests/test_bridge.py`.
- **Remaining:** `status.json` is a snapshot, not a metrics pipeline; no
  alerting is built in.

## T. Poller resilience — High

- **Root cause:** `getUpdates` `429` was not honoured in full (retrying
  inside `retry_after` invites longer bans); network/5xx failures backed
  off weakly; a revoked token looped forever; media downloads had no
  overall deadline (slow-drip could pin a worker) and an unbounded queue.
- **Reproduction:** revoke the token: daemon spun logging 401s forever.
  Drip-feed a media download: thread pinned indefinitely.
- **Impact:** Telegram rate-limit escalation, silent dead bot, resource
  exhaustion.
- **Fix:** `429` honours `retry_after` **in full** (sleeping in
  heartbeat-sized chunks so health stays visible); network/5xx backoff is
  exponential with jitter (2,4,8,… capped 300 s, +≤25% jitter); **5
  consecutive 401/404s exit 78** with a fatal error in `status.json`
  (supervisors are told not to restart-loop: systemd
  `RestartPreventExitStatus=78`, `run-daemon.ps1` maps 78 to success);
  success resets the streaks and records poll-ok. Media downloads have an
  overall **180 s deadline** and run on a bounded pool (3 workers, 64
  waiting; overflow stays `media_pending` on disk for the sweeper).
- **Verification:** `tests/test_supervisor_updates.py::PollerTests` +
  `MediaAndIdleTests` (429 full `retry_after`, exponential backoff,
  revoked token exits after repeated auth failure, success resets
  streaks, download deadline stops slow-drip, media queue bounded).
- **Remaining:** real Telegram 429/401 behaviour NOT TESTED live; exit-78
  handling under a real supervisor NOT TESTED (see F).

## U. Idle cost — Low

- **Root cause:** idle paths scanned/parsed/opened per tick: the inline
  deadline sweep globbed and parsed every queued request, the delivery
  pass parsed every backing-off reply every 500 ms, `history_tail` read
  and parsed the whole history file, and `log()` opened/chmodded/statted
  per line.
- **Reproduction:** 500 queued requests, none inline: ~11 ms per sweep
  call, forever, doing nothing.
- **Impact:** constant CPU/IO on an idle bridge (battery, shared hosts);
  zero agent tokens were already guaranteed — this was machine cost.
- **Fix:** inline sweep short-circuits on an empty hint set; delivery
  pass stat-skips backing-off files via a next-try cache; history tail
  reads a tail window; log uses a cached handle with rotation checked at
  most every 100 writes/60 s (standard size-based rotation); bounded
  media pool (T).
- **Verification (measured locally, Linux, Python 3.12, mock API — see
  TEST_REPORT.md for the table):** inline sweep 11.085 → **0.000 ms/call**
  (500 queued, none inline); `history_tail(4)` on a 20,000-line/3.15 MB
  history 37.695 → **1.412 ms/call**; delivery pass with 200 backing-off
  replies **1.500 ms/pass** (stat-only); `status.json` write with 200
  replies queued 4.983 ms/call (~every 5 s); `log()` **0.009 ms/line**.
  Tests: `MediaAndIdleTests` (inline-sweep idle does not parse, delivery
  next-try skip, history tail, log rotation).
- **Remaining:** numbers are local measurements on one machine, not a
  performance guarantee; Windows idle cost NOT TESTED.

---

## Deferred / accepted limitations (explicit)

1. **DPAPI / Windows Credential Manager token storage: not implemented.**
   Token lives in `TELEGRAM_BOT_TOKEN` (plaintext in `HKCU\Environment`
   on Windows) or `config.json` (plaintext, ACL-restricted). Documented in
   SECURITY.md/INSTALL.md.
2. **Queue TTL: not implemented.** Chosen instead: media deletion on
   delivery/cancel, undated-entry expiry, per-class age retention.
   Unclaimed requests wait until claimed or cancelled.
3. **Sequential delivery:** a long upload delays later replies (order
   preservation trade-off). The delivery thread no longer blocks the
   poller/sweeper/heartbeat, but replies behind a big upload wait.
4. **Widget queries: deliberately unsupported** (N).
5. **NOT TESTED:** live Telegram end-to-end (real bot, media, Rich,
   drafts, inline, join/business paths); real Windows 10/11 execution;
   real Task Scheduler; real systemd user manager/watchdog restart;
   macOS execution from this environment. CI evidence and its limits are
   in [TEST_REPORT.md](TEST_REPORT.md).
6. **Neither exactly-once nor at-least-once delivery is claimed**
   anywhere; durable transient retry, best-effort dedupe, and parking
   ambiguous outcomes for operator review are the contract.

## Evidence index

- 278 tests green: `tests/test_bridge.py` (120, baseline) +
  `tests/test_input_recovery.py` (49, input/recovery) +
  `tests/test_output_security.py` (65, output/security) +
  `tests/test_supervisor_updates.py` (44, supervisor/update/status).
- `tests/test_offline.py`: **ALL PASS** (38 checks).
- Baseline CI #9 on GitHub commit `67c5d6b`: Success, 4 jobs
  (ubuntu/windows × Python 3.11/3.12), 56 s — historical baseline evidence
  only; it predates the A–U fixes.
- Final code CI run #22 on commit `41279a6` and documentation CI run #23
  on commit `456186a`: both Success, all 9 jobs
  (ubuntu/windows/macos × Python 3.11/3.12/3.13) — see
  [TEST_REPORT.md](TEST_REPORT.md), "Final CI".
- Per-bug status, tests and residual risk: [BUG_LEDGER.md](BUG_LEDGER.md).
- Operator recovery procedures: [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md).
