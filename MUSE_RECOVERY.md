# Muse Secure VM recovery

Recovery procedures specific to the Muse deployment (hook owns the
daemon, 5 s poll, `MAX_WORKERS=1`, lease 900 s). Generic queue/state
recovery — corrupt `state.json`, dead letters, ambiguous delivery parks,
backup/restore — is in [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md) and applies
unchanged; this file covers what is different or additionally true in
the VM.

Evidence labels: `VERIFIED_OFFICIAL` / `VERIFIED_RUNTIME` /
`UNVERIFIED` / `BLOCKED` / `NOT_SUPPORTED` (see
[MUSE_RUNTIME_COMPATIBILITY.md](MUSE_RUNTIME_COMPATIBILITY.md)).
Delivery is neither exactly-once nor at-least-once; ambiguous outcomes
park for operator review instead of being resent.

## Daemon crash

- **Expected behaviour:** the next hook poll (≤5 s) revives a dead/stale
  daemon; no keepalive/cron is needed or wanted in this deployment.
  Detached processes surviving shell exit was verified in this VM type
  (`setsid`, PPID 1, 2026-12-25, `VERIFIED_RUNTIME`); revival of the
  bridge daemon by the enabled bridge hook specifically is `UNVERIFIED`
  until observed with a dedicated test bot.
- **In-flight work:** offset advances only after the request is on disk;
  deterministic request ids dedup redelivery; media/album placeholders
  resume; delivery resumes per part; claims expire by lease (900 s here,
  so a crashed worker's request waits up to ~15 min before reclaim —
  deliberate trade-off, see [MUSE_LIMITATIONS.md](MUSE_LIMITATIONS.md)).
- **Operator check:** `/status` and `daemon.log` for quarantined files,
  dead-letter count, media pending, retrying replies.
- **Crash loop:** a fatal config/token/state error (exit 78) will be
  retried by the hook every poll. Disable the hook, fix the cause,
  `--check`, dry-run, re-enable. Do not leave it looping.

## VM restart / replacement

- **What is known:** home/workspace files persist between conversations
  (`VERIFIED_OFFICIAL`); official docs suggest systemd for always-on
  programs but do **not** guarantee recovery of a custom program after VM
  replacement — a startup path is required (`VERIFIED_OFFICIAL`). In
  this deployment the hook is that startup path: if the hook registration
  survives and polling resumes, the first poll revives the daemon from
  the persisted workspace.
- **What is not known:** an actual VM restart/replacement has **not**
  been tested (`UNVERIFIED`); whether hook registrations, `~/hooks/state`
  and the workspace all survive together is unobserved. The guest systemd
  in the probed VM was `running` with a minimal `default.target`, but the
  user manager/bus did not work and there is no system cron
  (`VERIFIED_RUNTIME`) — so do not build recovery on systemd user units
  or cron in this VM type.
- **Procedure after any suspected restart:** check hook state/last
  result; run `bash scripts/muse/install-muse.sh --check`; confirm
  `status.json` heartbeats are fresh and the offset is sane; send a test
  message to the dedicated bot. If the hook registration is gone,
  re-register it per [MUSE_SETUP.md](MUSE_SETUP.md) §4–5. If the
  workspace is gone, restore from backup ([RECOVERY_GUIDE.md](RECOVERY_GUIDE.md)
  §8) — never run the restored copy and another copy on the same token.

## Network outage

- Poller: `429` honours `retry_after` in full; network/5xx back off
  exponentially with jitter; 5 consecutive 401/404 (revoked/wrong token)
  exit 78 with a fatal error in `status.json`.
- Delivery: identifiable transient failures (5xx, pre-send network)
  retry durably (default 60 attempts / 24 h) and resume per part;
  ambiguous outcomes (timeout/reset after possible acceptance) park in
  `queue/failed/` for operator review — check the chat before resending,
  never bulk-resend.
- Egress to `api.telegram.org` from the VM was verified on 2026-12-25
  (invalid token → HTTP 404, connection works). A total egress failure
  is a platform problem; the bridge has no alternate route.

## Corrupt state / queue files

Same as [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md) §1–2, §7, with Muse
specifics:

1. **Disable the hook first** (ask Muse to disable
   `telegram-queue-wake`) so nothing revives the daemon or claims work
   while you edit files. Stop the daemon (verify pid in `daemon.pid`).
2. Corrupt `state.json` is quarantined (`state.json.corrupt-<ts>`) and
   the daemon exits 78; it never probes `offset=-1` over corrupt state.
   Choose the offset manually per the guide; deleting `state.json`
   skips the backlog.
3. Corrupt `cancelled.json` creates `cancelled.json.corrupt_marker` and
   stops all delivery/claiming (fail-closed). Reconstruct tombstones or
   audit the queue by hand before removing the marker.
4. Never delete quarantined `*.corrupt-<ts>` files until read — they are
   the evidence and sometimes the only copy of an offset/tombstone list.
5. Re-run `--check`, dry-run the hook (read-only, claims nothing),
   re-enable, watch `/status`.

## Stuck claim / lock problems

- **Stuck claim:** lease is 900 s from claim mtime in this deployment.
  After expiry another poll reclaims automatically. Delete a claim by
  hand only if the worker is confirmed dead — deleting under a live,
  slow worker is how duplicate replies happen. With `MAX_WORKERS=1`, one
  stuck claim blocks the whole queue until expiry; that is the accepted
  cost of single-worker claiming.
- **Second daemon exits 78:** another instance holds
  `daemon.instance.lock`. Find it via `daemon.pid`/`status.json`; never
  delete the lock file under a running daemon, and never run two pollers
  on one token to debug.
- **Hook state:** hook-side state lives under `~/hooks/state`
  (`VERIFIED_OFFICIAL`); the adapter keeps only error-rate-limiting
  timestamps there. If error wakes seem suppressed, check the
  last-error-wake timestamp before assuming health. Dry runs do not
  isolate this state — the adapter's dry-run branch is read-only by
  construction; keep it that way.

## Token compromise

Revoke with @BotFather immediately, put the new token in `config.json`
(0600), restart via hook disable/enable, and audit `queue/failed/` and
recent chats for misuse. Remember the accepted limitation: a same-user
worker can read the token file ([MUSE_SECURITY.md](MUSE_SECURITY.md));
if that risk materialises, the dedicated-bot design is what bounds the
damage.

## What recovery cannot promise

- No 24/7 guarantee, no verified behaviour on logout, VM sleep/stop, or
  PC-off operation beyond the official documentation quote in
  [MUSE_SETUP.md](MUSE_SETUP.md) §7.
- No exactly-once/at-least-once delivery; parked ambiguous items may
  remain undelivered without operator action.
- No automatic recovery from a lost workspace or lost hook registration
  beyond backup restore + re-registration above.
