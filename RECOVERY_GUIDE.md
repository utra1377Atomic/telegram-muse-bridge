# Recovery Guide

Operator procedures for when the bridge stops, wedges, or parks work.
Version 1.1.0, 2026-12-25. Design background: [ARCHITECTURE.md](ARCHITECTURE.md);
what was fixed and what is still NOT TESTED: [AUDIT_REPORT.md](AUDIT_REPORT.md),
[BUG_LEDGER.md](BUG_LEDGER.md).

> **First, look before you touch.** `status.json` (per-thread heartbeats,
> last poll ok/error, queue counters, pid/uptime/version/offset, fatal
> error; no secrets), `daemon.log`, the hook output and `keepalive.log`
> name almost every failure below. `/status` in Telegram reads the same
> `status.json` and reports stale as stale.
>
> **Golden rules**
>
> 1. **One poller per bot token.** Never start a second daemon (or a test
>    copy) with the same token to "see if it works": Telegram answers
>    `409 Conflict` and messages are lost or duplicated.
> 2. **Stop the daemon before hand-editing state/queue files**, and restart
>    it after. Editing under a running daemon races its writes.
> 3. **Never delete quarantined files** (`*.corrupt-<ts>`) until you have
>    read them; they are the evidence and sometimes the only copy of an
>    offset or tombstone list.
> 4. Delivery guarantees **neither exactly-once nor at-least-once**.
>    Ambiguous outcomes are parked for operator review instead of being
>    resent automatically and may remain undelivered. Every manual replay
>    or resend below can duplicate a message; check the chat first.

## Media cache full

The default `max_media_cache_mb` is 512 MiB. Check `/status` for current
media-cache usage. If the cache is full, the daemon leaves affected requests
in `media_pending` and retries after a short delay; it does not consume the
media-download failure budget. Allow normal `media_retention_days` cleanup
to run, or inspect old request/media files before manual removal. Do not
delete files referenced by live requests. Increase the cache limit only when
the host has sufficient free disk space.

## Queue full / stale requests

The default `max_pending_requests` is 1,000. When the request queue is
full, the daemon applies backpressure: it does **not** advance the Telegram
offset for the update that could not be queued, and it retries the same
update after a short delay. Do not manually acknowledge or delete that
update. Use `/status` to check `queue capacity`, let workers finish existing
work, and verify pending count drops below the configured maximum.

Unclaimed requests older than `request_ttl_seconds` (default 7 days) are
cancelled and archived as `queue/failed/expired-request-<id>.json`.
A live claim is not expired. The archive is retained under the normal
failed-file retention policy. A late reply from an expired worker is
suppressed by the cancellation tombstone. Set TTL to `0` only when
indefinite queue retention is explicitly required and disk/age monitoring
is in place.

Exit codes: **78** = config/token/state/another-instance problem a
supervisor must not restart-loop (fix the cause, start manually);
**75** = transient startup failure worth a bounded retry; **0** = clean.

> **Muse Secure VM:** the hook (5 s poll, `MAX_WORKERS=1`, lease 900 s)
> owns the daemon — there is no keepalive/cron, and a fatal config will
> be retried every poll until you disable the hook. Disable hook
> `telegram-queue-wake` before hand-editing any state/queue file, then
> `--check`, dry-run (read-only, claims nothing), re-enable. Muse
> specifics (crash, VM restart/replacement, network, corrupt state,
> stuck claim/lock, token compromise) are in
> [MUSE_RECOVERY.md](MUSE_RECOVERY.md); symptoms in
> [MUSE_TROUBLESHOOTING.md](MUSE_TROUBLESHOOTING.md). VM-restart, logout,
> sleep and PC-off behaviour are UNVERIFIED — do not assume recovery
> happened; verify hook state, `status.json` freshness and a test
> message to the dedicated bot.

---

## 1. Corrupt `state.json` (daemon exits 78, quarantined)

Symptom: daemon exits immediately; log says `state.json is corrupt and was
quarantined to state.json.corrupt-<ts>`. No updates were fetched or
dropped — this is fail-closed by design. The daemon will **not** probe
`getUpdates(offset=-1)` over a corrupt file, because that would silently
skip the whole backlog.

