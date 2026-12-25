#!/usr/bin/env bash
# Idempotent installer for running telegram-muse-bridge inside the
# Muse Secure VM. Safe to re-run: never deletes data, never
# overwrites an existing config.json, never prints the bot token.
#
# Usage:
#   bash scripts/muse/install-muse.sh [--bridge-dir DIR]
#       [--allowed-user-id NUMERIC_ID] [--check] [--uninstall]
#
# --check      read-only validation (config, token shape, queue,
#              pending count, daemon liveness); changes nothing.
# --uninstall  prints the manual steps to disable the Muse hook and
#              stop the daemon; deletes NOTHING (data removal is a
#              separate, explicit operator action).
#
# The token is NOT taken on the command line (argv leaks into ps and
# shell history). Put it in config.json yourself (see MUSE_SETUP.md);
# this script only creates config.json from the example if missing
# and locks it to 0600.
set -euo pipefail

BRIDGE_DIR="${BRIDGE_DIR:-$HOME/workspace/telegram-muse-bridge}"
ALLOWED_USER_ID=""
MODE="install"
while [ $# -gt 0 ]; do
  case "$1" in
    --bridge-dir) BRIDGE_DIR="$2"; shift 2 ;;
    --allowed-user-id) ALLOWED_USER_ID="$2"; shift 2 ;;
    --check) MODE="check"; shift ;;
    --uninstall) MODE="uninstall"; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ "$MODE" = "uninstall" ]; then
  cat <<EOF
Nothing was deleted. To stop the bridge:
  1. Disable the Muse hook: ask Muse to disable hook
     'telegram-queue-wake' (hooks.disable), or remove it
     (hooks.remove) to unregister completely.
  2. Stop the daemon: kill the pid in $BRIDGE_DIR/daemon.pid
     (verify it is daemon.py first), or just leave it: with the hook
     disabled nothing revives it after it exits.
  3. Data (config.json with the token, queue/, history.jsonl,
     state.json, logs) stays in $BRIDGE_DIR until you delete it
     yourself. Revoke the bot token in @BotFather if it may have
     leaked.
EOF
  exit 0
fi

[ -f "$BRIDGE_DIR/daemon.py" ] || {
  echo "daemon.py not found in $BRIDGE_DIR - clone the repo there first" >&2
  exit 1
}
command -v python3 >/dev/null || { echo "python3 not found" >&2; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || {
  echo "Python 3.11+ required" >&2; exit 1; }

if [ "$MODE" = "check" ]; then
  exec python3 "$BRIDGE_DIR/hooks/queue_wake.py" \
    --bridge-dir "$BRIDGE_DIR" --check
fi

# --- install (idempotent) -------------------------------------------------
# Backup any existing config before touching anything.
if [ -f "$BRIDGE_DIR/config.json" ]; then
  cp -p "$BRIDGE_DIR/config.json" \
    "$BRIDGE_DIR/config.json.bak.$(date +%Y%m%d%H%M%S)"
  echo "existing config.json backed up (not overwritten)"
else
  cp "$BRIDGE_DIR/config.example.json" "$BRIDGE_DIR/config.json"
  echo "config.json created from config.example.json - edit it now:"
  echo "  bot_token        your TEST/DEDICATED bot token (never commit)"
  echo "  allowed_user_ids your numeric Telegram user id"
fi
chmod 600 "$BRIDGE_DIR/config.json"

if [ -n "$ALLOWED_USER_ID" ]; then
  case "$ALLOWED_USER_ID" in
    *[!0-9]*) echo "--allowed-user-id must be numeric" >&2; exit 2 ;;
  esac
  python3 - "$BRIDGE_DIR/config.json" "$ALLOWED_USER_ID" <<'PY'
import json, sys
path, uid = sys.argv[1], int(sys.argv[2])
cfg = json.load(open(path))
if cfg.get("allowed_user_ids") in ([123456789], [], None):
    cfg["allowed_user_ids"] = [uid]
    json.dump(cfg, open(path, "w"), indent=2, ensure_ascii=False)
    print(f"allowed_user_ids set to [{uid}]")
else:
    print("allowed_user_ids already configured; left unchanged")
PY
  chmod 600 "$BRIDGE_DIR/config.json"
fi

for sub in requests replies claims outbound failed media drafts; do
  mkdir -p "$BRIDGE_DIR/queue/$sub"
done
mkdir -p "$BRIDGE_DIR/outbox"
chmod 700 "$BRIDGE_DIR/queue" "$BRIDGE_DIR/outbox" 2>/dev/null || true

echo
echo "Validating (read-only check):"
if python3 "$BRIDGE_DIR/hooks/queue_wake.py" \
     --bridge-dir "$BRIDGE_DIR" --check; then
  echo "check OK"
else
  echo "check FAILED - fix config.json (token + allowed_user_ids), then re-run"
  exit 1
fi

cat <<EOF

Next steps (see MUSE_SETUP.md for the full walkthrough):
  1. Register the Muse hook: ask Muse to add hook
     'telegram-queue-wake' with script = hooks/muse-hook.sh,
     prompt = hooks/muse-worker-prompt.md, poll_interval_secs=5,
     script_timeout_secs=60. It starts disabled.
  2. Dry-run it (hooks.dry_run) - must report the check result and
     claim nothing.
  3. Enable it (hooks.enable). The first poll revives/starts the
     daemon; idle polls stay silent and wake no worker.
  4. Send a test message to your dedicated bot from the allowlisted
     account and watch for the reply.
EOF
