# Muse Secure VM troubleshooting

## Telegram does not show “typing…”

The default is `thinking_indicator: "typing"`. This sends Telegram's
`sendChatAction` API action after a 1.2-second grace period, then renews it
approximately every 4 seconds while the request is still pending. Telegram
does not provide a persistent typing state or a cancel method, so the bridge
stops renewing as soon as a reply file is queued.

Check these points in order:

1. In `config.json`, confirm `thinking_indicator` is absent or exactly
   `"typing"`. `"message"` selects the legacy “thinking...” message;
   `"off"` disables both indicators.
2. Restart the daemon after changing config.
3. Check `daemon.log` for `typing action failed`. A 400/403 response usually
   means Telegram rejected the chat/action context; 429 includes Telegram's
   retry delay. A network error should also be visible now.
4. Confirm the daemon process remains alive while Muse works. The hook wakes
   the worker; it is the long-running daemon that sends and renews typing.
5. Check the current release commit and test with a dedicated Test Bot. Do
   not use the production bot to diagnose this.

Typing is best-effort: if Telegram rejects the action or its API is
unreachable, the reply itself continues and is not blocked by the indicator.


Symptom → likely cause → how to diagnose → fix, for the Muse deployment
(hook owns the daemon; see [MUSE_SETUP.md](MUSE_SETUP.md)). Generic
bridge failures (corrupt state, dead letters, ambiguous delivery) are in
[RECOVERY_GUIDE.md](RECOVERY_GUIDE.md); Muse-specific recovery is in
[MUSE_RECOVERY.md](MUSE_RECOVERY.md).

Golden rules: one poller per bot token (never debug with a second daemon
on the same token); disable the hook before hand-editing state/queue
files; never paste the bot token into a chat, issue or log while
debugging.

First look, always: `status.json` (heartbeats, queue counters, last poll
ok/error, pid/offset; no secrets, no message content), `daemon.log`, and
the hook's last result. A read-only health check that claims nothing and
starts nothing:

```bash
bash scripts/muse/install-muse.sh --check
```

## Bot does not answer at all

- **Cause:** hook disabled/never enabled, hook registration parameters
  wrong, daemon dead and not revived, or config invalid (placeholder
  token, empty/non-integer allowlist) so every poll errors.
- **Diagnose:** ask Muse for the hook's state and last result
  (`telegram-queue-wake`, poll 5 s). Run `--check`: exit 2 with an
  `error` field names the config problem. Check `status.json` freshness
  and `daemon.log` tail. Note the adapter rate-limits error wakes to one
  per 30 minutes, so a broken bridge wakes a worker rarely by design —
  silence does not mean health.
- **Fix:** correct `config.json`, re-run `--check` until it passes,
  dry-run the hook (must report "dry-run check ok" and claim nothing),
  then enable it. The first poll should revive/start the daemon.

## Requests appear in `queue/requests/` but no worker wakes

- **Cause:** hook disabled; adapter erroring before the claim; or the
  request is not claimable yet (media still downloading —
  `media_pending: true`; corrupt `cancelled.json` marker stopping all
  claiming, see [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md) §7).
- **Diagnose:** `--check` reports `pending`; inspect the request file for
  `media_pending`; look for `cancelled.json.corrupt_marker`; check the
  hook's last result for an error wake.
- **Fix:** enable the hook; resolve the named error; for the corrupt
  marker follow the fail-closed procedure — do not just delete it.
  Remember a real worker wake from this hook is not yet verified
  end-to-end; if claiming works (claim file appears) but no worker
  starts, that is a Muse runtime behaviour to report, not something to
  paper over.

## Worker wakes but no reply arrives in Telegram

- **Cause:** worker did not write `queue/replies/<id>.json` (or wrote it
  non-atomically), request was cancelled (file vanished — worker must
  write nothing), reply parked in `queue/failed/` (foreign chat,
  attachment outside `outbox/`, permanent Telegram error, ambiguous
  outcome), or delivery is retrying a transient failure.
- **Diagnose:** check `queue/replies/`, `queue/failed/` and the delivery
  lines in `daemon.log`; `/status` shows retrying/failed counts. An
  ambiguous park means Telegram may already have accepted the send —
  check the chat before any resend.
- **Fix:** per [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md) §6. Never bulk-resend
  ambiguous parks. Delivery is neither exactly-once nor at-least-once.

## Duplicate replies

- **Cause:** lease expiry (worker did not touch its claim; Muse lease is
  900 s, so this means a very long or stuck worker), two pollers on one
  token (`409 Conflict` in `daemon.log`), or a manual replay/resend.
