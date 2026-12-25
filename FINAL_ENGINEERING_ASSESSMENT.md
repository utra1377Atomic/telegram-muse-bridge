# Final Engineering Assessment

Evidence: 305 unittest OK + 38 offline PASS locally (Linux);
branch CI run #31 attempt 2 and #32 green pre-remediation; final
commit CI to be confirmed after upload. Real Muse hook
registration/dry-run, workspace visibility, outbound Telegram
connectivity and detached-process survival were probed earlier;
worker wake, live Telegram E2E, PC-off operation and VM-restart
recovery remain NOT VERIFIED (no independent Test Bot).

## Scores (weighted, caps applied)

| Category | Weight | Score |
|---|---:|---:|
| Credential security / isolation | 25% | 3/10 — worker runs as root in this VM; token readable; no enforceable isolation |
| Authorization, privacy, data | 15% | 8/10 |
| Queue correctness / concurrency | 15% | 8.5/10 — atomic claim + generation fencing; prompt-based lease touch remains |
| Telegram delivery reliability | 10% | 8/10 — ambiguous parked; no exactly/at-least-once claim |
| Hook/daemon lifecycle | 10% | 7/10 — dry-run read-only, error wake; real wake unverified |
| Installer/config/filesystem | 10% | 8.5/10 |
| Testing / regression | 10% | 8.5/10 — 305 tests, adversarial groups; no live E2E |
| Documentation | 5% | 9/10 |

Weighted ≈ 7.0/10. **Mandatory cap: security ≤ 6/10** because the
same-identity (root) Worker can read the bot token and workspace
files and no enforceable boundary exists in this environment.
Overall engineering quality: **6.5/10** (security-capped; not 9.5).

Separate: Security 6/10 (capped), Reliability 8/10,
Testing/verification 7.5/10 (no live E2E), Maintainability/docs 8.5/10.

## Deployment recommendation

**Safe only with documented restrictions**: dedicated separate bot
only, never the production token, no sensitive data through the bot,
outbox free of confidential files, token entered by the user directly
into `config.json` in the Secure VM, never in chat. Real deployment
verification is incomplete until a Test Bot E2E (wake, delivery,
PC-off, restart) is run.