Recovery (manual offset — there is no safe automatic guess):

1. Stop the supervisor from restart-looping (it should not: exit 78 is in
   systemd `RestartPreventExitStatus`, and `run-daemon.ps1` maps 78 to
   success for Task Scheduler; if yours still loops, stop the unit/task).
2. Inspect `state.json.corrupt-<ts>`. If it is readable JSON with a sane
   `offset` (an int ≥ 0), that offset is probably right.
3. Decide the next `update_id` to process:
   - Reuse the quarantined offset if you trust it: updates from there are
     (re)processed; deterministic request ids dedup anything already
     queued/replied/claimed/failed/cancelled, so replay is mostly safe.
   - A higher offset **drops** updates below it; a lower offset **replays**
     more (dedup still applies to request-creating updates; request-less
     commands like `/start` may run again).
4. Write a new `state.json` containing exactly
   `{"offset": <next update_id to process>}` (mode `0600` on POSIX).
5. Restart the daemon and watch `daemon.log` / `/status`.

Do **not** simply delete `state.json` and restart unless you intend to
skip the entire backlog: a genuinely missing state file is treated as
first run and probes `offset=-1` to skip everything pending. Likewise, a
failed first-run probe writes no state and exits 75 — fix
connectivity/token and restart; do not hand-write offset 0 (that replays
the whole backlog).

## 2. Corrupt queue file

Queue layout: `queue/requests|claims|replies|drafts|outbound|failed|media/`.

- **Poison reply/outbound** (malformed JSON, oversized, wrong protocol
  version, foreign chat, empty payload, permanent Telegram error,
  ambiguous outcome): the daemon parks it in `queue/failed/` and keeps
  delivering the rest — one bad file never blocks the queue. Read the
  parked file and the log line for the reason, fix the cause, then either
  delete it or move a corrected copy back to `queue/replies/` /
  `queue/outbound/` (same filename/id for a reply, so dedup and chat
  binding still apply). Parked files are pruned after
  `failed_retention_days` (default 7; `0` keeps them).
- **Half-written file** (worker wrote non-atomically): the daemon waits a
  grace period, then parks it. Fix the worker to write temp-file + rename
  in the same folder.
- **Corrupt request file**: stop the daemon, inspect the file. If it is a
  media/album placeholder, see §4. Otherwise move it to `queue/failed/`
  for the record and restart; the user re-sends. Do not fabricate a
  request id — dedup depends on the deterministic id.
- **Stuck claim** (`queue/claims/<id>.claim` with an old mtime): the lease
  is `lease_seconds` (default 300) from claim mtime; after expiry another
  worker may reclaim automatically. Only delete a claim by hand if you
  have confirmed the worker is dead — deleting it under a live, slow
  worker is exactly how duplicate replies happen.
- **Corrupt `cancelled.json`**: see §7 (fail-closed marker).
- **Corrupt `thinking.json` / `drafts.json`**: quarantined to
  `<name>.corrupt-<ts>` before rebuild; the daemon continues. No action
  needed beyond reading the log; a stale thinking indicator may need
  manual deletion in Telegram.

## 3. Crash / restart

Normal crash recovery is automatic: offset advances only after the
request is on disk, request ids are deterministic (redelivery dedups),
media/album placeholders resume (§4), delivery resumes per part (§6),
claims expire by lease. After any restart, check `/status` and
`daemon.log` for: quarantined files, dead-letter count, media pending,
retrying replies.

- **Daemon dead, supervisor present** (`--daemon-managed`): systemd
  restarts on failure (bounded by `StartLimitBurst`; after fixing the
  cause run `systemctl --user reset-failed telegram-muse-bridge.service`),
  Task Scheduler restarts on failure (1-minute minimum interval) but only
  while you are **logged on** (Interactive logon). Exit 78 deliberately
  does not restart — fix config/token/state first.
- **Daemon wedged** (process alive, a thread heartbeat in `status.json`
  past threshold: poller/sweeper 90 s, delivery 360 s): the keepalive
  kills the identity-verified daemon so the supervisor restarts it;
  systemd's watchdog (`WatchdogSec=420`) does the same. If keepalive
  reports the managed daemon "not running" or "unverifiable" it exits
  nonzero with an `error` field — believe it and inspect; a reused pid is
  never killed, by design.
