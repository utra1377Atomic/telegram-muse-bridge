> **Current PR-branch addendum (2026-12-26):** Durable Delivery Intent was added after the earlier CI evidence documented below. New module: `delivery_intent.py`; integration in `daemon.py`; regression tests: `tests/test_delivery_intent.py` (six tests). Coverage: PREPARED-before-send recovery, crash after possible Telegram acceptance before CONFIRMED, restart recovery of IN_FLIGHT to AMBIGUOUS, suppression of already-confirmed sends, safe retry of known pre-send transient failures, and fail-closed fingerprint mismatch. The current commit's Actions run must complete before these tests are called verified. The historical CI runs below do not include this change.

# Test Report

## Latest verified CI evidence — code state `1ccdbf3` (report-only updates may follow)

Verified code/config revision: `1ccdbf3d0205ed6a4c7354a5e2484f3db17e1fa3`
PR #1 remains Draft and unmerged. No live Worker or bot was changed.

Latest CI: [run 51835751495](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51835751495).
- Gitleaks full-history job: **success**. Gitleaks v8.24.2 scanned
  `--all`: **161 commits**, approximately **1.34 MB**, **0 findings**.
  Only allowlisted redacted metadata is uploaded:
  [redacted report artifact](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51835751495/artifacts/17868305413).
- Cross-platform matrix: **7/9 jobs successful** at last check:
  Ubuntu and Windows on Python 3.11/3.12/3.13, plus macOS Python 3.12.
  Each completed matrix job ran **394 unittest cases** (one skip).
  macOS Python 3.12 and 3.13 remain queued; therefore the full workflow
  is **not green yet** and must not be reported as complete.
- The Worker Node regression suite is invoked by the Python test wrapper.
  It covers HMAC/timestamp/nonce, replay, allowlists, file/query/join
  capabilities, update cursor placeholders, multipart streaming, rate
  limits and AI/TG secret separation.
- Durable Object state tests use a deterministic SQLite API stub. They
  do not replace a real Cloudflare Workers runtime/deployment test.

Not verified: live Telegram Test Bot E2E, deployed Worker/daemon parity,
actual Durable Object runtime behavior, Windows 10 desktop/Task
Scheduler acceptance, queue/history/media encryption at rest, crash
injection at Telegram send/receipt boundaries, and end-to-end Muse
prompt-injection abuse testing.

---

## Current production-hardening branch evidence

