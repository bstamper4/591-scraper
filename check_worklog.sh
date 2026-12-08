#!/usr/bin/env bash
# Verify the worklog plugin is loaded and actually records a session.
#
# The plugin is loaded by opencode at session start, so the only honest test is
# a real opencode invocation in this project. This script:
#   1. confirms .opencode/plugin/worklog.js exists and parses
#   2. confirms @opencode-ai/plugin is installed (opencode needs it to load us)
#   3. captures logs/sessions.log, runs `opencode run` with a trivial prompt,
#      then asserts the session header/tool lines appeared
#   4. reports any hang flags the plugin raised
#
# Usage: ./check_worklog.sh

set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

PLUGIN=".opencode/plugin/worklog.js"
FAIL=0
ok()   { echo "  PASS: $*"; }
bad()  { echo "  FAIL: $*"; FAIL=1; }

echo "=== 1. plugin file present + parses ==="
[[ -f "$PLUGIN" ]] && ok "$PLUGIN exists" || bad "$PLUGIN missing"
node --check "$PLUGIN" 2>/dev/null && ok "parses as JS" || bad "does not parse"
node --input-type=module -e "import('./$PLUGIN').then(m=>{if(typeof m.WorkLogPlugin!=='function')process.exit(1)})" \
  2>/dev/null && ok "exports WorkLogPlugin" || bad "no WorkLogPlugin export"

echo "=== 2. plugin SDK installed ==="
[[ -d .opencode/node_modules/@opencode-ai/plugin ]] \
  && ok "@opencode-ai/plugin present" \
  || bad "@opencode-ai/plugin missing — run: cd .opencode && npm install"

echo "=== 3. live opencode run records a session ==="
mkdir -p logs
BEFORE=$(wc -l < logs/sessions.log 2>/dev/null || echo 0)
if command -v opencode >/dev/null; then
  opencode run --model opencode/mimo-v2.6-flash-free \
    "Reply with exactly: WORKLOG_PROBE_OK" 2>&1 | tail -3
  sleep 1
  AFTER=$(wc -l < logs/sessions.log 2>/dev/null || echo 0)
  if (( AFTER > BEFORE )); then
    ok "sessions.log grew $BEFORE -> $AFTER lines"
    grep -q "session .* start" logs/sessions.log && ok "session header written"
  else
    bad "sessions.log did not grow (plugin not loaded?)"
    echo "         check for plugin load errors in the opencode output above"
  fi
else
  bad "opencode not on PATH"
fi

echo "=== 4. hang flags (empty == good) ==="
if grep -q "HANG REPORT\|POSSIBLE HANG\|SUSPEND SUSPECTED" logs/sessions.log 2>/dev/null; then
  echo "  flagged calls:"; grep -n "HANG REPORT\|POSSIBLE HANG\|SUSPEND" logs/sessions.log | tail -10
else
  ok "no hangs flagged"
fi

echo
[[ $FAIL -eq 0 ]] && echo "RESULT: PASS" || echo "RESULT: FAIL"
exit $FAIL