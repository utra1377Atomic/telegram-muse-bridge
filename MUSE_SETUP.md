# Muse Secure VM setup

Step-by-step install of telegram-muse-bridge inside a Muse **Secure VM**,
where the Muse hook owns the daemon. Read
[MUSE_LIMITATIONS.md](MUSE_LIMITATIONS.md) and
[MUSE_SECURITY.md](MUSE_SECURITY.md) first: live Telegram end-to-end and a
real worker wake from the bridge hook have **not** been tested yet, and
neither exactly-once nor at-least-once delivery is guaranteed.

Evidence labels used across the Muse docs: `VERIFIED_OFFICIAL` (stated in
the official Muse docs under `~/docs`), `VERIFIED_RUNTIME` (actually
observed in a Secure VM on 2026-12-25), `UNVERIFIED`, `BLOCKED`,
`NOT_SUPPORTED`. The full table is
[MUSE_RUNTIME_COMPATIBILITY.md](MUSE_RUNTIME_COMPATIBILITY.md); test
evidence is [MUSE_TEST_MATRIX.md](MUSE_TEST_MATRIX.md).

## Architecture in one paragraph

There is no separate keepalive/cron in the Muse deployment. The Muse hook
polls every 5 seconds; each poll runs `hooks/muse-hook.sh`, which revives a
dead/stale daemon and claims at most **one** request
(`MAX_WORKERS=1`, lease `LEASE=900` seconds). Idle polls end `silent` and
wake no worker (zero idle tokens); a claimed request ends `wake` with
`request_ids` + `instruction`, and the worker follows the fixed prompt in
`hooks/muse-worker-prompt.md`. Because every poll can revive the daemon, a
dead daemon is restarted within one poll interval as long as the hook is
enabled — no second keepalive layer is needed, and none should be added
for this deployment.

## 0. Prerequisites

- A Muse account whose VM is a **Secure VM** (this guide was verified
  against that type only; a Confidential VM is a different product and is
  not covered).
- A **dedicated** Telegram bot for this install, created with @BotFather.
  Never reuse a production bot token here — in particular never the token
  of an already-running bridge bot such as `@utra_muse_bot`: one poller
  per token, or Telegram returns `409 Conflict` and messages are lost or
  duplicated. First tests must use a separate test bot (step 6).
- Your numeric Telegram user id (a number, not your username).
- Python 3.11+ in the VM (standard library only; no packages to install).

## 1. Get the code into the workspace

Home/workspace files persist between conversations
(`VERIFIED_OFFICIAL`, `~/docs`). Put the checkout at the default path the
adapter expects, or set `BRIDGE_DIR` in the hook script:

```bash
mkdir -p ~/workspace
# clone or copy the repository to:
#   ~/workspace/telegram-muse-bridge
ls ~/workspace/telegram-muse-bridge/daemon.py
```

Expected output: the path to `daemon.py`. If it is missing, the checkout is
not in place; the installer in step 2 will refuse to continue.

## 2. Run the installer

```bash
cd ~/workspace/telegram-muse-bridge
bash scripts/muse/install-muse.sh --allowed-user-id <YOUR_NUMERIC_ID>
```

What it does (idempotent; safe to re-run): backs up an existing
`config.json` to `config.json.bak.<timestamp>` and never overwrites it,
otherwise creates it from `config.example.json`; locks it to mode `0600`;
sets `allowed_user_ids` only if it still holds the example/empty value;
creates `queue/{requests,replies,claims,outbound,failed,media,drafts}` and
`outbox/` at `0700`; then runs a read-only validation check.

Expected output on a fresh install ends with the validation result and
"Next steps". On the very first run the check is expected to **fail** until
you put a real token in `config.json` (step 3) — the placeholder token is
rejected by design. Fix the config and re-run; the re-run must not clobber
your edits.

Useful variants:

