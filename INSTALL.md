# Install

> **Verification status.** Real Windows and live Telegram end-to-end
> behaviour have **not** been tested in the development environment for this
> project. Treat the Windows/Task Scheduler path below as a design to verify
> on your own machine, and verify the live bot flow (message in → worker
> wakes → reply arrives, without opening the agent app) on your own
> account before relying on it. Neither exactly-once nor at-least-once
> delivery is guaranteed
> (see [ARCHITECTURE.md](ARCHITECTURE.md#delivery-semantics)).

## Prerequisites

- Python **3.11 or newer**.
- Install the pinned dependency with `python -m pip install -r requirements.txt`.
  It is required by the versioned storage-encryption module even when
  encryption is disabled.
- Linux supervisor path: **systemd 240+** (user manager) for
  `scripts/linux/install.sh`, or cron for the keepalive-only variant.
  macOS: daemon + hook run as plain Python (POSIX locking); there is no
  launchd installer -- schedule the keepalive yourself.
- Windows supervisor path: **Windows 10 22H2 (build 19045+) or Windows
  11** and a real Python 3.11+ from python.org (the Microsoft Store
  `python.exe` stub is detected and rejected by the installer).
- A Telegram bot created with [@BotFather](https://t.me/BotFather), and your
  numeric Telegram user id (a number, not your username).
- An agent runtime that can run a hook every 5 seconds, parse one JSON
  object from its stdout, and wake a worker only when `"wake": true`
  (or an equivalent scheduler, see below). **Muse Secure VM
  is a separate path** with its own contract (`silent`/`wake`, no
  `WAKE_CMD`, no vault — see "Muse Secure VM" below and
  [MUSE_SETUP.md](MUSE_SETUP.md)).
- **One poller per bot token.** Never run the same token in two checkouts,
  two runtimes, or a laptop plus a server at the same time: Telegram returns
  `409 Conflict`, offsets fight, and messages are lost or duplicated. Create
  a separate bot per install.

## Muse Secure VM (separate path)

If you are installing inside a Muse Secure VM, do **not** follow the
generic hook/keepalive steps below. The Muse deployment is:

1. `bash scripts/muse/install-muse.sh --allowed-user-id <NUMERIC_ID>`
   (idempotent; creates/backups `config.json`, locks it 0600, creates
   queue/outbox 0700, validates read-only).
2. Put a **dedicated** bot's token in `config.json` yourself (never a
   production token, never pasted into chat). Hooks run without secrets
   and no vault/secret injection for the daemon is verified — this is an
   accepted limitation, see [MUSE_SECURITY.md](MUSE_SECURITY.md).
   `inline_mode` stays `"disabled"` by default.
   `hook_interval_seconds` in config is **display-only** here; the hook's
   `poll_interval_secs` (5) is authoritative.
3. Register the hook through chat (UI registration is not documented):
   id `telegram-queue-wake`, script = contents of `hooks/muse-hook.sh`
   (inline Bash), prompt = `hooks/muse-worker-prompt.md` verbatim,
   `poll_interval_secs=5`, `script_timeout_secs=60`. It starts disabled.
   There is **no `WAKE_CMD`** and no keepalive/cron in this deployment:
   every 5 s poll revives the daemon and claims at most one request
   (`MAX_WORKERS=1`, `LEASE=900`); idle polls end `silent`.
4. Dry-run before enabling (must report the read-only check, claim
   nothing; Muse dry runs do not isolate script state, hence the
   adapter's read-only dry-run branch), then enable and first-test with
   the dedicated test bot only.

Full walkthrough with expected output: [MUSE_SETUP.md](MUSE_SETUP.md).
Verified so far in a Secure VM (2026-12-25): hook registration disabled,
dry run `silent` with no claim, workspace visible from the hook,
Telegram egress, detached-process survival. Not verified: real worker
wake, live Telegram end-to-end, PC-off operation, VM restart recovery
([MUSE_TEST_MATRIX.md](MUSE_TEST_MATRIX.md),
[MUSE_LIMITATIONS.md](MUSE_LIMITATIONS.md)).

## 1. Configure

Copy the example config and the attachment folder:

```bash
cp config.example.json config.json
mkdir -p outbox
chmod 600 config.json        # Linux/macOS; on Windows install-task.ps1
                             # restricts the folder ACL instead (chmod is
                             # not an ACL there)
```

Then edit `config.json`:

For encrypted queue/history storage, generate a random key and inject it
through the daemon's protected environment as `BRIDGE_STORAGE_KEY` (base64
of 32 random bytes). Only then set `storage_encryption_enabled` to `true`.
Do not store the key in `config.json` or the Muse workspace. Migration starts
after the daemon obtains its single-instance lock and proceeds atomically
per file; keep a backup and do not disable encryption after migration without
an explicit decrypt/export procedure. See [SECURITY.md](SECURITY.md#encrypted-storage-opt-in-version-1)
for exact coverage and limitations.

- `allowed_user_ids`: your numeric id as a **JSON number**, e.g.
  `[111222333]`. A string (`"111222333"`) is rejected, and the example value
  `123456789` must be replaced with your own id.
- `allowed_chat_ids`: leave `[]` for private chats only, or list the exact
  group/forum chat ids the bot may serve. Empty never means "any group".
- Token: prefer keeping it out of the file entirely — store it in your
  runtime's secure vault / secret store and inject it as the
  `TELEGRAM_BOT_TOKEN` environment variable for both the daemon and the
  hook/keepalive. **Exception — Muse Secure VM:** hooks run without
  secrets and there is no verified vault/secret-injection path for the
  daemon, so the token lives in `config.json` (0600, folder 0700) as an
  explicitly accepted limitation (a same-user worker can read it; use a
  dedicated bot — see [MUSE_SECURITY.md](MUSE_SECURITY.md)). If you do put it in `config.json` (`bot_token`), replace
  the placeholder completely and keep the file private (`chmod 600` /
  restricted ACL); it is plaintext on disk and must never be committed.
- `attachment_root` (default `outbox`): copy files you want the worker to
  send into this folder first; attachments outside it are refused.
- Everything else has a working default; see the table in
  [README.md](README.md#configuration). The keys most people touch:
  `max_workers` (2), `lease_seconds` (300), `hook_interval_seconds` (5),
  `history_limit`/`history_char_cap` (4/600), the retention days,
  `album_debounce_ms`/`album_max_items` (1200/10),
  `edited_message_mode` (`"ignore"`), `inline_mode` (`"disabled"` by
  default; `"echo"`/`"queue"` are opt-in),
  `inline_answer_timeout_seconds` (8), `streaming_enabled` /
  `draft_can_stop` (both `true`), `store_raw_updates` (`false`).

Startup validation is strict: malformed JSON, a placeholder/missing token,
an empty or non-integer allowlist, or an out-of-range value makes the daemon
and the hook stop with a clear stderr message and claim nothing. If the bot
is silent, read `daemon.log` and the hook output first.

## 2. Smoke-test the daemon once

Run it in the foreground, message the bot, and confirm a request file appears
in `queue/requests/`. Stop it with Ctrl+C. From here on the hook/keepalive
starts the daemon; do not leave a second manual copy running.

```bash
python3 daemon.py            # Linux
py daemon.py                 # Windows (or: python daemon.py)
```

The daemon takes a single-instance lock (`daemon.instance.lock`): `fcntl`
locking on POSIX, `msvcrt` byte-range locking on Windows. After taking
the lock it records its pid + start time in `daemon.instance.lock` (JSON)
and `daemon.pid`, and atomically maintains `status.json` (per-thread
heartbeats, last poll ok/error, queue counters, pid/uptime/version/
offset -- no secrets). A second daemon in the same folder exits with
code **78** instead of double-polling Telegram; config/token/state
problems also exit 78 so a supervisor does not restart-loop them (fix
the cause, then start it again). Transient startup failures exit 75.

## 3. Register the 5-second wake hook

The hook is the only thing that claims requests and wakes workers. It must
run every `hook_interval_seconds` (default 5), read the single JSON object
the hook script prints, wake **no** worker on `{"wake": false}` (zero idle
tokens), and wake one worker with `instruction` + `request_ids` on
`{"wake": true, ...}`.

The hook implementation is `hooks/queue_wake.py` — portable Python
(standard library only; `msvcrt` locking on Windows, `fcntl` on POSIX).
`hooks/queue-wake.sh` is a thin Linux/macOS wrapper around it. Register
**one** of them, never both for the same bot token.

### Linux

Register a hook in your agent runtime that runs every 5 seconds
(Muse Secure VM does not use this generic path — see the Muse section
above):

```bash
BRIDGE_DIR=/path/to/telegram-muse-bridge \
  bash /path/to/telegram-muse-bridge/hooks/queue-wake.sh
# equivalently: python3 /path/to/telegram-muse-bridge/hooks/queue_wake.py
```

with `TELEGRAM_BOT_TOKEN` injected from your secret store if the token is
not in `config.json`. `hooks/hook-definition.example.json` is a template
describing these semantics — it is not itself a registration; transcribe it
into your runtime's format.

There is no `WAKE_CMD` mode: a runtime must consume the single JSON
object on stdout (or, on Muse, use `hooks/muse-hook.sh`, whose wake
path is the hook `silent`/`wake` contract). Register exactly one wake
path — two paths wake two workers for one claim.

### Windows

Register the same hook in your agent runtime, running the portable Python
entry point directly every 5 seconds:

```powershell
py C:\path\to\telegram-muse-bridge\hooks\queue_wake.py
```

It claims with the same `max_workers` / `lease_seconds` rules, prints the
same single JSON object, and `{"wake": false}` must wake nobody. The daemon
and hook use `msvcrt` byte-range locking on Windows. This path is
**untested on real Windows** in the development environment; verify
claiming, lease expiry and single-instance behaviour on your machine
before trusting it.

## 4. Install the second keepalive layer

The daemon does not sleep on its own; the agent runtime environment does.
Two layers keep the bridge alive:

1. The 5-second hook revives a dead daemon or one whose heartbeat is stale.
2. An independent **5-minute keepalive** revives the daemon even if the
   hook/runtime slept or restarted. It runs with `--keepalive-only`: it
   **never claims a request** (a claiming keepalive would hold the 300 s
   lease, discard the wake, and delay or eat the reply).

A Telegram message alone cannot wake a sleeping machine/environment; after a
sleep/restart the first message waits for the next keepalive (about 5
minutes) and is then processed normally.

### Linux: systemd (recommended) or cron

With systemd, use the installer -- it renders the units in
`scripts/linux/` with correct escaping (paths with spaces/`%`/`$`),
adds `ReadWritePaths` for an external `queue_dir`/`attachment_root`,
refuses a token env file wider than mode 0600, and enables the daemon
service plus the keepalive timer:

```bash
bash scripts/linux/install.sh       # add --no-start to only enable
loginctl enable-linger "$USER"      # optional: run at boot, pre-login
```

The daemon unit is `Type=notify` with `WatchdogSec=420`: the daemon
pings the watchdog only while its poller, delivery and sweeper
heartbeats are all fresh, so a hung thread makes systemd restart it.
`Restart=on-failure` + `RestartPreventExitStatus=78` +
`StartLimitBurst=5` stop crash loops (after fixing the cause:
`systemctl --user reset-failed telegram-muse-bridge.service`).
Token: `TELEGRAM_BOT_TOKEN` in
`~/.config/telegram-muse-bridge/env` (create it yourself, `chmod 600`)
or `bot_token` in `config.json`. Uninstall:
`bash scripts/linux/install.sh --uninstall` (config/queue/logs untouched).

**Ownership rule:** with the systemd service owning the daemon, the
wake hook (section 3) must run with `--daemon-managed`:

```bash
python3 /path/to/telegram-muse-bridge/hooks/queue_wake.py --daemon-managed
```

A stale daemon is then killed (identity verified from
`daemon.instance.lock`) for systemd to restart; the hook never spawns
a second poller. The keepalive timer already passes `--daemon-managed`.

Without systemd, cron can run the keepalive and the hook owns the
daemon (no `--daemon-managed`): adapt `hooks/keepalive.cron.example`
(explicit `PATH`, output appended to `keepalive.log`, token supplied
via the environment if not in config):

```cron
*/5 * * * * BRIDGE_DIR=/path/to/telegram-muse-bridge bash /path/to/telegram-muse-bridge/hooks/queue-wake.sh --keepalive-only >>/path/to/telegram-muse-bridge/keepalive.log 2>&1
```

(`hooks/keepalive.py` is the same keepalive with `--keepalive-only`
forced; either entry point is fine for cron/systemd/Task Scheduler.
Rotate `keepalive.log` yourself in the cron variant.)

### Windows: Task Scheduler

Use the installer (current user, no admin needed):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\windows\install-task.ps1 -Start
```

It registers the daemon task (at logon, restarts on failure --
RestartInterval 1 minute is the Task Scheduler minimum) and the
5-minute keepalive task (`hooks/keepalive.py --daemon-managed`, log
rotated at 1 MB), resolves a real Python 3.11+ (Microsoft Store stub
rejected), checks Windows 10 22H2/11, and restricts the bridge folder
ACL to you + SYSTEM, verified afterwards (`-SkipAclHardening` opts
out, e.g. if your runtime runs as another user). The wake hook must
also take `--daemon-managed`:

```powershell
py C:\path\to\telegram-muse-bridge\hooks\queue_wake.py --daemon-managed
```

**Limitation:** both tasks use Interactive logon -- the daemon runs
only while you are logged on, not before logon or after logoff.
Running without logon would require storing your Windows password
with Task Scheduler, which the installer deliberately does not do.
The keepalive repetition expires 10 years after install (printed at
install time); re-run the installer before then to renew. A daemon
exit 78 (config/token/another instance) is mapped to success by
`run-daemon.ps1` so the task does not restart-loop; fix the cause
(`daemon.log` / `status.json`) and start the task manually.

Token: the `TELEGRAM_BOT_TOKEN` **user** environment variable
(preferred) or `bot_token` in `config.json`. Both are plain text --
the user variable lives in `HKCU\Environment` in the registry,
readable by any process running as you. For a stronger option keep
the token in Windows Credential Manager / DPAPI and have your
runtime inject `TELEGRAM_BOT_TOKEN` at launch; the bridge does not
read Credential Manager itself (see [SECURITY.md](SECURITY.md)).

Uninstall: `scripts\windows\uninstall-task.ps1` (removes both tasks
and stops the verified daemon process; config/queue/logs/ACL/token
variable untouched). Again: untested on real Windows here -- confirm
the task actually revives a killed daemon and that a second copy
does not start.

## 5. Verify end to end

1. Without opening the agent app, send the bot a plain message. A request
   appears in `queue/requests/`, a worker wakes within about one hook
   interval, and the reply arrives in Telegram.
2. Send `/status`, `/help`, `/start`; send `/rich` followed by text (or as a
   reply) and check the Rich rendering; start a long task and `/cancel` it.
3. Send an album of several photos: it should arrive as one request.
4. Kill the daemon and wait: the hook (or, with the runtime closed, the
   5-minute keepalive) should revive it, and the next message should be
   answered.
5. Message the bot from a non-allowlisted account: it must get no service,
   and an inline query from it must get an empty answer.

If any step fails, check `daemon.log`, `status.json`, the hook output and
`keepalive.log` before changing config — validation and allowlist
failures are logged explicitly. Corrupt state/queue files, dead letters,
ambiguous delivery parks and backup/restore are covered in
[RECOVERY_GUIDE.md](RECOVERY_GUIDE.md); do not hand-edit state files under
a running daemon, and never run a second poller with the same token to
debug.

## Uninstall

Remove the wake hook, the keepalive cron/systemd timer/Task Scheduler task,
stop the daemon, then delete the folder. Revoke the bot token with
@BotFather if the install is being retired, and remember the queue, history
and media are plaintext — delete or encrypt any backups you made.
