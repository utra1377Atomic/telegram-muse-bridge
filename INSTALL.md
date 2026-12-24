# Install

> **Verification status.** Real Windows and live Telegram end-to-end
> behaviour have **not** been tested in the development environment for this
> project. Treat the Windows/Task Scheduler path below as a design to verify
> on your own machine, and verify the live bot flow (message in → worker
> wakes → reply arrives, without opening the agent app) on your own
> account before relying on it. Exactly-once delivery is not guaranteed
> (see [ARCHITECTURE.md](ARCHITECTURE.md#delivery-semantics)).

## Prerequisites

- Python 3.10 or newer. No third-party packages: the daemon uses only the
  standard library.
- A Telegram bot created with [@BotFather](https://t.me/BotFather), and your
  numeric Telegram user id (a number, not your username).
- An agent runtime that can run a hook every 5 seconds, parse one JSON
  object from its stdout, and wake a worker only when `"wake": true`
  (Muse hooks, or an equivalent scheduler + `WAKE_CMD`, see below).
- **One poller per bot token.** Never run the same token in two checkouts,
  two runtimes, or a laptop plus a server at the same time: Telegram returns
  `409 Conflict`, offsets fight, and messages are lost or duplicated. Create
  a separate bot per install.

## 1. Configure

Copy the example config and the attachment folder:

```bash
cp config.example.json config.json
mkdir -p outbox
chmod 600 config.json        # Linux/macOS; on Windows restrict the ACL instead
```

Then edit `config.json`:

- `allowed_user_ids`: your numeric id as a **JSON number**, e.g.
  `[111222333]`. A string (`"111222333"`) is rejected, and the example value
  `123456789` must be replaced with your own id.
- `allowed_chat_ids`: leave `[]` for private chats only, or list the exact
  group/forum chat ids the bot may serve. Empty never means "any group".
- Token: prefer keeping it out of the file entirely — store it in your
  runtime's secure vault / secret store and inject it as the
  `TELEGRAM_BOT_TOKEN` environment variable for both the daemon and the
  hook/keepalive. If you do put it in `config.json` (`bot_token`), replace
  the placeholder completely and keep the file private (`chmod 600` /
  restricted ACL); it is plaintext on disk and must never be committed.
- `attachment_root` (default `outbox`): copy files you want the worker to
  send into this folder first; attachments outside it are refused.
- Everything else has a working default; see the table in
  [README.md](README.md#configuration). The keys most people touch:
  `max_workers` (2), `lease_seconds` (300), `hook_interval_seconds` (5),
  `history_limit`/`history_char_cap` (4/600), the retention days,
  `album_debounce_ms`/`album_max_items` (1200/10),
  `edited_message_mode` (`"ignore"`), `inline_mode` (`"echo"`),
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
locking on POSIX, `msvcrt` locking on Windows. A second daemon in the same
folder exits instead of double-polling Telegram.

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

Register a hook in your agent runtime (on Muse: the hooks tools/UI) that
runs every 5 seconds:

```bash
BRIDGE_DIR=/path/to/telegram-muse-bridge \
  /path/to/telegram-muse-bridge/hooks/queue-wake.sh
# equivalently: python3 /path/to/telegram-muse-bridge/hooks/queue_wake.py
```

with `TELEGRAM_BOT_TOKEN` injected from your secret store if the token is
not in `config.json`. `hooks/hook-definition.example.json` is a template
describing these semantics — it is not itself a registration; transcribe it
into your runtime's format.

For a runtime without JSON-stdout hooks, set `WAKE_CMD` instead (e.g.
`WAKE_CMD='my-wake --flag'`): the same JSON is piped to that command on
stdin, and if the command fails the claims are released. Never enable both
wake paths at once — that wakes two workers for one claim.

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

### Linux: cron or systemd

Cron: adapt `hooks/keepalive.cron.example` (explicit `PATH`, output appended
to `keepalive.log`, token supplied via the environment if not in config):

```cron
*/5 * * * * BRIDGE_DIR=/path/to/telegram-muse-bridge /path/to/telegram-muse-bridge/hooks/queue-wake.sh --keepalive-only >>/path/to/telegram-muse-bridge/keepalive.log 2>&1
```

(`hooks/keepalive.py` is the same keepalive with `--keepalive-only` forced;
either entry point is fine for cron/systemd/Task Scheduler.)

systemd (user service + timer) equivalent — adjust paths, user and the
token source; do not paste a real token into a unit file that gets shared:

```ini
# ~/.config/systemd/user/telegram-bridge-keepalive.service
[Unit]
Description=Revive Telegram bridge daemon (keepalive only)

[Service]
Type=oneshot
Environment=BRIDGE_DIR=/path/to/telegram-muse-bridge
ExecStart=/path/to/telegram-muse-bridge/hooks/queue-wake.sh --keepalive-only
```

```ini
# ~/.config/systemd/user/telegram-bridge-keepalive.timer
[Unit]
Description=Run Telegram bridge keepalive every 5 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=5min
Unit=telegram-bridge-keepalive.service

[Install]
WantedBy=timers.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now telegram-bridge-keepalive.timer
```

Alternatively run the daemon itself under systemd (`Type=simple`,
`ExecStart=/usr/bin/python3 /path/to/telegram-muse-bridge/daemon.py`,
`Restart=on-failure`) **instead of** letting the hook spawn it — not both.
The wake hook and the keepalive are still required either way: systemd keeps
the daemon alive, but only the hook wakes workers.

### Windows: Task Scheduler

The keepalive entry point is `hooks/keepalive.py`: it forces
`--keepalive-only` no matter what flags it is given, so a scheduled run can
never claim a request. Schedule it every 5 minutes, either with the
provided installer script (`scripts/windows/install-task.ps1`, which also
sets up the daemon task running `scripts/windows/run-daemon.ps1`) or
manually from PowerShell (adjust paths; run as the same user that owns the
bridge folder and its config):

```powershell
$action  = New-ScheduledTaskAction -Execute "py.exe" `
             -Argument "`"C:\path\to\telegram-muse-bridge\hooks\keepalive.py`""
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) `
             -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
             -StartWhenAvailable
Register-ScheduledTask -TaskName "TelegramBridgeKeepalive" `
  -Action $action -Trigger $trigger -Settings $settings
```

If a Task Scheduler daemon task (or systemd service) owns the daemon
instead of the hook spawning it, add `--daemon-managed` to the hook and
keepalive commands: a stale daemon is then killed for the supervisor to
restart, and the hook never spawns one itself — never run both ownership
models at once. `MultipleInstances IgnoreNew` plus the daemon's `msvcrt`
instance lock are what stop two daemons polling the same token. Supply
`TELEGRAM_BOT_TOKEN` through the task's environment / your secret store, or
keep the token only in an ACL-restricted `config.json`. Again: untested on
real Windows here — confirm the task actually revives a killed daemon and
that a second copy does not start.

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

If any step fails, check `daemon.log`, the hook output and `keepalive.log`
before changing config — validation and allowlist failures are logged
explicitly.

## Uninstall

Remove the wake hook, the keepalive cron/systemd timer/Task Scheduler task,
stop the daemon, then delete the folder. Revoke the bot token with
@BotFather if the install is being retired, and remember the queue, history
and media are plaintext — delete or encrypt any backups you made.
