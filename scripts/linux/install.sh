#!/usr/bin/env bash
# install.sh - install telegram-muse-bridge as systemd *user* units.
#
#   scripts/linux/install.sh [--bridge-dir DIR] [--python PATH]
#                            [--no-start] [--uninstall]
#                            [--allow-insecure-env]
#                            [--render-units DIR]
#
# Installs into ~/.config/systemd/user/:
#   telegram-muse-bridge.service             daemon (Type=notify,
#                                            watchdog, bounded restart)
#   telegram-muse-bridge-keepalive.service  revive-only, never claims
#   telegram-muse-bridge-keepalive.timer    every 5 minutes
# then daemon-reload + enable (+ start unless --no-start).
#
# Requirements: Python 3.11+, systemd 240+ (user manager).
# --render-units DIR only renders the unit files into DIR (no
# systemctl, no enable/start); used by CI to verify the units.
#
# No secret is written anywhere by this script. The bot token comes
# from TELEGRAM_BOT_TOKEN in ~/.config/telegram-muse-bridge/env
# (create it yourself; this script refuses an env file whose mode
# is wider than 0600 unless --allow-insecure-env) or bot_token in
# config.json. Exactly one poller per bot token, across all
# machines/checkouts: with these units installed, register the
# agent wake hook as
#   hooks/queue_wake.py --daemon-managed
# so the hook never spawns a second daemon next to systemd's, and
# a wedged daemon is killed for systemd to restart.
#
# External queue_dir / attachment_root (outside the bridge folder)
# are added to ReadWritePaths so ProtectSystem=strict does not make
# the daemon fail; system directories are refused.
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
ALLOW_INSECURE_ENV=0
RENDER_DIR=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --bridge-dir) [ "$#" -ge 2 ] || die "--bridge-dir needs a value"
                  BRIDGE_DIR="$2"; shift 2 ;;
    --python)     [ "$#" -ge 2 ] || die "--python needs a value"
                  PYTHON_BIN="$2"; shift 2 ;;
    --no-start)   START=0; shift ;;
    --uninstall)  UNINSTALL=1; shift ;;
    --allow-insecure-env) ALLOW_INSECURE_ENV=1; shift ;;
    --render-units) [ "$#" -ge 2 ] || die "--render-units needs a value"
                  RENDER_DIR="$2"; shift 2 ;;
    -h|--help)    sed -n '2,41p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *)            die "unknown argument: $1 (see --help)" ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
[ -n "$BRIDGE_DIR" ] || BRIDGE_DIR="$(cd "$SCRIPT_DIR/../.." && pwd -P)"
[ -d "$BRIDGE_DIR" ] || die "bridge dir is not a directory: $BRIDGE_DIR"
BRIDGE_DIR="$(cd "$BRIDGE_DIR" && pwd -P)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNITS="telegram-muse-bridge.service telegram-muse-bridge-keepalive.service telegram-muse-bridge-keepalive.timer"

if [ -z "$RENDER_DIR" ]; then
  command -v systemctl >/dev/null 2>&1 \
    || die "systemctl not found; these units need systemd 240+ (or use cron + hooks/keepalive.py)"
  SYSTEMD_VERSION="$(systemctl --version 2>/dev/null | awk 'NR==1 {print $2}')"
  case "$SYSTEMD_VERSION" in
    ''|*[!0-9]*) echo "WARNING: could not parse systemd version; 240+ required" >&2 ;;
    *) [ "$SYSTEMD_VERSION" -ge 240 ] \
         || die "systemd $SYSTEMD_VERSION is too old; 240+ required (or use cron + hooks/keepalive.py)" ;;
  esac
fi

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
# Resolve to the real interpreter (venv/pyenv shims are fine, the
# unit must not depend on PATH).
PYTHON_PATH="$("$PYTHON_PATH" -c 'import sys; print(sys.executable)')"
"$PYTHON_PATH" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
  || die "Python 3.11+ required, got $("$PYTHON_PATH" --version 2>&1)"

# Bridge folder holds plaintext config/queue/history: 0700.
chmod 700 "$BRIDGE_DIR" 2>/dev/null || true

ENV_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/telegram-muse-bridge/env"
if [ -f "$ENV_FILE" ]; then
  ENV_MODE="$(stat -c '%a' "$ENV_FILE" 2>/dev/null || stat -f '%Lp' "$ENV_FILE")"
  if [ "$ENV_MODE" != "600" ] && [ "$ENV_MODE" != "400" ]; then
    if [ "$ALLOW_INSECURE_ENV" -eq 1 ]; then
      echo "WARNING: $ENV_FILE mode is $ENV_MODE (want 600); it may hold the bot token" >&2
    else
      die "$ENV_FILE mode is $ENV_MODE, want 600 (it may hold the bot token). Run: chmod 600 \"$ENV_FILE\"  (or pass --allow-insecure-env)"
    fi
  fi
