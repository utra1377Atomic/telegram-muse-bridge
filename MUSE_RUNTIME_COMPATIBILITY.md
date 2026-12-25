# Muse runtime compatibility

Capability table for running telegram-muse-bridge in a Muse **Secure
VM**, with an evidence label per row. Nothing in this file upgrades an
unobserved behaviour into a claim.

Labels:

- `VERIFIED_OFFICIAL` — stated in the official Muse docs (`~/docs`).
- `VERIFIED_RUNTIME` — actually observed in a Secure VM on 2026-12-25
  (harmless test hook + temporary test queue + fake token; hook and test
  data removed afterwards; no production bot touched).
- `UNVERIFIED` — plausible/documented-adjacent but not observed.
- `BLOCKED` — no known supported path today.
- `NOT_SUPPORTED` — explicitly not available / not to be used.

| Capability | Label | Evidence / reference |
|---|---|---|
| Hook script is inline Bash passed to `hooks.add` | `VERIFIED_OFFICIAL` | Muse hook contract, `~/docs` |
| Script must `source "$HATCH_HOOK_RUNTIME"` | `VERIFIED_OFFICIAL` | Muse hook contract, `~/docs`; adapter does this |
| Every run ends with exactly one `silent`/`wake` decision | `VERIFIED_OFFICIAL` | Muse hook contract, `~/docs` |
| `poll_interval_secs` minimum 5 | `VERIFIED_OFFICIAL` | Muse hook contract, `~/docs`; bridge uses 5 |
| `script_timeout_secs` maximum 600 | `VERIFIED_OFFICIAL` | Muse hook contract, `~/docs`; bridge uses 60 |
| New hook starts disabled | `VERIFIED_OFFICIAL` + `VERIFIED_RUNTIME` | Docs; test hook registered disabled 2026-12-25 |
| `dry_run` before `enable` | `VERIFIED_OFFICIAL` + `VERIFIED_RUNTIME` | Docs; dry run succeeded 2026-12-25 |
| Dry run does **not** isolate script state | `VERIFIED_OFFICIAL` | `~/docs`; hence adapter dry-run branch is read-only (`--check`) |
| Hook runs without secrets/credentials | `VERIFIED_OFFICIAL` | `~/docs`; token therefore lives in `config.json` (0600) |
| Hook state under `~/hooks/state` | `VERIFIED_OFFICIAL` | `~/docs` |
| Manual hook registration from the UI | `NOT_SUPPORTED` | Not documented; registration is via agent/chat (`~/docs`) |
| Hook can see workspace files | `VERIFIED_RUNTIME` | Dry run saw the workspace, 2026-12-25 |
| Adapter dry run: `silent`, `pending=1`, no claim created | `VERIFIED_RUNTIME` | Temporary test queue + fake token, 2026-12-25; cleaned up |
| Outbound network to `api.telegram.org` | `VERIFIED_RUNTIME` | Invalid token returned HTTP 404 (connection works), 2026-12-25 |
| Detached process survives shell exit | `VERIFIED_RUNTIME` | `setsid` process alive after shell end, PPID 1, 2026-12-25 |
| Guest systemd state | `VERIFIED_RUNTIME` | `running`, minimal `default.target`; user manager/bus did not work; no system cron — do not build on systemd user units/cron here |
| Home/workspace files persist between conversations | `VERIFIED_OFFICIAL` | `~/docs` |
| "Your computer stays on. Jobs run whether the user's app is closed or their phone is off" | `VERIFIED_OFFICIAL` | `~/docs/chat/scheduling-and-watching.md:55-57` (documentation only; PC-off operation in practice is `UNVERIFIED`, below) |
| Hook/cron are polling, not live connections | `VERIFIED_OFFICIAL` | `~/docs`; bridge poll is 5 s |
| systemd suggested for always-on programs | `VERIFIED_OFFICIAL` | `~/docs`; but see guest-systemd row above |
| Recovery of a custom program after VM replacement guaranteed | `UNVERIFIED` | Docs require a startup path; no guarantee stated (`~/docs`). Bridge startup path = hook poll reviving daemon |
| Secret must not be in hook script / unit / env file / log | `VERIFIED_OFFICIAL` | `~/docs` |
| Secure VM conversation E2EE | `NOT_SUPPORTED` | Secure VM is not E2EE; may be logged/reviewed by Meta (`~/docs`) |
| Confidential VM guarantees on this VM | `NOT_SUPPORTED` | Confidential is a separate product; this VM is Secure (`~/docs`) |
| Real worker wake from the bridge hook | `UNVERIFIED` | Only dry-run `silent` observed; no live wake tested |
| Live Telegram end-to-end (dedicated test bot) | `BLOCKED` | No independent test bot available yet; never test on `@utra_muse_bot` |
| Operation with PC actually off | `UNVERIFIED` | Documented (above) but not observed in practice |
| Behaviour on logout | `UNVERIFIED` | Not observed |
| VM sleep/stop behaviour | `UNVERIFIED` | Not observed |
| 24/7 uptime guarantee | `UNVERIFIED` | No such guarantee verified |
| Definite CPU/RAM quota | `UNVERIFIED` | No authoritative quota established |
| Official secret injection into a long-lived daemon | `BLOCKED` | No verified path; token in `config.json` 0600/0700 is the accepted limitation |
| Real VM restart recovery | `UNVERIFIED` | Not tested; see [MUSE_RECOVERY.md](MUSE_RECOVERY.md) |
| Separate keepalive/cron needed | `NOT_SUPPORTED` | By design: every 5 s hook poll revives the daemon; adding cron/systemd keepalive in this VM is neither needed nor verified to work |
| `WAKE_CMD` wake path in Muse deployment | `NOT_SUPPORTED` | Muse wake is the hook `silent`/`wake` contract via `hooks/muse-hook.sh`; do not combine wake paths |
| Secret vault for the Muse deployment | `NOT_SUPPORTED` | No vault claim is made for Muse; see token row above |

Consequences for the design: daemon owned by the hook
(`MAX_WORKERS=1`, `LEASE=900`), fixed worker prompt
(`hooks/muse-worker-prompt.md`), installer `scripts/muse/install-muse.sh`,
`inline_mode` default `disabled`, outgoing payloads scrubbed,
`actor_trust` marking for non-operator actors, `status.json` without
message content. Delivery: neither exactly-once nor at-least-once;
transient failures retry, ambiguous outcomes park for the operator.