- **No supervisor** (hook-owned): the 5-second hook revives a dead/stale
  daemon; the 5-minute keepalive is the second layer. If both are asleep
  (machine slept), the first message waits for the next keepalive — a
  Telegram message cannot wake a sleeping machine.
- **Second daemon exits 78**: another instance holds
  `daemon.instance.lock`. Find it (`daemon.pid`, `status.json` pid) and
  stop the duplicate; never delete the lock file under a running daemon.
- **Revoked/wrong token**: 5 consecutive 401/404s exit 78 with a fatal
  error in `status.json`. Fix `TELEGRAM_BOT_TOKEN`/`config.json`, restart
  manually. (429 is different: `retry_after` is honoured in full; just
  wait.)

## 4. Media / album pending recovery

A request with `media_pending: true` is not claimed until its download
resolves. Recovery is automatic: `recover_media_pending()` runs at
startup and periodically in the sweeper, resuming from the durable
manifest (`media_source` for single media, `album_items` for albums),
with persisted `media_attempts`/`media_next_try` backoff. After **5
attempts** the request reaches a terminal media-error state
(`media_pending: false`, error recorded) and the worker is woken with
that state instead of pending forever; a legacy placeholder without a
`file_id` goes terminal immediately. One failed album member keeps the
successful members; only the failed member retries.

Operator checks if media seems stuck:

1. `/status` media-pending count; the request file's `media_attempts` and
   `media_next_try` (a future `media_next_try` is backoff, not a wedge).
2. Disk space and permissions on `queue/media/`; `max_download_mb` cap;
   the 180 s overall download deadline (slow-drip aborts and retries).
3. Do not hand-edit `media_attempts` to 0 under a running daemon. To force
   a retry sooner, stop the daemon, set `media_next_try` to 0, restart.
4. Cancelled or already-replied requests are deliberately untouched by
   recovery; their media is deleted on cancel/delivery.

## 5. Dead letter and `replay_dead_letter`

An update whose handler keeps failing is not acked; its counter/backoff
persist in `state.json`. After 3 failures a minimal, scrubbed dead letter
is written to `queue/failed/update-<uid>.json` **before** acking (if that
write fails, the update stays unacked and will be retried). `/status`
reports the dead-letter count.

Replay, after fixing the root cause (read the dead letter + log first):

```bash
# stop the daemon first if it is running with the same token/config
python3 - <<'EOF'
import daemon
print(daemon.replay_dead_letter(<uid>))   # True = handled or deduped
EOF
```

`replay_dead_letter(uid)` rebuilds the minimal update and handles it again
under the same deterministic-rid dedup, so replaying something that
partially succeeded does not queue it twice. On success (or dedup skip)
the dead letter and its failure counter are cleared; on failure both are
kept. There is no CLI wrapper yet — this function call is the supported
path. If you decide the update is not worth replaying, delete
`queue/failed/update-<uid>.json` (it would otherwise be pruned by
`failed_retention_days`).

## 6. Outbound pending / ambiguous

- **Pending/retrying** (`queue/replies/` or `queue/outbound/` file with
  `_delivery` progress and a future retry time): transient failures
  (Telegram 5xx, DNS/refused/unreachable before send) retry with
  backoff+jitter up to `delivery_transient_max_attempts` (default 60) /
  `delivery_transient_max_seconds` (default 86400). `429` waits the full
  `retry_after` outside that budget. During an internet outage this is
  correct behaviour — wait, and watch `/status` "retrying". Per-part
  progress means a retry resumes where it failed, not from the start.
  Note delivery is sequential: one long upload delays replies behind it.
- **Ambiguous** (parked in `queue/failed/` with an ambiguous reason:
  timeout/reset/unparseable response — Telegram may already have accepted
  the send): the daemon deliberately does **not** auto-retry, because
  retrying is how duplicates happen. Operator procedure: check the target
  chat in Telegram. If the message arrived, delete the parked file. If it
  definitely did not, move the file back to `queue/replies/` /
  `queue/outbound/` to resend (accepting the small duplicate risk if your
  check was wrong). Never bulk-resend ambiguous parks blind.