```bash
bash scripts/muse/install-muse.sh --check      # read-only validation only
bash scripts/muse/install-muse.sh --uninstall  # prints manual stop steps,
                                               # deletes nothing
```

## 3. Put the token in `config.json` (accepted limitation)

Muse hooks run **without secrets/credentials** (`VERIFIED_OFFICIAL`), and
there is no verified official way to inject a secret into a long-lived
daemon in the VM (`BLOCKED` — see
[MUSE_RUNTIME_COMPATIBILITY.md](MUSE_RUNTIME_COMPATIBILITY.md)). A secret
must never be placed in the hook script, a systemd unit, an env file, or a
log (`VERIFIED_OFFICIAL`). Therefore, in this deployment the bot token
lives in `config.json` (`bot_token`), mode `0600`, inside the bridge
folder at `0700`.

This is an **explicitly accepted limitation**, not a vault: the worker
and the daemon run as the **same OS user**, so any same-user process —
including a woken worker — **can read that token file**. The worker
prompt forbids revealing it and attachments of bridge files are
hard-denied, but those are policy/code barriers, **not a hard security
boundary**, especially against prompt injection. Therefore: use only a
dedicated separate bot; **never put `@utra_muse_bot`'s token in this
environment**; never send sensitive information through this bot; keep
the outbox free of confidential files; and never paste the token into
any chat — enter it yourself directly in `config.json` inside the
Secure VM. Do not mistake this documented limitation for full
security. See [MUSE_SECURITY.md](MUSE_SECURITY.md) before proceeding.

Edit `config.json` yourself (do not paste the token into a chat):

- `bot_token`: the dedicated bot's token, placeholder fully replaced.
- `allowed_user_ids`: `[<your numeric id>]` as JSON numbers.
- `allowed_chat_ids`: leave `[]` (private chats only).
- `inline_mode`: leave `"disabled"` (the default) unless you deliberately
  want inline answers; see [MUSE_SECURITY.md](MUSE_SECURITY.md).
- `hook_interval_seconds` is **display-only** in the Muse deployment: the
  real interval is the hook's `poll_interval_secs` (step 4). Changing the
  config value does not change polling.
- `max_workers`/`lease_seconds` in config are overridden by the adapter's
  `MAX_WORKERS=1` / `LEASE=900` for claiming.

Then re-run the check:

```bash
bash scripts/muse/install-muse.sh --check
```

Expected: a JSON/object result reporting the bridge as valid with
`pending` count and daemon liveness, exit code 0, and **no claim created
and no daemon started** — `--check` is read-only. A placeholder token or a
non-integer/empty allowlist fails loudly with exit code 2 and an `error`
field; fix the config, do not work around the validation.

## 4. Register the hook (through chat, not the UI)

Manual hook registration from the UI is not documented
(`VERIFIED_OFFICIAL`); registration is done through the agent/chat path
(the hooks tools). Ask Muse in chat to register the hook with exactly
these parameters:

| Parameter | Value |
|---|---|
| `id` | `telegram-queue-wake` |
| script | the **contents** of `hooks/muse-hook.sh` (inline Bash; Muse hooks take an inline script, not a path) |
| `prompt` | the contents of `hooks/muse-worker-prompt.md`, verbatim |
| `poll_interval_secs` | `5` (the minimum allowed) |
| `script_timeout_secs` | `60` (maximum allowed is 600; 60 is ample for claim+revive) |

Contract facts (`VERIFIED_OFFICIAL`): the script must
`source "$HATCH_HOOK_RUNTIME"` and end every run with exactly one
`silent` or `wake` decision; a newly added hook starts **disabled**;
hook state lives under `~/hooks/state`. The adapter already implements
this contract — do not edit the script contents while registering, except
`BRIDGE_DIR` if your checkout is not at the default path.

Expected result: the hook exists and is **disabled**. Nothing polls,
claims, or wakes yet. If Muse reports different parameters than the table
above, stop and correct them before continuing.

