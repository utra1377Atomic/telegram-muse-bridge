#!/usr/bin/env bash
# Linux/macOS wrapper; the portable implementation is queue_wake.py
# (Windows uses queue_wake.py directly / Task Scheduler).
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
exec python3 "$DIR/queue_wake.py" "$@"
