#!/usr/bin/env bash
# Stop the 591 Scraper runner app (app.py).
# Usage: ./shutdown.sh [--force]
#   --force (or -9): SIGKILL immediately instead of a graceful SIGTERM.
# Exit 0 when no app.py process remains, 1 when something is still alive.
set -u

PATTERN='[a]pp\.py'   # bracket trick: helpers below never match themselves
FORCE=0
if [ "${1:-}" = "--force" ] || [ "${1:-}" = "-9" ]; then
  FORCE=1
fi

PIDS="$(pgrep -f "$PATTERN" || true)"
if [ -z "$PIDS" ]; then
  echo "runner is not running (no app.py process found)."
  exit 0
fi

echo "stopping app.py (PIDs: $(echo "$PIDS" | tr '\n' ' '))..."
if [ "$FORCE" -eq 1 ]; then
  pkill -9 -f "$PATTERN"
else
  pkill -f "$PATTERN"        # SIGTERM: lets the server socket close cleanly
  for _ in $(seq 1 10); do   # wait up to ~5s for a graceful exit
    sleep 0.5
    pgrep -f "$PATTERN" >/dev/null || break
  done
fi

REMAINING="$(pgrep -f "$PATTERN" || true)"
if [ -n "$REMAINING" ]; then
  echo "still running (PIDs: $(echo "$REMAINING" | tr '\n' ' ')). Retry with: ./shutdown.sh --force"
  exit 1
fi
echo "runner stopped."
