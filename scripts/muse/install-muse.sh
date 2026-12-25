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
umask 077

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
# Secure the bridge dir BEFORE any backup exists (Finding D): a
# backup of a token-bearing config must never be world-readable,
# and permission failures are fatal, never swallowed.
chmod 700 "$BRIDGE_DIR" || {
  echo "cannot chmod 700 $BRIDGE_DIR - refusing to continue" >&2; exit 1; }
verify_mode() {  # path expected_octal
  mode="$(python3 -c 'import os,stat,sys;print(oct(stat.S_IMODE(os.stat(sys.argv[1]).st_mode))[2:])' "$1")"
  [ "$mode" = "$2" ] || {
    echo "permission check failed: $1 is $mode, expected $2" >&2; exit 1; }
}
verify_mode "$BRIDGE_DIR" 700
if [ -f "$BRIDGE_DIR/config.json" ]; then
  backup="$BRIDGE_DIR/config.json.bak.$(date +%Y%m%d%H%M%S)"
  # install -m 600: backup is restrictive from creation, whatever
  # the source mode was (cp -p preserved a readable 0644).
  install -m 600 "$BRIDGE_DIR/config.json" "$backup"
  verify_mode "$backup" 600
  # Bounded rotation: keep the 5 newest backups, never the only one.
  ls -t "$BRIDGE_DIR"/config.json.bak.* 2>/dev/null | tail -n +6 | \
    while IFS= read -r old; do rm -f "$old"; done
  echo "existing config.json backed up (not overwritten)"
else
  install -m 600 "$BRIDGE_DIR/config.example.json" "$BRIDGE_DIR/config.json"
  echo "config.json created from config.example.json - edit it now:"
  echo "  bot_token        your TEST/DEDICATED bot token (never commit)"
  echo "  allowed_user_ids your numeric Telegram user id"
fi
chmod 600 "$BRIDGE_DIR/config.json" || {
  echo "cannot chmod 600 config.json - refusing to continue" >&2; exit 1; }
verify_mode "$BRIDGE_DIR/config.json" 600
# Pre-existing backups from older installers get locked down too.
for old in "$BRIDGE_DIR"/config.json.bak.*; do
  [ -e "$old" ] || continue
  chmod 600 "$old" || { echo "cannot chmod 600 $old" >&2; exit 1; }
done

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
chmod 700 "$BRIDGE_DIR/queue" "$BRIDGE_DIR/outbox" || {
  echo "cannot chmod 700 queue/outbox - refusing to continue" >&2; exit 1; }
verify_mode "$BRIDGE_DIR/queue" 700
verify_mode "$BRIDGE_DIR/outbox" 700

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
