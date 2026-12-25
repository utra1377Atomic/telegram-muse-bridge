# Remediation Report

Baseline: branch `feat/muse-secure-vm-runtime`, HEAD `1f53123`
(GitHub `8a33c70`), 294 tests + 38 offline PASS before changes.
After: **305 tests OK** (11 new in `tests/test_remediation.py`),
38 offline ALL PASS. No test deleted or weakened; no new skips
(shell tests already skipped on Windows with documented reason).

| ID | Sev | Root cause | Fix | Files | Tests |
|---|---|---|---|---|---|
| A | P1 | `api()` scrubbed JSON only; multipart stream bypassed | central `scrub()` on every multipart text field + filename; JSON keys scrubbed | daemon.py | REG-009/010 |
| B | P2 | three divergent validators | shared `bridge_config.py` for daemon/hook load/hook check/installer | bridge_config.py, daemon.py, hooks/queue_wake.py | REG-011 |
| C | P2 | dry-run after mkdir + stderr redirect + pycache | dry-run first, in-memory diagnostics, PYTHONDONTWRITEBYTECODE | hooks/muse-hook.sh | REG-012/013 |
| D | P1c | `cp -p` backup kept 0644; chmod errors swallowed | umask 077, dir 0700 first, `install -m 600`, verify, fail-closed, rotation ≤5 | scripts/muse/install-muse.sh | REG-014/015 |
| E | P2 | stale CI/test-count docs | unified 305, CI #31/#32 recorded | docs | — |
| Queue fencing | P2 | lease expiry + stale worker could publish | claim generation token; reply must carry it or park | hooks/queue_wake.py, daemon.py | REG-016/017/018 |
| Hook errors | P2 | error branch mapped to silent | rate-limited error wake, stamp on wake only | hooks/muse-hook.sh | REG-019 |
| Outbox/delivery | — | verify existing controls | adversarial tests added | tests | REG-020/021 |

Behavior changes: replies to fenced claims must include
`claim_token` (instruction supplies it; legacy no-claim replies still
accepted); invalid configs now rejected identically at every entry
point (some previously check-passing configs now fail check — intended);
installer fails closed on permission errors and rotates backups.

Remaining: same-root token isolation impossible in this VM (security
cap 6/10); live E2E/wake/PC-off/restart NOT VERIFIED (no Test Bot);
queue TTL deferred.


## Addendum — fast path is a feature, not a remediation (2026-12-25)

Branch `feat/fast-path-zero-cost` adds the opt-in zero-cost fast
path (see ARCHITECTURE.md / MIGRATION_GUIDE.md) on top of the
remediated tree. It changes no remediation finding: defaults keep
behaviour identical, old configs stay valid, the claim/fencing
protocol is reused rather than bypassed, and fallback preserves
the Muse path. Tests: 339 unittest (306 + 33 new
`tests/test_fast_path.py`) + 38 offline checks, all PASS locally;
CI not run (branch not pushed). Fast-path latency NOT MEASURED
(no provider key); live Telegram E2E still NOT VERIFIED.
