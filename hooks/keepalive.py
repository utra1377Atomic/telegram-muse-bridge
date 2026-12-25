#!/usr/bin/env python3
"""Daemon keepalive for telegram-muse-bridge: revive only, NEVER claim.

Run this from cron, a systemd timer, or Windows Task Scheduler every
few minutes so a dead/wedged daemon comes back even when the agent
runtime (and its 5-second wake hook) is asleep or restarting.

Claiming is exclusively the wake hook's job (queue_wake.py without
--keepalive-only). A keepalive run that claimed a request would hold
its lease, discard the wake, and delay - or silently eat - the reply,
so this wrapper forces keepalive-only mode no matter what flags it is
given. It prints exactly one JSON object, always {"wake": false, ...}.

Examples:
  Linux cron:      */5 * * * * /path/to/bridge/hooks/keepalive.py
  systemd timer:   see scripts/linux/telegram-muse-bridge-keepalive.*
  Windows task:    see scripts/windows/install-task.ps1
  Supervisor owns the daemon (systemd service / Task Scheduler daemon
  task): add --daemon-managed so a stale daemon is killed for the
  supervisor to restart, instead of being spawned from here. Exit
  code is nonzero (with an "error" field) when the managed daemon is
  not running or is stale but cannot be verified/killed.

All other flags (--bridge-dir, --config, ...) are passed through to
queue_wake.py. The bot token comes from TELEGRAM_BOT_TOKEN or
config.json and is never printed. One poller per bot token: never run
the same token in two checkouts/runtimes.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import queue_wake  # noqa: E402


def main(argv=None):
    args = [a for a in (sys.argv[1:] if argv is None else argv)
            if a != "--keepalive-only"]
    # Forced: this entry point must never claim, whatever it was given.
    return queue_wake.main(["--keepalive-only", *args])


if __name__ == "__main__":
    sys.exit(main())