- **Permanent park** (400/401/403/404, non-allowlisted chat, attachment
  outside `attachment_root`/denylisted, oversized, empty payload): fix
  the cause named in the log; resending unchanged will park again.
- Forged or mistyped `_delivery` state cannot skip delivery (progress is
  bound to a content hash); if you hand-edit a reply file, expect the
  affected parts to be delivered in full.

## 7. Corrupt `cancelled.json` and the fail-closed marker

If `cancelled.json` is corrupt, it is quarantined and
`cancelled.json.corrupt_marker` is created; **all delivery and claiming
stop** until you act. This is intentional: guessing "nothing was
cancelled" would deliver messages the user explicitly stopped.

1. Stop the daemon.
2. Inspect the quarantined `cancelled.json.corrupt-<ts>`. If you can
   reconstruct the tombstone list, write a valid `cancelled.json` in the
   same format; if you cannot, accept that previously cancelled ids are
   no longer suppressed and check `queue/requests|replies|outbound/` by
   hand for anything that must not be sent (delete it now).
3. Delete `cancelled.json.corrupt_marker`.
4. Restart the daemon; confirm `/status` is healthy and the queue drains.

Removing the marker without steps 2–3 re-enables delivery with no
tombstones — only do that if you have verified the queue contents.

## 8. Backup

Back up (encrypted; everything is plaintext, and `config.json` may hold
the token):

- `config.json` (or your secret-store entry for `TELEGRAM_BOT_TOKEN`),
- `state.json` (offset + update-failure counters),
- `cancelled.json`, `history.jsonl`, `drafts.json`, `thinking.json`,
- the whole `queue/` (requests/replies/outbound/failed/media) if you want
  pending work to survive,
- `outbox/` if it holds staged attachments,
- your hook/keepalive registration (systemd units / Task Scheduler tasks /
  cron line) — or just re-run the installer.

Restore: stop the daemon, restore files with the same permissions
(POSIX `0700` folders / `0600` state; Windows restricted ACL), restart,
check `/status`. Restoring an old `state.json` replays updates from that
offset (dedup limits the damage); restoring without `state.json` skips
the backlog (§1). Never restore a backup onto a second machine and run
both with the same token.

## 9. Preventing duplicates

- One poller per token; one daemon per folder (instance lock); register
  exactly one wake hook and one keepalive path — never two wake paths
  at once (there is no `WAKE_CMD` mode).
- Workers: touch `queue/claims/<id>.claim` immediately and at least every
  60 s; write replies atomically; write nothing if the request file has
  vanished (cancelled). An expired lease + a late reply is the classic
  duplicate.
- Do not hand-replay dead letters or resend ambiguous parks without
  checking the chat first (§5, §6).
- Make worker side effects idempotent where possible; the bridge retries
  identifiable transient failures durably and suppresses duplicates on a
  best-effort basis, but ambiguous outcomes park for operator review, so
  neither exactly-once nor at-least-once delivery is guaranteed.

## 10. Common errors — Windows

Real Windows 10/11 and real Task Scheduler are **NOT TESTED** in the
development environment; the following are the designed behaviours and
the checks to run on your machine.

- **Daemon only runs while logged on**: by design (Interactive logon;
  the installer deliberately does not store your Windows password).
  Log on, or accept the limitation.
- **Microsoft Store `python.exe` stub**: the installer rejects it; install
  real Python 3.11+ from python.org. Minimum Windows is 10 22H2
  (build 19045+) or 11.
- **Task does not restart the daemon after exit 78**: intended
  (`run-daemon.ps1` maps 78 to success). Read `daemon.log`/`status.json`,
  fix the cause, start the task manually.
- **ACL hardening skipped or failed** (`-SkipAclHardening`, or the runtime
  runs as another user): the folder may be readable by other local users;
  `chmod` will not fix it — check the folder ACL (current user + SYSTEM,
  inheritance removed) in Explorer/`icacls`.
- **Token in user env var**: plaintext in `HKCU\Environment`, readable by
  any same-user process. DPAPI/Credential Manager reading is **not
  implemented** (Deferred); inject `TELEGRAM_BOT_TOKEN` from your own
  launcher/vault if you need stronger storage.
