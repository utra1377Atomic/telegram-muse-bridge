#!/usr/bin/env bash
# Muse Secure VM hook adapter for telegram-muse-bridge.
# Register THIS script's contents as a Muse hook (hooks.add) with
# poll_interval_secs=5 and script_timeout_secs=60, and the worker
# prompt from hooks/muse-worker-prompt.md.
# Contract: source "$HATCH_HOOK_RUNTIME", end with one silent/wake.
# Hooks run WITHOUT secrets: token lives in $BRIDGE_DIR/config.json.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

BRIDGE_DIR="${BRIDGE_DIR:-$HOME/workspace/telegram-muse-bridge}"
STATE_DIR="${HATCH_HOOK_STATE_DIR:-/tmp/telegram-muse-bridge-hook-state}"
export MAX_WORKERS="${MAX_WORKERS:-1}"
export LEASE="${LEASE:-900}"

run_wake() {
  extra=()
  [ "${BRIDGE_NO_REVIVE:-0}" = "1" ] && extra=(--no-revive)
  PYTHONDONTWRITEBYTECODE=1 python3 "$BRIDGE_DIR/hooks/queue_wake.py" --bridge-dir "$BRIDGE_DIR" \
    "${extra[@]}" "$@"
}

# Dry-run FIRST, before any filesystem mutation (Finding C): Muse
# dry runs do not isolate script state, so a dry run must not create
# directories/files, truncate diagnostics, claim, spawn or kill.
# Diagnostics are captured in memory only.
if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
  if out="$(run_wake --check 2>&1)"; then
    silent "dry-run check ok: $out" '{}'
  else
    silent "dry-run check failed: $out" '{}'
  fi
  exit 0
fi

mkdir -p "$STATE_DIR"
err_file="$STATE_DIR/last-error.txt"

# Fatal/error wake, rate-limited to 1/30min so a broken bridge is
# visible but does not burn a worker every 5s. The rate-limit stamp
# is written only when a wake is actually emitted, and an error is
# never silently converted into idle/success.
error_wake() {
  msg="$(printf '%s' "$1" | head -c 500)"
  now="$(date +%s)"; last=0
  [ -f "$STATE_DIR/last-error-wake" ] && \
    last="$(cat "$STATE_DIR/last-error-wake" 2>/dev/null || echo 0)"
  case "$last" in *[!0-9]*) last=0 ;; esac
  log "bridge hook error" \
    "{\"error\": $(python3 -c 'import json,sys;print(json.dumps(sys.argv[1]))' "$msg")}"
  if [ $((now - last)) -ge 1800 ]; then
    echo "$now" > "$STATE_DIR/last-error-wake"
    wake "telegram bridge hook error (rate-limited to 1/30min): $msg" \
      "{\"bridge_error\": $(python3 -c 'import json,sys;print(json.dumps(sys.argv[1]))' "$msg")}"
  else
    silent "bridge hook error (already reported within 30min): $msg" '{}'
  fi
}

if ! out="$(run_wake 2>"$err_file")"; then
  error_wake "$(cat "$err_file")"
  exit 0
fi

decision="$(printf '%s' "$out" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    print("error\tunparseable queue_wake output"); sys.exit(0)
if d.get("error"):
    print("error\t" + str(d["error"])[:500])
elif d.get("wake"):
    print("wake\t" + json.dumps({"request_ids": d.get("request_ids", []),
                                  "instruction": d.get("instruction", "")}))
else:
    print("silent\t{}")
')"
kind="${decision%%$'\t'*}"
payload="${decision#*$'\t'}"
case "$kind" in
  wake)   wake "telegram bridge request(s) claimed" "$payload" ;;
  error)  error_wake "$payload" ;;
  *)      silent "telegram bridge idle" '{}' ;;
esac
