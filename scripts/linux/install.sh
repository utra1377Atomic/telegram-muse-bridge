#!/usr/bin/env bash
# install.sh - install telegram-muse-bridge as systemd *user* units.
#
#   scripts/linux/install.sh [--bridge-dir DIR] [--python PATH]
#                            [--no-start] [--uninstall]
#
# Installs into ~/.config/systemd/user/:
#   telegram-muse-bridge.service             daemon (Restart=always)
#   telegram-muse-bridge-keepalive.service  revive-only, never claims
#   telegram-muse-bridge-keepalive.timer    every 5 minutes
# then daemon-reload + enable (+ start unless --no-start).
#
# No secret is written anywhere by this script. The bot token comes
# from TELEGRAM_BOT_TOKEN in ~/.config/telegram-muse-bridge/env
# (create it yourself, chmod 600) or bot_token in config.json.
# Exactly one poller per bot token, across all machines/checkouts:
# with these units installed, register the agent wake hook as
#   hooks/queue_wake.py --daemon-managed
# so the hook never spawns a second daemon next to systemd's.
#
# For the daemon to run at boot without you logging in:
#   loginctl enable-linger "$USER"
set -euo pipefail
umask 077

die() { printf 'install.sh: %s\n' "$*" >&2; exit 2; }

BRIDGE_DIR=""
PYTHON_BIN="${BRIDGE_PYTHON:-python3}"
START=1
UNINSTALL=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --bridge-dir) [ "$#" -ge 2 ] || die "--bridge-dir needs a value"
                  BRIDGE_DIR="$2"; shift 2 ;;
    --python)     [ "$#" -ge 2 ] || die "--python needs a value"
                  PYTHON_BIN="$2"; shift 2 ;;
    --no-start)   START=0; shift ;;
    --uninstall)  UNINSTALL=1; shift ;;
    -h|--help)    sed -n '2,27p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *)            die "unknown argument: $1 (see --help)" ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
[ -n "$BRIDGE_DIR" ] || BRIDGE_DIR="$(cd "$SCRIPT_DIR/../.." && pwd -P)"
[ -d "$BRIDGE_DIR" ] || die "bridge dir is not a directory: $BRIDGE_DIR"
BRIDGE_DIR="$(cd "$BRIDGE_DIR" && pwd -P)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNITS="telegram-muse-bridge.service telegram-muse-bridge-keepalive.service telegram-muse-bridge-keepalive.timer"

command -v systemctl >/dev/null 2>&1 \
  || die "systemctl not found; these units need systemd (or use cron + hooks/keepalive.py)"

if [ "$UNINSTALL" -eq 1 ]; then
  # shellcheck disable=SC2086
  systemctl --user disable --now $UNITS 2>/dev/null || true
  for unit in $UNITS; do rm -f "$UNIT_DIR/$unit"; done
  systemctl --user daemon-reload
  echo "Removed user units from $UNIT_DIR."
  echo "config.json, queue, logs and any env file were left untouched."
  exit 0
fi

[ -f "$BRIDGE_DIR/daemon.py" ] || die "daemon.py not found in $BRIDGE_DIR"
[ -f "$BRIDGE_DIR/hooks/keepalive.py" ] \
  || die "hooks/keepalive.py not found in $BRIDGE_DIR"
[ -f "$BRIDGE_DIR/config.json" ] \
  || die "config.json missing in $BRIDGE_DIR - copy config.example.json to config.json and edit it first"

PYTHON_PATH="$(command -v "$PYTHON_BIN" || true)"
[ -n "$PYTHON_PATH" ] || die "Python not found: $PYTHON_BIN (install Python 3.11+ or pass --python)"
"$PYTHON_PATH" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' \
  || die "Python >= 3.10 required, got $("$PYTHON_PATH" --version 2>&1)"

# Token presence check only (env file, environment, or config.json);
# the value is never printed. Warn, don't fail: the env file may be
# created after installing, and the daemon fails loudly without one.
ENV_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/telegram-muse-bridge/env"
if ! TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}" "$PYTHON_PATH" - \
      "$BRIDGE_DIR/config.json" "$ENV_FILE" <<'PYEOF'
import json, os, re, sys
token = os.environ.get("TELEGRAM_BOT_TOKEN") or ""
if not token and os.path.isfile(sys.argv[2]):
    for line in open(sys.argv[2], encoding="utf-8", errors="replace"):
        if line.strip().startswith("TELEGRAM_BOT_TOKEN="):
            token = line.strip().split("=", 1)[1].strip().strip("\"'")
try:
    cfg = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    sys.exit(1)
token = token or (cfg.get("bot_token") if isinstance(cfg, dict) else "") or ""
sys.exit(0 if isinstance(token, str)
         and re.fullmatch(r"\d+:[\w-]{30,}", token) else 1)
PYEOF
then
  echo "WARNING: no valid bot token found in $ENV_FILE, the environment," >&2
  echo "or config.json. The daemon will fail until you set one:" >&2
  echo "  mkdir -p \"$(dirname "$ENV_FILE")\"" >&2
  echo "  printf 'TELEGRAM_BOT_TOKEN=<token>\\n' > \"$ENV_FILE\" && chmod 600 \"$ENV_FILE\"" >&2
fi

mkdir -p "$UNIT_DIR"
# Escape sed replacement metacharacters (&, |, \) in substituted paths.
esc() { printf '%s' "$1" | sed 's/[&|\\]/\\&/g'; }
for unit in $UNITS; do
  src="$SCRIPT_DIR/$unit"
  [ -f "$src" ] || die "unit template missing: $src"
  sed -e "s|__BRIDGE_DIR__|$(esc "$BRIDGE_DIR")|g" \
      -e "s|__PYTHON__|$(esc "$PYTHON_PATH")|g" \
      "$src" > "$UNIT_DIR/$unit"
  echo "Installed $UNIT_DIR/$unit"
done

systemctl --user daemon-reload
if [ "$START" -eq 1 ]; then
  systemctl --user enable --now telegram-muse-bridge.service \
                                telegram-muse-bridge-keepalive.timer
  echo "Enabled and started telegram-muse-bridge.service + keepalive timer."
else
  systemctl --user enable telegram-muse-bridge.service \
                          telegram-muse-bridge-keepalive.timer
  echo "Enabled (not started). Start with:"
  echo "  systemctl --user start telegram-muse-bridge.service telegram-muse-bridge-keepalive.timer"
fi
echo "Bridge: $BRIDGE_DIR"
echo "Python: $PYTHON_PATH"
echo "Logs:   journalctl --user -u telegram-muse-bridge.service -f"
echo "Reminder: register the wake hook in your agent runtime:"
echo "  \"$PYTHON_PATH\" \"$BRIDGE_DIR/hooks/queue_wake.py\" --daemon-managed   (every ~5s; wake a worker only on wake:true)"
echo "Boot without login: loginctl enable-linger \"\$USER\""
