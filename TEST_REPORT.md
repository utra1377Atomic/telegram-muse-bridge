# Test Report

Date: 2026-12-25 (Asia/Tehran). Environment: Linux, Python 3.12. No network
calls to Telegram and no real bot token were used for the local suites.

## Executed

| Suite | Command | Result |
|---|---|---|
| Unit + integration (mock Telegram API) | `python3 -m unittest discover -s tests` | **120 tests, OK** |
| Offline regression script | `python3 tests/test_offline.py` | **ALL PASS** (38 checks) |
| Byte-compile | `python3 -m py_compile daemon.py hooks/queue_wake.py hooks/keepalive.py tests/test_bridge.py` | OK |
| GitHub Actions CI | [CI run #6, commit 663b488](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51688187018) | **Success — all 4 jobs passed** |

CI jobs in that run, all successful:

- `test (ubuntu-latest, Python 3.11)`
- `test (ubuntu-latest, Python 3.12)`
- `test (windows-latest, Python 3.11)`
- `test (windows-latest, Python 3.12)`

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

## NOT TESTED (explicit)

- **Real Windows 10 execution on a user machine** — NOT TESTED here;
  Windows code paths (`msvcrt` locking, Task Scheduler scripts, Win32
  process handling) run in GitHub CI on `windows-latest` (see the CI run
  above), which is not the same as a real Windows 10 desktop.
- **Live Telegram end-to-end** (real bot, real messages/media/Rich/draft,
  real inline answers) — NOT TESTED; all Telegram calls were mocked.
- Exactly-once delivery is not claimed: Telegram has no idempotency keys,
  so a crash between API success and local progress write can duplicate one
  chunk/file/action (at-least-once with per-part progress records).
