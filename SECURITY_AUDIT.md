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

## Same-UID / token isolation assessment (historical direct-token mode; superseded for the supplied live topology)

Measured in this Secure VM (2026-12-25): the agent/worker shell runs
as `uid=0(root)`; no non-system user exists except `nobody`;
`/proc` is mounted without `hidepid`; `bwrap`/`systemd-run` binaries
exist but a root worker with arbitrary shell can read any file,
inspect any process, and undo any sandbox the daemon sets up.
That measurement still means there is **no enforceable same-UID isolation
for files and daemon environment variables**. However, the operator has
now supplied the operational Worker source and reports that the real
`TELEGRAM_BOT_TOKEN` is a Cloudflare Worker Secret, not present in the
VM. Therefore the old conclusion that the same-root Muse process can
read the bot token from `config.json` is **historical and does not
describe the supplied live topology**. A same-root process can still
read the daemon's two shared secrets and all plaintext queue/history/
media files. The old 6/10 cap is not carried forward as a score for the
new topology; current overall security remains **unverified** until
the supplied live Worker is replaced by the reviewed PR Worker and
runtime abuse tests pass.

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

Same-root access to the daemon's shared secrets and plaintext
workspace remains; prompt injection is mitigated by scoped Worker
capabilities and the existing allowlist/trust/scrubbing chain, but is
not eliminated; delivery is neither exactly-once nor at-least-once
(the Telegram send/receipt crash window remains); real Muse wake,
Telegram E2E, PC-off, VM restart NOT VERIFIED; Windows/macOS runtime
beyond CI NOT VERIFIED; local at-rest encryption and crash-injection
delivery tests remain open.


## Addendum — zero-cost fast path (2026-12-25, branch `feat/fast-path-zero-cost`)

- **Key handling:** `FAST_PATH_API_KEY` is read only from the daemon
  environment; config-shaped key fields are a validation error and
  the value is dropped, never echoed. The key is scrubbed from logs
  (`scrub()`), absent from timing logs (stages/durations only, no
  message content), and redirects are refused so the Authorization
  header cannot be forwarded. Base URL must be https (http only for
  provider `local` on localhost), without credentials/fragment.
- **Root/env risk:** the daemon runs as uid=0 in this VM, so a
  same-identity process can read the fast-path shared secret (for
  example via process environment inspection). This does not grant
  the Telegram bot token or Cloudflare account access; it grants only
  the capped AI inference endpoint. This remains a same-UID residual.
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

## Addendum — supplied single Worker and PR hardening (2026-12-25)

### Supplied operational source: `d2f19ea`

The operator supplied `cloudflare-worker/worker.js` at
`feat/fast-path-zero-cost:d2f19ea` and reported the VM daemon as
`f9c1725`, content-identical to the uploaded `daemon.py`. The real
Telegram bot token is held as a Cloudflare Worker Secret; the VM has
no reported bot token or Cloudflare API token. The Worker uses the
internal Workers AI binding for `/ai/v1` and proxies Telegram through
`/tg`.

The supplied live Worker source has a critical residual: its Telegram
shared secret is carried in the URL path, there is no HMAC/nonce
verification, no explicit Telegram method allowlist and no Worker-side
user/chat allowlist. A same-UID process that reads `TG_SHARED_SECRET`
can therefore exercise broad Bot API proxy authority. The bot token
itself remains outside the VM, but the shared secret is a powerful
capability. This is a source review; the live VM process and deployed
Worker were not independently queried.

### PR branch replacement (not deployed)

The PR branch selectively integrates the supplied topology and
replaces the old proxy protocol with:
- `AI_SHARED_SECRET`: only the AI chat-completion route, forced
  server-side model, bounded message/body/output sizes, atomic
  per-minute and daily quota state.
- `TG_SHARED_SECRET`: signed Authorization header with timestamp,
  HMAC-SHA256 and one-use nonce; no secret in URL.
- explicit Bot API method allowlist; `TG_ALLOWED_USER_IDS` and
  `TG_ALLOWED_CHAT_IDS`; filtered updates with update-id-only
  placeholders; cursor jump guard; observed file/query/join
  capabilities; scoped source/destination chats.
- a SQLite-backed Durable Object for atomic replay, quota, cursor and
  capability state; no per-request KV write dependency.
- the actual `TELEGRAM_BOT_TOKEN` remains only in the Worker Secret.

The PR Worker is not deployed. The old live Worker remains broad until
the operator approves a coordinated Worker + daemon upgrade; the new
daemon signature protocol is not wire-compatible with the old path
secret route. Same-UID access to the two daemon shared secrets remains
a residual even after the PR Worker restrictions.

### Current evidence boundary

Worker tests and Python proxy regressions run in CI, but live Telegram/
Cloudflare E2E, actual Durable Object runtime acceptance, prompt-
injection abuse tests against Muse, local queue/history/media
encryption and crash-injection delivery tests remain unverified.
Do not assign an overall security score above 9.5 (or claim release
readiness) from source review alone.