Branch: `feat/production-hardening-1.2.0`
Commit: `3bc2eb2d3ac2755787fb0b8251df0aeed3462e6e`
GitHub Actions [run #70](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51819544830): **success, 9/9 jobs** on Ubuntu, Windows and macOS × Python 3.11, 3.12 and 3.13.
Each matrix job ran **383 unittest cases**. Windows jobs reported 16 platform-specific skips; Ubuntu/macOS jobs reported one platform skip. The workflow's offline regression checks also reported `ALL PASS`.

New coverage in this hardening branch includes:
- queue capacity backpressure, no-offset-advance behavior and concurrent admission race;
- TTL expiry with claim leases, Muse's longer environment lease, claim creation race, active/queued media work, cancellation fencing and archive behavior;
- aggregate media-cache reservations, concurrency, retry-budget preservation, status reporting and orphan partial cleanup;
- album redelivery after a capacity rejection, typing API failure/backoff/liveness, and previous attachment/Worker/cancellation regressions.

**Scope:** CI uses mocked Telegram APIs and synthetic queue files. It does not prove a live Test Bot conversation, actual Muse worker wake, VM restart recovery, real Windows Task Scheduler/desktop behaviour or a deployed Cloudflare Worker matching the source tree. Those are separate release gates in `RELEASE_CHECKLIST.md`.

---
## Historical test records from earlier branches/RCs
## Release candidate CI evidence — v1.2.0-rc.1

GitHub Actions run [#51](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51812353918)
passed all **9/9** Ubuntu, Windows and macOS jobs on Python 3.11, 3.12
and 3.13 for commit `82ed2df899bc1921d4d96969391a02a0ca6953ea`.
Each matrix job ran **360 unittest cases**; Ubuntu/macOS representative
jobs reported one platform skip and Windows Python 3.11 reported 16
platform skips. `tests/test_offline.py` reported **ALL PASS** in the
checked jobs. Later RC commits (including conservative cap changes) are
not covered by run #51; see the latest Actions run before treating the
current branch head as green.

CI uses mocked Telegram APIs. It does not establish a live Telegram
conversation, real Muse worker wake, VM restart recovery, real Windows
Task Scheduler behaviour or a deployed Worker matching the source tree.
Those remain separate acceptance gates in `RELEASE_CHECKLIST.md`.

---
> **Branch `feat/fast-path-zero-cost`:** unittest total is now
> **339** (306 below + 33 new `tests/test_fast_path.py`: config
> backward compatibility incl. old-schema config validity,
> provider adapter with injected transport + real local HTTP
> server, eligibility matrix, claim race vs hook, fencing,
> fallback/cooldown, 429, timeout, cancel mid-call, daily quota
> cap/UTC reset/corrupt-state fail-closed, per-request context
> separation, manual `/fast`//`/muse` routing, default-off
> untouched behaviour, long-reply chunking via existing delivery),
> offline still 38 checks. Local run 2026-12-25: **339 OK**,
> offline **ALL PASS**. No test deleted or weakened.
>
> **Worker proxy addendum (2026-12-25):** +4
> `tests/test_worker_proxy.py` (source invariants + node simulation
> of `cloudflare-worker/worker.test.mjs`, 8 cases: auth, caps,
> validation, clean 502) → **343 OK** locally. Worker
> `telegram-bridge-ai` deployed with AI binding (no API token);
> live checks: `/health` 200, wrong secret 401, real Persian
> completion 200 in ~3.7 s via curl and ~2.7 s through the daemon's
> own `fast_path` adapter (explicit User-Agent required —
> workers.dev 403s the default Python-urllib agent). One measured
> request used ~41.9 Neurons, so the 10,000/day free allocation is
> roughly ~240 such requests/day (estimate from one sample).
> Live Telegram E2E through the fast path NOT TESTED yet (daemon
> config not switched).

Date: 2026-12-25 (Asia/Tehran). Environment: Linux, Python 3.12. No network
calls to Telegram and no real bot token were used for the local suites.

> **Branch `feat/muse-secure-vm-runtime`:** unittest total is now **306**
> (278 below + 16 `tests/test_muse_runtime.py` + 12 remediation `tests/test_remediation.py`), offline still 38
> checks. Branch CI history: run #29 passed all 6 Ubuntu/macOS jobs but
> failed all 3 Windows jobs: the 5 shell-execution tests in
> `test_muse_runtime.py` invoked `bash`, which on Windows is the WSL
> stub. Those scripts are Linux/Muse Secure VM only, so the 5 tests
> now skip explicitly on Windows (static contract checks still run
> there). Final branch [CI run #31, attempt 2](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51766640115) (workflow run id
> 51766640115, branch head `aab82e7`) **succeeded — all 9 jobs green**.
> On Windows,
> **13 of 306 tests skip** (8 pre-existing platform skips + these 5),
> so 292 execute. Main CI #24 passed all 9 jobs. Secure VM
> runtime-probe evidence and the four-level matrix are in
> [MUSE_TEST_MATRIX.md](MUSE_TEST_MATRIX.md); summary under "Muse
> runtime probe" below.

## Executed

| Suite | Command | Result |
|---|---|---|
| Unit + integration (mock Telegram API) | `python3 -m unittest discover -s tests` | **306 tests, OK** on this branch (120 baseline + 49 input/recovery + 65 output/security + 44 supervisor/update/status + 16 Muse runtime + 12 remediation; the 278 pre-branch tests include 6 CI-failure regressions) |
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

Test categories (306 total on this branch; 278 at audit close, all
mocked, no network, no real bot token):

| File | Tests | Covers |
|---|---|---|
| `tests/test_bridge.py` | 120 | Baseline: chunking/Rich, config, allowlist, attachments, cancel, retry/poison, history, albums, drafts, status, inline/edited, outbound, claim/hook, retention, Win32 `ctypes` signatures (fake kernel32) |
| `tests/test_input_recovery.py` | 49 | A–E/K/L: media + album recovery, dedup, corrupt state, dead letter + replay, history locking, atomic-write durability/quarantine |
| `tests/test_output_security.py` | 65 | G/H/I/O/Q/R: cancel mid-delivery, delivery classification, attachment TOCTOU/hardlink/ADS, Rich caps/chunking, protocol versioning, scrubbing/retention/privacy |
| `tests/test_supervisor_updates.py` | 44 | F/J/M/N/P/S/T/U: update policy (29 kinds), callbacks, status.json, poller 429/backoff/token, idle cost, instance lock, supervisor kill, script/unit/CI static checks |
| `tests/test_muse_runtime.py` | 16 | MUSE-REG-001…008: `--check`/dry-run zero side effects, token-free config info, adapter silent/wake mapping with fake hook runtime, outgoing scrubbing, attachment denylist variants, conservative defaults (`inline_mode` disabled), installer idempotence/no token print, static adapter/prompt/gitignore contract |
| `tests/test_remediation.py` | 11 | MUSE-REG-009…021: multipart scrub, config consistency, read-only dry-run snapshots, installer backup permissions, claim fencing, hook error wake, outbox denial, delivery ambiguity |
| `tests/test_offline.py` | 38 checks | Offline regression script — **ALL PASS** |

**Windows CI limitation.** On Windows 15 of the 306 tests skip (8 pre-existing platform skips + 5 shell-execution tests for the Linux/Muse-only scripts + 2 remediation shell tests, static checks still run); 291 execute. The
`windows-latest` CI jobs run the mocked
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

## Muse runtime probe (2026-12-25, Secure VM)

Actually observed in a Muse Secure VM, with a harmless test hook, a
temporary test queue and a fake token (hook removed and test data
deleted afterwards; no production bot touched):

- Test hook registered via the agent/chat path, starting **disabled**.
- `dry_run` succeeded and the hook could see the workspace.
- Adapter against the temporary queue in dry run: `silent`,
  `pending=1`, **no claim created**.
- Outbound network to `api.telegram.org`: invalid token returned HTTP
  404 (connection works; no valid-token call made).
- Detached process via `setsid` survived shell exit (PPID 1).
- Guest systemd `running` with minimal `default.target`; user
  manager/bus did not work; no system cron.

Official-doc facts relied on (`VERIFIED_OFFICIAL`, `~/docs`): inline
Bash hook script, `source "$HATCH_HOOK_RUNTIME"`, exactly one
`silent`/`wake`, `poll_interval_secs` ≥ 5, `script_timeout_secs` ≤ 600,
new hook disabled, dry run before enable and dry runs do not isolate
state, hooks without secrets/credentials, state in `~/hooks/state`, UI
registration undocumented (agent/chat path), home/workspace persistence,
"Your computer stays on. Jobs run whether the user's app is closed or
their phone is off" (`~/docs/chat/scheduling-and-watching.md:55-57`),
hook/cron polling not live, systemd suggested for always-on programs but
custom-program recovery after VM replacement not guaranteed (startup
path required), secrets never in hook/unit/env-file/log, Secure VM not
E2EE and possibly logged/reviewed by Meta, Confidential VM separate.

**NOT TESTED / BLOCKED for Muse:** real worker wake from the bridge
hook (only dry-run `silent` observed); live Telegram end-to-end
(BLOCKED — no independent test bot; never test on `@utra_muse_bot`);
PC-off operation in practice; logout; VM sleep/stop; 24/7 guarantee;
definite CPU/RAM quota; official secret injection into the daemon
(BLOCKED — token in `config.json` 0600/0700 is the accepted limitation);
real VM restart recovery. Final branch [CI run #31, attempt 2](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51766640115)
(head `aab82e7`) passed all 9 jobs; CI #22/#23 above are pre-branch
evidence and main CI #24 passed all 9 jobs. Full matrix:
[MUSE_TEST_MATRIX.md](MUSE_TEST_MATRIX.md).
