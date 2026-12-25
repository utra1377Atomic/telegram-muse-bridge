# Muse test matrix

Four evidence levels for 16 capabilities. `PASS` means actually observed
at that level; anything else is `NOT TESTED` or `BLOCKED`. In particular,
the **Actual Muse** column contains `PASS` only for what was really
exercised in a Secure VM on 2026-12-25 (harmless test hook, temporary
test queue, fake token; hook and test data removed afterwards; no
production bot — in particular not `@utra_muse_bot` — was touched).

Levels:

- **Static** — code/doc inspection and static contract tests.
- **Mock** — mocked unittest suites: **306 tests** (120 baseline + 49
  input/recovery + 65 output/security + 44 supervisor/update/status + 16
  new `tests/test_muse_runtime.py`) plus **38** offline checks
  (`tests/test_offline.py`), no network, no real token.
- **Linux** — the same suites executed on Linux (the development/VM
  environment), including subprocess runs of the adapter/installer with a
  fake hook runtime. Previous CI #22/#23 (all 9 jobs green, commits
  `41279a6`/`456186a`) cover the pre-branch tree. Branch CI history:
  run #29 passed all 6 Ubuntu/macOS jobs and failed all 3 Windows jobs
  (the 5 shell-execution tests hit the Windows WSL `bash` stub; those
  Linux/Muse-only scripts' execution tests now skip on Windows with
  static contract checks retained). Final branch [CI run #31, attempt 2](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51766640115)
  (head `aab82e7`) **passed all 9 jobs**. Main CI #24 also passed all
  9 jobs.
- **Actual Muse** — real Secure VM hook/runtime behaviour.

| # | Capability | Static | Mock | Linux | Actual Muse | Evidence |
|---|---|---|---|---|---|---|
| 1 | Hook registration via agent/chat, starts disabled | PASS | NOT TESTED | NOT TESTED | PASS | Test hook registered disabled in Secure VM, 2026-12-25; UI registration undocumented |
| 2 | Dry run before enable; dry run claims/spawns/kills nothing | PASS | PASS | PASS | PASS | Adapter dry-run branch runs read-only `--check` (MUSE-REG-001/003); real dry run: `silent`, `pending=1`, no claim created |
| 3 | Hook can see workspace/bridge files | PASS | PASS | PASS | PASS | Real dry run saw the workspace, 2026-12-25 |
| 4 | 5 s polling, idle polls `silent`, no worker woken | PASS | PASS | PASS | NOT TESTED | Adapter idle→silent tested with fake runtime; live enabled polling not observed (only dry-run silent) |
| 5 | Wake worker on claimed request (`request_ids` + instruction) | PASS | PASS | PASS | NOT TESTED | Adapter wake mapping tested with fake runtime (MUSE-REG-003); real worker wake from bridge hook unverified |
| 6 | Hook revives dead/stale daemon (no keepalive/cron) | PASS | PASS | PASS | NOT TESTED | Revive logic covered by mocked supervisor tests; enabled-hook revival in VM not observed |
| 7 | Detached daemon survives shell exit | PASS | NOT TESTED | PASS | PASS | `setsid` process alive after shell end, PPID 1, in Secure VM 2026-12-25 (generic detached process, not the bridge daemon under the hook) |
| 8 | Outbound network to `api.telegram.org` | NOT TESTED | NOT TESTED | NOT TESTED | PASS | Invalid token returned HTTP 404 from the VM, 2026-12-25 (connectivity only; no valid-token call) |
| 9 | Live Telegram end-to-end with dedicated test bot | NOT TESTED | NOT TESTED | NOT TESTED | BLOCKED | No independent test bot available; production bot must not be used |
| 10 | Operation with UI closed / PC off | NOT TESTED | NOT TESTED | NOT TESTED | NOT TESTED | Documented only: `~/docs/chat/scheduling-and-watching.md:55-57` |
| 11 | VM restart / replacement recovery | PASS | NOT TESTED | NOT TESTED | NOT TESTED | Startup path = hook poll; docs give no custom-program recovery guarantee; guest systemd minimal, user manager/bus broken, no system cron (observed) |
| 12 | Logout / VM sleep-stop / 24-7 guarantee | NOT TESTED | NOT TESTED | NOT TESTED | NOT TESTED | No observation, no guarantee verified |
| 13 | Official secret injection into hook/daemon | NOT TESTED | NOT TESTED | NOT TESTED | BLOCKED | Hooks run without secrets (official docs); no verified daemon secret path — token in `config.json` 0600 is the accepted limitation |
| 14 | Token storage 0600/0700, outgoing scrub, attachment denylist (incl. backup/quarantine variants) | PASS | PASS | PASS | NOT TESTED | MUSE-REG-002/004/005/007; installer locks config 0600, never prints token; not exercised against a real token in VM |
| 15 | Claim discipline (`MAX_WORKERS=1`, `LEASE=900`), `actor_trust` untrusted marking, fixed worker prompt trust boundary | PASS | PASS | PASS | NOT TESTED | MUSE-REG-003/008 static + adapter tests; prompt registered verbatim; no live worker observed |
| 16 | Delivery semantics: transient retry, ambiguous park for operator, neither exactly-once nor at-least-once | PASS | PASS | PASS | NOT TESTED | Mocked delivery-classification suites; no live delivery observed |

## Counts and CI status

- Unittest: **306** = 120 + 49 + 65 + 44 + 16 (`test_muse_runtime.py`).
  On Windows **13 skip** (8 pre-existing platform skips + 5
  shell-execution tests for the Linux/Muse-only adapter/installer,
  whose static contract checks still run), so 281 execute there.
- Offline: **38** checks, ALL PASS (pre-existing suite).
- CI: runs #22 (commit `41279a6`) and #23 (commit `456186a`) passed all
  9 jobs for the pre-branch tree; main CI #24 passed all 9 jobs.
  Branch run #29 (history): Ubuntu/macOS 6/6 green, Windows 0/3 (WSL
  `bash` stub in shell-execution tests). Final branch [CI run #31, attempt 2](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51766640115),
  head `aab82e7`: **all 9 jobs green** — this is the CI evidence for
  the Muse changes. Do not cite #22/#23/#24 for them.
- Runtime probe (2026-12-25, Secure VM): test hook registered disabled;
  dry run OK and workspace visible; adapter with temporary queue + fake
  token dry-ran `silent`, `pending=1`, no claim; hook removed and test
  data deleted; `api.telegram.org` reachable (404 on invalid token);
  `setsid` detached process survived shell exit (PPID 1); guest systemd
  `running` with minimal `default.target`, user manager/bus not working,
  no system cron.

| MUSE-REG-009…021 | Multipart scrub, config consistency, read-only dry-run, installer backups, claim fencing, hook error wake, outbox, delivery ambiguity | Mock/Linux | PASS (306 total) |
