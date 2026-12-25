# Security Audit — Telegram–Muse Bridge (remediation pass)

Date: 2026-12-25. Branch: `feat/muse-secure-vm-runtime`.
Baseline verified before changes: HEAD `1f53123` (GitHub `8a33c70`),
294 unittest + 38 offline PASS on Linux; branch CI run #31 attempt 2
and run #32 green (9 jobs). Production bot `@utra_muse_bot` untouched;
no real token requested or used; no Test Bot available, so live
Telegram E2E is NOT VERIFIED.

## Threat model

Assets: bot token, Telegram messages/attachments, allowlists, queue,
worker requests/responses, outbox, history, config + backups, logs.
Attackers: unauthorized Telegram user; authorized user or forwarded/
media content carrying prompt injection; malicious filenames/links;
replay/duplicate claim; crash between claim/delivery; another process
under the same OS identity; network timeout after remote success;
malformed queue/config causing misleading health.
Prompt instructions are NOT security controls.

## Same-UID / token isolation assessment (decisive)

Measured in this Secure VM (2026-12-25): the agent/worker shell runs
as `uid=0(root)`; no non-system user exists except `nobody`;
`/proc` is mounted without `hidepid`; `bwrap`/`systemd-run` binaries
exist but a root worker with arbitrary shell can read any file,
inspect any process, and undo any sandbox the daemon sets up.
Therefore **no technically enforceable isolation between Worker and
bot token exists in this environment**: `config.json` 0600 / dir 0700
does not protect against the same (root) identity. Moving/encrypting
the token with a worker-readable key would be cosmetic and was not
done. Residual risk accepted only for a dedicated throwaway bot;
never the production token, never sensitive data through this bot,
outbox kept free of confidential files. **Security score cap 6/10
applies** (see FINAL_ENGINEERING_ASSESSMENT.md).

## Findings fixed this pass

- A (P1) Multipart caption/filename/metadata bypassed JSON scrubbing.
  Fixed: every multipart text field and the filename pass the central
  `scrub()` in `send_file`; JSON dict keys scrubbed too. Binary bytes
  untouched. Tests MUSE-REG-009/010 capture actual request bytes.
- B (P2) Inconsistent config validation. Fixed: single authoritative
  `bridge_config.py` (`DEFAULTS`, `merged_config`, `config_errors`)
  used by daemon, hook load, hook `--check`, installer check.
  MUSE-REG-011.
- C (P2) Hook dry-run mutated state (mkdir, truncated last-error.txt,
  `__pycache__`). Fixed: dry-run branch before any mutation,
  diagnostics in memory, `PYTHONDONTWRITEBYTECODE=1`.
  MUSE-REG-012/013 snapshot-compare success and failure.
- D (P1 conditional) Installer backup preserved readable modes.
  Fixed: `umask 077`, bridge dir 0700 before backup, `install -m 600`
  backups, mode verification, fail-closed chmod, bounded rotation
  (5), pre-existing backups locked down. MUSE-REG-014/015.
- E (P2 docs) Stale CI status in BUG_LEDGER and elsewhere corrected;
  counts unified at 305 tests.
- Queue fencing: claim files carry a generation token; instruction
  gives it to the worker; a reply without the current token is
  parked, never delivered (stale-worker publication prevented).
  MUSE-REG-016/017/018.
- Hook error branch no longer maps errors to silent idle: rate-limited
  error wake (1/30min), stamp written only on actual wake.
  MUSE-REG-019. Outbox traversal/symlink denial MUSE-REG-020;
  ambiguous delivery parked, never auto-retried MUSE-REG-021.

## Residual risks

Same-root worker token/workspace access (cap above); prompt injection
mitigated only by allowlist, trust marking, scrubbing, attachment
denylist — not eliminated; delivery neither exactly-once nor
at-least-once (ambiguous outcomes parked for operator); real Muse
wake, Telegram E2E, PC-off, VM restart NOT VERIFIED; Windows/macOS
runtime beyond CI NOT VERIFIED; queue TTL still deferred (retention
for failed/media/history exists; unresolved requests never deleted
by cleanup).


## Addendum — zero-cost fast path (2026-12-25, branch `feat/fast-path-zero-cost`)

- **Key handling:** `FAST_PATH_API_KEY` is read only from the daemon
  environment; config-shaped key fields are a validation error and
  the value is dropped, never echoed. The key is scrubbed from logs
  (`scrub()`), absent from timing logs (stages/durations only, no
  message content), and redirects are refused so the Authorization
  header cannot be forwarded. Base URL must be https (http only for
  provider `local` on localhost), without credentials/fragment.
- **Root/env risk (unchanged cap):** the daemon runs as uid=0 in
  this VM, so the env key is readable by any same-identity process
  (e.g. `/proc/<pid>/environ`) exactly like the bot token in
  config.json. No enforceable isolation exists; the 6/10 security
  cap stands. Mitigation is scope: a dedicated, revocable,
  free-quota key whose compromise costs quota, not money or data.
- **Data egress:** eligible request text + per-chat/thread history
  are sent to the chosen provider (except `local`). Eligibility is
  operator-only plain text; media, forwards, replies, instructions
  and non-operator actors never leave via this path. Provider data
  policies are UNVERIFIED in this branch — re-read at key creation.
  Gemini free tier was rejected (training use; Iran unsupported).
- **Prompt injection:** the fast model has no tools and its output
  is only reply text through the existing delivery/fencing chain;
  it cannot act, attach files, or redirect chats. Residual risk is
  misleading text, bounded by output-token and length caps.
- **Abuse/quota:** persistent daily cap (fail-closed on corrupt
  state), 429 cooldown, per-request cooldown, hard provider
  deadline, bounded retries on transient errors only.
- Default OFF; old configs without `fast_path_*` fields remain
  valid (regression-tested). Live provider behaviour NOT TESTED
  (no key); mock + local-HTTP tests only.

## Addendum — Worker proxy, no Cloudflare token in the VM (2026-12-25)

- **Design:** `cloudflare-worker/` (`telegram-bridge`, ONE Worker)
  exposes OpenAI-compatible `POST /ai/v1/chat/completions` and the
  Telegram Bot API proxy `/tg/bot<secret>/<method>` (real bot token
  only as the owner-set `TELEGRAM_BOT_TOKEN` Worker secret; two
  distinct shared secrets, `AI_SHARED_SECRET`/`TG_SHARED_SECRET`,
  so one leak does not grant the other surface) and calls
  `@cf/qwen/qwen3.8-27b` through the internal Workers AI binding
  (`env.AI`). No Cloudflare API token exists in code, config, the VM,
  or reports. The earlier Qwen3-30B-A3B candidate was deprecated and
  absent from the live catalog (verified via the account models API
  2026-12-25); qwen3.8-27b is its catalog successor.
- **Daemon credential:** only a random shared secret for this one
  Worker (`FAST_PATH_API_KEY` env). Same-root readability in the VM
  is unchanged, but compromise now costs only this Worker's capped
  free quota — no account access. Rotate by changing the Worker
  secret + daemon env; revoke by deleting the Worker/secret.
- **Worker-side brakes:** constant-time secret comparison, forced
  server-side model, daily cap (400/UTC day) + per-minute rate limit
  (20) in KV (approximate counters; daemon cap stays primary),
  input size/role validation, `max_tokens` ≤1024, no streaming.
- **Logging:** message content is never logged by the Worker;
  errors never echo content or secrets. Request text still leaves
  the VM to Cloudflare Workers AI (data-egress note above stands).
- The previously created Workers AI API token is unnecessary under
  this design and should be deleted in the dashboard.