fi
CONFIG_MODE="$(stat -c '%a' "$BRIDGE_DIR/config.json" 2>/dev/null || stat -f '%Lp' "$BRIDGE_DIR/config.json")"
if [ "$CONFIG_MODE" != "600" ] && [ "$CONFIG_MODE" != "400" ]; then
  echo "WARNING: config.json mode is $CONFIG_MODE (want 600 if it holds bot_token): chmod 600 \"$BRIDGE_DIR/config.json\"" >&2
fi

# Token presence check only (env file, environment, or config.json);
# the value is never printed. Warn, don't fail: the env file may be
# created after installing, and the daemon fails loudly without one.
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

# Render units: systemd escaping for paths with spaces/%/$/quotes,
# plus ReadWritePaths for external queue_dir/attachment_root.
OUT_DIR="${RENDER_DIR:-$UNIT_DIR}"
mkdir -p "$OUT_DIR"
"$PYTHON_PATH" - "$SCRIPT_DIR" "$OUT_DIR" "$BRIDGE_DIR" "$PYTHON_PATH" <<'PYEOF'
import json, os, pathlib, sys

script_dir, out_dir, bridge, python = map(pathlib.Path, sys.argv[1:5])
bridge = bridge.resolve()

def esc_plain(p):
    # WorkingDirectory= value: rest of line, but % is a specifier.
    return str(p).replace("%", "%%")

def esc_quoted(p):
    # Inside "..." in ExecStart/ReadWritePaths: escape \ and ",
    # %% for specifiers, $$ for variable expansion.
    return (str(p).replace("\\", "\\\\").replace('"', '\\"')
            .replace("%", "%%").replace("$", "$$"))

def esc_env(p):
    # Inside Environment="KEY=value": same as quoted.
    return esc_quoted(p)

# External writable paths from config (queue/attachment outside the
# bridge folder would be read-only under ProtectSystem=strict).
extra = []
try:
    cfg = json.loads((bridge / "config.json").read_text(encoding="utf-8"))
except Exception:
    cfg = {}
SYSTEM_DIRS = {"/", "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64",
               "/proc", "/root", "/sbin", "/sys", "/usr", "/var"}
for key, default in (("queue_dir", "./queue"),
                     ("attachment_root", "outbox")):
    raw = cfg.get(key) if isinstance(cfg.get(key), str) else default
    path = pathlib.Path(raw).expanduser()
    if not path.is_absolute():
        path = bridge / path
    path = path.resolve()
    if path == bridge or bridge in path.parents:
        continue
    if str(path) in SYSTEM_DIRS or any(
            str(path) == d or str(path).startswith(d + "/")
            for d in ("/etc", "/usr", "/bin", "/sbin", "/boot",
                      "/proc", "/sys", "/dev")):
        print(f"install.sh: {key}={path} is a system directory; "
              "refusing to add it to ReadWritePaths", file=sys.stderr)
        sys.exit(2)
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    extra.append(path)

extra_lines = "\n".join(
    f'ReadWritePaths="{esc_quoted(p)}"' for p in extra)
for unit in ("telegram-muse-bridge.service",
             "telegram-muse-bridge-keepalive.service",
             "telegram-muse-bridge-keepalive.timer"):
    src = script_dir / unit
    if not src.is_file():
        print(f"install.sh: unit template missing: {src}",
              file=sys.stderr)
        sys.exit(2)
    text = src.read_text(encoding="utf-8")
    text = (text
            .replace("__BRIDGE_DIR_PLAIN__", esc_plain(bridge))
            .replace("__BRIDGE_DIR_QUOTED__", esc_quoted(bridge))
            .replace("__BRIDGE_DIR_ENV__", esc_env(bridge))
            .replace("__PYTHON_QUOTED__", esc_quoted(python))
            .replace("__EXTRA_READWRITE_PATHS__", extra_lines))
    if "__" in text and "_PATHS__" not in text and "__BRIDGE" in text:
        print(f"install.sh: unsubstituted placeholder in {unit}",
              file=sys.stderr)
        sys.exit(2)
    (out_dir / unit).write_text(text, encoding="utf-8")
    print(f"Installed {out_dir / unit}")
for p in extra:
    print(f"External writable path (ReadWritePaths): {p}")
PYEOF

if [ -n "$RENDER_DIR" ]; then
  echo "Rendered units into $OUT_DIR (not installed/enabled)."
  exit 0
fi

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
echo "Status: systemctl --user status telegram-muse-bridge.service; cat \"$BRIDGE_DIR/status.json\""
echo "Reminder: register the wake hook in your agent runtime:"
echo "  \"$PYTHON_PATH\" \"$BRIDGE_DIR/hooks/queue_wake.py\" --daemon-managed   (every ~5s; wake a worker only on wake:true)"
echo "Boot without login: loginctl enable-linger \"\$USER\""