- **Keepalive repetition expired**: it is set 10 years out and printed at
  install time; re-run `install-task.ps1` to renew.
- Attachment paths with ADS (`file:stream`), trailing dot/space or
  reserved names (`CON`, `NUL`, …) are rejected on every platform — rename
  the file in `outbox/`.

## 11. Common errors — Linux

Real systemd user-manager behaviour is **NOT TESTED** in the development
environment; units are rendered and `systemd-analyze verify`-checked.

- **Service failed / start limit hit**: `systemctl --user status
  telegram-muse-bridge.service`, read `daemon.log`; fix the cause, then
  `systemctl --user reset-failed telegram-muse-bridge.service` and start.
  Exit 78 (config/token/state) will not restart-loop by design.
- **Watchdog restart**: a thread heartbeat went stale (see §3); check
  which thread in `status.json` before blaming systemd.
- **Env file refused**: `~/.config/telegram-muse-bridge/env` must be mode
  `0600`; `install.sh` refuses wider unless `--allow-insecure-env`.
- **External `queue_dir`/`attachment_root` not writable under systemd**:
  re-run `scripts/linux/install.sh` so `ReadWritePaths` is regenerated;
  paths with spaces/`%`/`$` are escaped by the installer — do not
  hand-edit the rendered units.
- **Hook spawns a second poller**: with systemd owning the daemon, the
  hook and keepalive must run with `--daemon-managed`. Without systemd
  (cron keepalive), omit it and let the hook own the daemon.
- **Not running at boot**: user units start at login unless
  `loginctl enable-linger "$USER"` is set.
- Minimum systemd is **240+**; older user managers are unsupported.

## 12. Safe real-Telegram test (independent test bot) and Mock API

Live Telegram end-to-end is **NOT TESTED** for this project. If you test
it yourself, never use the production bot/token for experiments:

1. Create a **separate** test bot with @BotFather and use a private test
   chat. Export the credentials under test-only names so nothing can pick
   up the production token by accident:

   ```bash
   export TEST_TELEGRAM_BOT_TOKEN='<test bot token>'   # never commit/print
   export TEST_TELEGRAM_CHAT_ID='<your numeric user/chat id>'
   ```

2. Verify identity before sending anything — call `getMe` with the test
   token and check the returned username. **Stop immediately if it is
   `@utra_muse_bot`** (the production bot) or any bot you did not create
   for testing:

   ```bash
   python3 - <<'EOF'
   import json, os, urllib.request
   tok = os.environ["TEST_TELEGRAM_BOT_TOKEN"]
   with urllib.request.urlopen(
           f"https://api.telegram.org/bot{tok}/getMe", timeout=15) as r:
       me = json.load(r)["result"]
   print(me["username"])
   assert me["username"] != "utra_muse_bot", "STOP: production bot token"
   EOF
   ```

   (Do not paste the token into chats, issues or logs; the snippet reads
   it from the environment and prints only the username.)
3. Run the bridge from a **separate folder** with its own `config.json`
   (`allowed_user_ids` = your id, token injected from
   `TEST_TELEGRAM_BOT_TOKEN`), its own queue, and no production hook/
   keepalive pointing at it. One poller per token still applies.
4. Exercise, in order: plain message → request file → worker wake → reply;
   `/status`, `/help`, `/start`; album (one request); media download;
   `/rich`; long task + `/cancel`; draft streaming + Stop; inline query;
   kill the daemon and confirm hook/keepalive revival; message from a
   non-allowlisted account (must get no service).
5. Record what actually happened (including failures) before claiming
   anything PASS; revoke the test token with @BotFather when done.

**Mock API (offline, no token):** the shipped suites mock the Telegram
API entirely and need no network or real token:

```bash
python3 -m unittest discover -s tests   # 305 tests on this branch
                                        # (278 pre-branch + 16 Muse runtime)
python3 tests/test_offline.py           # 38 checks, ALL PASS expected
```

Use the mock suites for regression work; use the independent test bot
only for the live behaviours mocks cannot prove (real Rich/draft
rendering, real media, real inline/join/business paths), and report
those results as observed, not assumed.