## 5. Dry-run before enabling

Ask Muse to dry-run the hook (`hooks.dry_run`) **before** enabling it.

Expected result: `silent` with a "dry-run check ok" message containing the
read-only check output (pending count, daemon liveness). The adapter
detects the dry run and runs only `--check`: it claims nothing, spawns
nothing, kills nothing.

Important (`VERIFIED_OFFICIAL`): a Muse dry run does **not** isolate
script state — whatever the script writes, it really writes. That is why
the adapter's dry-run branch is read-only by construction; do not remove
that branch. This behaviour was exercised for real on 2026-12-25: a
harmless test hook was registered disabled, dry-run succeeded and could
see the workspace, and the adapter against a temporary test queue with a
fake token dry-ran to `silent` with `pending=1` and **no claim created**;
the hook and test data were then removed (`VERIFIED_RUNTIME`).

If the dry run reports a check failure, fix `config.json` (token,
allowlist) and dry-run again. Do not enable a hook whose dry run fails.

## 6. First live test — dedicated test bot only

> Live Telegram end-to-end is **NOT TESTED** for this deployment. This
> step is how you test it; treat the first run as an experiment, not a
> production launch.

1. Confirm the token in `config.json` belongs to your **separate test
   bot**, not to any production bot (especially not `@utra_muse_bot`).
   If in doubt, stop: check the bot identity with `getMe` using the token
   from the file, without printing the token (procedure in
   [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md) §12).
2. Ask Muse to enable the hook (`hooks.enable`).
3. Expected: within one poll (~5 s) the hook revives/starts the daemon;
   idle polls stay `silent`. `status.json` in the bridge folder appears
   and shows fresh heartbeats and queue counters, with no message content
   and no secret.
4. From the allowlisted account, send the test bot a plain message.
   Expected: a request file appears in `queue/requests/`, the next poll
   claims it and wakes one worker, the worker writes
   `queue/replies/<id>.json`, and the reply arrives in Telegram.
   (A real wake of a worker by this hook is exactly the part not yet
   verified — record what actually happens.)
5. Send `/status` and `/help`; message from a non-allowlisted account and
   confirm it gets no service.
6. Kill the daemon process and wait one poll interval: the hook should
   revive it. (Detached processes surviving shell exit was verified with
   `setsid`, PPID 1, on 2026-12-25; daemon revival by the enabled bridge
   hook specifically is `UNVERIFIED` until you observe it here.)

If any step fails, disable the hook first, then work through
[MUSE_TROUBLESHOOTING.md](MUSE_TROUBLESHOOTING.md). Never debug by running
a second poller with the same token.

## 7. Closing the UI / turning the PC off

Official docs state: "Your computer stays on. Jobs run whether the user's
app is closed or their phone is off" (`VERIFIED_OFFICIAL`,
`~/docs/chat/scheduling-and-watching.md:55-57`), and hook/cron are
polling mechanisms, not live connections. So, per documentation, you may
close the Muse UI and shut down your PC and the hook keeps polling in the
VM.

Honest status: operation with the PC actually off, behaviour on logout,
VM sleep/stop, and any 24/7 guarantee are `UNVERIFIED` — they have not
been observed in practice for this bridge. Do not rely on the bridge for
anything time-critical until you have personally observed it answering
with the UI closed and the PC off. See
[MUSE_LIMITATIONS.md](MUSE_LIMITATIONS.md).

## 8. Stopping / uninstalling

```bash
bash scripts/muse/install-muse.sh --uninstall
```

This prints the manual steps and deletes nothing: ask Muse to disable
(or remove) hook `telegram-queue-wake`, stop the daemon (verify the pid in
`daemon.pid` is really `daemon.py` before killing it), and delete the
bridge folder yourself when you are sure. Revoke the bot token with
@BotFather if the install is retired or the token may have leaked. The
queue, history and media are plaintext — treat backups accordingly.
