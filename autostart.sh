#!/usr/bin/env bash
# Desktop autostart wrapper for the 591 dashboard.
# Starts run.sh only if port 8765 isn't already serving; otherwise just
# opens the dashboard in the browser so re-login never spawns a duplicate.
set -e
cd "$(dirname "$0")"

if curl -sf -o /dev/null --max-time 2 http://127.0.0.1:8765/; then
  echo "591 dashboard already running on port 8765"
  if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    xdg-open http://127.0.0.1:8765 >/dev/null 2>&1 < /dev/null || true
  fi
  exit 0
fi

exec ./run.sh
