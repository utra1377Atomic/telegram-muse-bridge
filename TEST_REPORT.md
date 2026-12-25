# Test Report

Date: 2026-12-25 (Asia/Tehran). Environment: Linux, Python 3.12. No network
calls to Telegram and no real bot token were used for the local suites.

## Executed

| Suite | Command | Result |
|---|---|---|
| Unit + integration (mock Telegram API) | `python3 -m unittest discover -s tests` | **278 tests, OK** (120 baseline + 49 input/recovery + 65 output/security + 44 supervisor/update/status; includes 6 CI-failure regressions) |
| Offline regression script | `python3 tests/test_offline.py` | **ALL PASS** (38 checks) |
| Byte-compile | `python3 -m py_compile daemon.py hooks/queue_wake.py hooks/keepalive.py tests/test_bridge.py` | OK |
| GitHub Actions CI (baseline) | [CI run #9, commit 67c5d6b](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51690913396) | **Success — all 4 jobs passed, 56 s** |

That baseline run corresponds to local commit `e39d15f` (GitHub
`67c5d6b`) and **predates** the A–U audit fixes in the working tree; it
is evidence for the baseline, not for the final tree (see "Final CI"
below). CI jobs in that run, all successful:

- `test (ubuntu-latest, Python 3.11)`
- `test (ubuntu-latest, Python 3.12)`
- `test (windows-latest, Python 3.11)`
- `test (windows-latest, Python 3.12)`

Test categories at audit close (278 total, all mocked, no network, no
real bot token):

| File | Tests | Covers |
|---|---|---|
| `tests/test_bridge.py` | 120 | Baseline: chunking/Rich, config, allowlist, attachments, cancel, retry/poison, history, albums, drafts, status, inline/edited, outbound, claim/hook, retention, Win32 `ctypes` signatures (fake kernel32) |
| `tests/test_input_recovery.py` | 49 | A–E/K/L: media + album recovery, dedup, corrupt state, dead letter + replay, history locking, atomic-write durability/quarantine |
| `tests/test_output_security.py` | 65 | G/H/I/O/Q/R: cancel mid-delivery, delivery classification, attachment TOCTOU/hardlink/ADS, Rich caps/chunking, protocol versioning, scrubbing/retention/privacy |
| `tests/test_supervisor_updates.py` | 44 | F/J/M/N/P/S/T/U: update policy (29 kinds), callbacks, status.json, poller 429/backoff/token, idle cost, instance lock, supervisor kill, script/unit/CI static checks |
| `tests/test_offline.py` | 38 checks | Offline regression script — **ALL PASS** |

**Windows CI limitation.** The `windows-latest` CI jobs run the mocked
suites and **parse-check** the PowerShell scripts
(`[scriptblock]::Create(...)`); Win32 behaviour is exercised through a
fake kernel32 / static assertions. That is **not** a real Task Scheduler
registration, not Interactive-logon behaviour, not an icacls ACL run,
and not a real Windows 10 (22H2) desktop. Those remain NOT TESTED (see
below).

Coverage includes: text chunking (UTF-16, fences, tables), Rich detection
and official-schema Rich buttons (`type="callback_data" data=...`,
`type="url" url=...`, `type="copy_text" text=...`), Rich HTML/blocks
plain-text fallback extraction, config validation, allowlist (in/out),
outbox confinement, symlink/path-traversal blocking, cancel tombstones and
late-reply suppression, 429 `retry_after` backoff state, poison-reply
isolation, exact chat/thread history isolation (main conversation vs
topics, chat-less updates get no history), retention pruning with
`0` = disabled for media/failed/history, album aggregation into one
request, Rich draft payload with `can_stop`, draft-mapping lifecycle
(composite chat+draft key, cleanup on completion/cancel/failure, expiry
pruning), stopped-generation cancel, full `/status`, inline
echo/queue/disabled with a real queue-mode deadline (fallback on timeout,
late reply discarded, API-failure retry then park in `failed/`),
`store_raw_updates` minimal-payload storage, edited ignore/queue, outbound
delivery, hook idle `{"wake": false}`, atomic claim, expired-lease
reclaim, keepalive without claiming, two-worker claim limits, and Win32
`ctypes` signature declarations (`restype`/`argtypes`) verified with a
fake kernel32.

## Final CI

- Final code CI run: [CI run #22, commit 41279a6](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51721809444)
  — **Success, all 9 jobs passed** (ubuntu/windows/macos × Python
  3.11/3.12/3.13), 6 m 42 s.
- Final code commit: `41279a6719563498a9deaf0bfa5ee03121568cf0`
  (web-upload commits; local equivalent `b14a1f8`).
- The first final-tree CI (run #15) failed all 9 jobs and run #19
  failed Windows 3.11/3.12; root causes (shell exec bit lost on web
  upload, Windows sharing violations on replace/read, macOS zombie
  reaping) were fixed with regression tests before run #22 went green.
- Documentation CI run: [CI run #23, commit 456186a](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51727594477)
  — **Success, all 9 jobs passed** (ubuntu/windows/macos × Python
  3.11/3.12/3.13).
- Do not cite the baseline CI #9 above as final-tree evidence.

## NOT TESTED (explicit)

- **Real Windows 10 execution on a user machine** — NOT TESTED here;
  Windows code paths (`msvcrt` locking, Task Scheduler scripts, Win32
  process handling) run in GitHub CI on `windows-latest` (see the CI run
  above), which is not the same as a real Windows 10 desktop.
- **Live Telegram end-to-end** (real bot, real messages/media/Rich/draft,
  real inline answers) — NOT TESTED; all Telegram calls were mocked.
- Neither exactly-once nor at-least-once delivery is claimed: Telegram has
  no idempotency keys, so a crash between API success and local progress
  write can duplicate one chunk/file/action, while an ambiguous outcome is
  parked for operator review instead of being resent and may never be
  delivered without intervention.

## Supervisor/update/status audit measurements (2026-12-25, Linux, Python 3.12)

Idle-cost measurements after the U fixes (local, mock API, temp bridge):

| Path | Before | After |
|---|---|---|
| `sweep_inline_deadlines()` with 500 queued requests, none inline | 11.085 ms/call (glob+parse all) | **0.000 ms/call** (hint set empty, no scan) |
| `history_tail(4)` on a 20,000-line / 3.15 MB history | 37.695 ms/call (read+parse whole file) | **1.412 ms/call** (tail window) |
| Delivery pass, 200 replies backing off (`next_try` future) | parse every file every 500 ms | **1.500 ms/pass** (stat-only skip via next-try cache) |
| `status.json` atomic write with 200 replies queued | n/a (new) | 4.983 ms/call (~every 5 s) |
| `log()` per line | open+chmod+stat per line | **0.009 ms/line** (cached handle, rotation check ≤ every 100 writes/60 s) |

New coverage (`tests/test_supervisor_updates.py`, 43 tests): 29-kind
update policy table vs `allowed_updates`, synthetic update per kind,
widget never queued/answered, inline callback queue + edit delivery,
inaccessible message, game callback (url / not-configured), duplicate
tap suppression, reaction `actor_chat`, poll-answer private reply
path, chat-member old/new payload, join-request approve action,
business `business_connection_id` reply, notify kinds never queue,
`status.json` fields/no-secret/0600, one-stale-thread detection,
`/status` healthy vs stale, 429 full `retry_after`, exponential
backoff, revoked-token exit 78, media download deadline (slow-drip),
bounded media queue, inline-sweep idle, delivery next-try skip,
history tail, log rotation, instance-lock identity record, hook argv
identity (editor rejected), lock probe never writes, per-thread
health, managed stale daemon actually killed, managed fresh daemon
left alone, keepalive managed-not-running nonzero+error, systemd unit
contents, Windows script hardening contents, CI matrix/pinning,
Python 3.11 consistency, `install.sh --render-units` escaping with
spaces/`%`/`$` + external queue `ReadWritePaths`.

Locally verified additionally: `bash -n` on shell scripts,
`systemd-analyze verify` on rendered units (no bridge-unit errors),
byte-compile of daemon/hooks/tests.

## NOT TESTED (supervisor audit additions)

- **Real systemd** (user manager, `Type=notify` watchdog restart,
  `StartLimitBurst` behaviour) — NOT TESTED; units only rendered and
  `systemd-analyze verify`-checked locally, CI does the same.
- **Real Windows Task Scheduler** (task registration, Interactive
  logon behaviour, ACL hardening via icacls, Store-stub rejection,
  keepalive kill + task restart) — NOT TESTED on a real Windows
  10/11 machine; PowerShell scripts are parse-checked in CI only.
- **macOS** — `macos-latest` CI jobs (3.11/3.12/3.13) passed in final
  CI run #22; no real Mac desktop was tested and daemon identity
  verification there is weaker (no `/proc`).
- **Live Telegram** for the new update paths (inline callback edit,
  game answer, join approve, business reply) — mocked only.
