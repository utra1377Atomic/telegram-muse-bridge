# Test Report

Date: 2026-12-25 (Asia/Tehran). Environment: Linux, Python 3.12. No network
calls to Telegram and no real bot token were used.

## Executed

| Suite | Command | Result |
|---|---|---|
| Unit + integration (mock Telegram API) | `python3 -m unittest discover -s tests` | **95 tests, OK** |
| Offline regression script | `python3 tests/test_offline.py` | **ALL PASS** (38 checks) |
| Byte-compile | `python3 -m py_compile daemon.py hooks/queue_wake.py hooks/keepalive.py tests/test_bridge.py` | OK |

Coverage includes: text chunking (UTF-16, fences, tables), Rich detection
and buttons, config validation, allowlist (in/out), outbox confinement,
symlink/path-traversal blocking, cancel tombstones and late-reply
suppression, 429 `retry_after` backoff state, poison-reply isolation,
history chat/thread isolation + retention/total cap, album aggregation into
one request, Rich draft payload with `can_stop`, stopped-generation cancel,
full `/status`, inline echo/queue/disabled, edited ignore/queue, outbound
delivery, hook idle `{"wake": false}`, atomic claim, expired-lease reclaim,
keepalive without claiming, and two-worker claim limits.

## NOT TESTED (explicit)

- **Real Windows 10 execution** — NOT TESTED here; Windows code paths
  (`msvcrt` locking, Task Scheduler scripts) are covered by CI definition
  (windows-latest) but were not run on a real Windows machine in this
  environment.
- **Live Telegram end-to-end** (real bot, real messages/media/Rich/draft)
  — NOT TESTED; all Telegram calls were mocked.
- **CI run on GitHub** — NOT TESTED until the first push.
- Exactly-once delivery is not claimed: Telegram has no idempotency keys,
  so a crash between API success and local progress write can duplicate one
  chunk/file/action (at-least-once with per-part progress records).
