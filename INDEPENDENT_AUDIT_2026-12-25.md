# Independent audit — 2026-12-25 (Muse, branch feat/fast-path-zero-cost)

Evidence: 363 Python unittest OK locally; Worker node tests green;
live /health telegram_configured:true earlier; bot currently returns
Telegram 401 (token in Worker secret rejected — operator action).
ChatGPT branches feat/production-hardening-1.2.0 (CI run #70 9/9,
383 tests/job) and release/v1.2.0-rc.1 reviewed, not merged.

## Fixes applied here
- Gitleaks full-history secret scan job added to CI (ported from
  ChatGPT branch, redacted report, fail-closed).
- Daemon warns at startup about stale config.json.bak.* files still
  containing a bot_token (names only) + regression test. A real such
  backup exists in the live VM from before token rotation.
- Earlier today: unified Worker, /tg method allowlist (36 methods),
  secret via header, typing grace, quality-first routing.

## Honest scores (evidence-based, not aspirational)
| Section | Score | Why not higher |
|---|---|---|
| Architecture/code | 8.7 | daemon.py monolith ~6.3k lines |
| Queue/claim/fencing | 9.3 | no chaos test on live VM restart |
| Fast path quality/speed | 8.8 | P50 ~2.3s simple; complex routed to Muse ~28s |
| Typing | 9.0 | Telegram 5s action floor, no cancel API |
| Automated tests | 9.5 | 363 local + CI matrix; no live E2E in CI |
| Storage security | 5.5 | plaintext queue/history/media; same-UID root worker; token itself now outside VM |
| Worker isolation | 7.0 | bot token + CF token outside VM; shared secrets readable by same-UID worker, allowlist+rate limit bound blast radius |
| Delivery assurance | 6.5 | Telegram has no idempotency key; ambiguous window unavoidable, parked not resent |
| Live testing | 6.0 | real bot E2E done manually; currently 401, no automated live test, Windows 10/systemd NOT TESTED |
| Release readiness | 6.5 | no merged release, ZIP stale, docs split across branches |

9.5+ across all sections is NOT justified until: plaintext-at-rest
encryption or accepted-risk sign-off, live E2E automation, real
Windows 10 acceptance, branch unification + release, and the live
401 token fixed.
