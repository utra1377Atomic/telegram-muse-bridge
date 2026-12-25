#!/usr/bin/env bash
# Muse Secure VM hook adapter for telegram-muse-bridge.
#
# Register THIS script's contents as a Muse hook (hooks.add) with
# poll_interval_secs=5 and script_timeout_secs=60, and the worker
# prompt from hooks/muse-worker-prompt.md. The script itself is
# stateless except for error-rate-limiting state under
# $HATCH_HOOK_STATE_DIR; all bridge state lives in $BRIDGE_DIR.
#
# Muse hook contract: source "$HATCH_HOOK_RUNTIME", then end every
# run with exactly one silent/wake decision. Hooks run WITHOUT
# secrets/credentials: the bot token therefore lives in
# $BRIDGE_DIR/config.json (0600), never in this script.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

BRIDGE_DIR="${BRIDGE_DIR:-$HOME/workspace/telegram-muse-bridge}"
STATE_DIR="${HATCH_HOOK_STATE_DIR:-/tmp/telegram-muse-bridge-hook-state}"
mkdir -p "$STATE_DIR"
# One request per wake: each 5s poll can start another worker, which
# is how Muse parallelizes. Lease 900s: an agent worker cannot
# guarantee touching its claim every 60s during long tool runs; the
# trade-off is slower crash recovery (documented in MUSE_LIMITATIONS).
export MAX_WORKERS="${MAX_WORKERS:-1}"
export LEASE="${LEASE:-900}"

run_wake() {
  # BRIDGE_NO_REVIVE=1: an external supervisor owns the daemon (or
  # tests); the hook then only claims, never spawns/kills.
  extra=()
  [ "${BRIDGE_NO_REVIVE:-0}" = "1" ] && extra=(--no-revive)
  python3 "$BRIDGE_DIR/hooks/queue_wake.py" --bridge-dir "$BRIDGE_DIR" \
    "${extra[@]}" "$@"
}

if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
  # Dry runs do not isolate script state in Muse: never claim,
  # spawn or kill here. --check is read-only.
  if out="$(run_wake --check 2>"$STATE_DIR/last-error.txt")"; then
    silent "dry-run check ok: $out" '{}'
  else
    silent "dry-run check failed: $(cat "$STATE_DIR/last-error.txt")" '{}'
  fi
  exit 0
fi

err_file="$STATE_DIR/last-error.txt"
if ! out="$(run_wake 2>"$err_file")"; then
  # Fatal config/daemon error: wake an agent at most once per 30 min
  # so a broken bridge is visible but does not burn a worker every 5s.
  now="$(date +%s)"
  last=0
  [ -f "$STATE_DIR/last-error-wake" ] && last="$(cat "$STATE_DIR/last-error-wake" || echo 0)"
  msg="$(head -c 500 "$err_file")"
  log "bridge hook error" "{\"error\": $(python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$msg")}"
  if [ $((now - last)) -ge 1800 ]; then
    echo "$now" > "$STATE_DIR/last-error-wake"
    wake "telegram bridge hook error (rate-limited to 1/30min): $msg" \
      "{\"bridge_error\": $(python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$msg")}"
  else
    silent "bridge hook error (already reported within 30min): $msg" '{}'
  fi
  exit 0
fi

# Parse the single JSON object queue_wake.py prints.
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
  error)  silent "bridge hook error: $payload" '{}' ;;
  *)      silent "telegram bridge idle" '{}' ;;
esac