- **Diagnose:** `daemon.log` for 409s; claim file mtimes in
  `queue/claims/`; confirm only one hook and one daemon exist for this
  token, and no other install uses it.
- **Fix:** stop the duplicate poller/hook; keep exactly one
  `telegram-queue-wake` hook. Do not shorten the lease to "fix" slowness
  — that trades duplicates for faster crash recovery.

## `409 Conflict` in the log

- **Cause:** the same bot token is polling somewhere else (another
  install, a forgotten test daemon, a production bot reused here).
- **Diagnose:** identify every place the token is configured. This is
  exactly why first tests use a dedicated test bot, never
  `@utra_muse_bot` or any production token.
- **Fix:** stop all but one poller. If the token was shared beyond your
  control, revoke it with @BotFather and issue a new one.

## Hook errors every poll / error wake received

- **Cause:** invalid config, missing checkout (`BRIDGE_DIR` wrong),
  daemon failing to start (exit 78: config/token/state; exit 75:
  transient).
- **Diagnose:** the wake payload carries `bridge_error`; the worker
  prompt tells the worker to report it, not touch the queue. Run
  `--check` and read `daemon.log`.
- **Fix:** fix the named cause, dry-run, re-enable. Error wakes are
  rate-limited to 1 per 30 min; between wakes the hook stays `silent`
  with the error in its result — check there, not just in chat.

## Dry run claims something / has side effects

- **Cause:** the adapter's dry-run branch was edited away, or the
  registered script is not the current `hooks/muse-hook.sh`. Muse dry
  runs do **not** isolate script state (`VERIFIED_OFFICIAL`), so a
  claiming script really claims during dry run.
- **Diagnose:** compare the registered script with
  `hooks/muse-hook.sh`; it must branch on the dry-run flag and run only
  `--check`.
- **Fix:** re-register the verbatim script, dry-run again, confirm
  `silent` + "dry-run check ok" + no new claim file before enabling.

## Daemon keeps dying / restarting

- **Cause:** crash loop on a config/token/state error (exit 78 is
  deliberately not restart-looped by supervisors, but the Muse hook
  revives on every poll — a fatal config therefore retries every 5 s and
  logs each time), revoked token (5× 401/404 → exit 78), corrupt
  `state.json` (quarantined, exit 78).
- **Diagnose:** `daemon.log` exit reason; `status.json` fatal error;
  look for `state.json.corrupt-<ts>`.
- **Fix:** disable the hook to stop the retry loop, fix the cause
  ([RECOVERY_GUIDE.md](RECOVERY_GUIDE.md) §1/§3), `--check`, dry-run,
  re-enable.

## Network unreachable / Telegram API errors

- **Cause:** VM egress problem, Telegram outage, or rate limiting
  (`429` with `retry_after`, honoured in full — waiting is correct).
- **Diagnose:** `status.json` last poll error; outbound connectivity from
  the VM to `api.telegram.org` was verified on 2026-12-25 (an invalid
  token correctly returned HTTP 404, i.e. the connection works), so a
  total failure is a change worth reporting, not an expected state.
- **Fix:** wait out 429/outages (transient delivery retries are durable,
  default budget 60 attempts / 24 h); if egress is broken, that is a
  platform issue — the bridge cannot route around it.

## Bridge stopped after UI closed / PC off / logout

- **Cause:** unknown — operation with the PC off is documented
  ("Jobs run whether the user's app is closed or their phone is off",
  `~/docs/chat/scheduling-and-watching.md:55-57`) but **not yet observed**
  for this bridge; logout/sleep/VM-stop behaviour is `UNVERIFIED`.
- **Diagnose:** on return, check hook state/last result, `status.json`
  heartbeat ages and `daemon.log` timestamps to see when polling stopped
  and whether it resumed by itself.
- **Fix:** re-enable the hook if needed; record the observation honestly
  in [MUSE_TEST_MATRIX.md](MUSE_TEST_MATRIX.md) terms — do not claim
  24/7 operation from documentation alone.

## Inline queries get empty answers

- **Cause:** `inline_mode: "disabled"` is the default in this branch.
  Strangers get empty answers in every mode.
- **Fix:** only if you deliberately want inline answers, set
  `"echo"` or `"queue"` in `config.json` and restart the daemon (disable
  hook, stop daemon, re-enable hook). Read the inline risk note in
  [MUSE_SECURITY.md](MUSE_SECURITY.md) first.
