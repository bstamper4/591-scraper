#!/usr/bin/env bash
# QA runner with full, timestamped, unbuffered logging.
#
# Why this exists: a plain `python3 qa_x.py` into a pipe block-buffers stdout,
# so a long/hung run shows a 0-byte log and you cannot tell "working" from
# "hung". This wrapper fixes that and records enough to troubleshoot:
#   - python3 -u + PYTHONUNBUFFERED + stdbuf -oL   unbuffered, line by line
#   - logstamp.py                                 per-line wall clock + delta
#   - heartbeat                                   "...alive, Ns, N lines"
#                                                 every HB_EVERY seconds even
#                                                 when the script prints nothing
#   - real TIMEOUT                                enforced (124 on expiry)
#   - header/footer provenance                    git head, dirty count, loadavg
#
# Usage:
#   ./run_qa.sh <script.py> [args...]          # log to logs/<name>.log
#   LOG=/tmp/x.log ./run_qa.sh <script.py>     # custom log path
#   TIMEOUT=600 HB_EVERY=15 ./run_qa.sh ...    # defaults: 3000s / 30s
#
# Exit: the script's own rc; 124 if TIMEOUT fired; 137 if killed.

set -uo pipefail

if [[ $# -lt 1 ]]; then
  echo "usage: $0 <script.py> [args...]" >&2
  exit 64
fi

SCRIPT="$1"; shift

if [[ ! -f "$SCRIPT" ]]; then
  echo "no such script: $SCRIPT" >&2
  exit 66
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

mkdir -p "$HERE/logs"
BASE="$(basename "$SCRIPT" .py)"
# Per-run log name: concurrent or retried runs must never interleave into one
# file (that produced phantom "heartbeat alive" lines with impossible deltas).
RUNID="$$-$(date +%H%M%S)"
LOG="${LOG:-$HERE/logs/${BASE}.${RUNID}.log}"
: > "$LOG"
# Stable "latest" pointer for humans/greps.
ln -sf "$(basename "$LOG")" "$HERE/logs/${BASE}.latest.log" 2>/dev/null || true

TIMEOUT="${TIMEOUT:-3000}"
HB_EVERY="${HB_EVERY:-30}"
RC_FILE="$(mktemp)"
trap 'rm -f "$RC_FILE"' EXIT

# Provenance header, so any later run is attributable to exact inputs.
{
  echo "=== run start $(date -Is) ==="
  echo "cmd      : python3 -u $SCRIPT $*"
  echo "cwd      : $PWD"
  echo "script   : $SCRIPT  ($(wc -c <"$SCRIPT") bytes, mtime $(date -r "$SCRIPT" -Is))"
  echo "git head : $(git -C "$PWD" rev-parse --short HEAD 2>/dev/null || echo n/a)"
  echo "git dirty: $(git -C "$PWD" status --porcelain 2>/dev/null | wc -l) changed paths"
  echo "python   : $(python3 -VV | tr '\n' ' ')"
  echo "loadavg  : $(cat /proc/loadavg)"
  echo "timeout  : ${TIMEOUT}s   heartbeat: every ${HB_EVERY}s"
  echo "--- output ---"
} >> "$LOG"

# Heartbeat watchdog: appends a live line every HB_EVERY seconds even when the
# script prints nothing, so "hung" is distinguishable from "working".
HB_PID=""
cleanup() { [[ -n "$HB_PID" ]] && kill "$HB_PID" 2>/dev/null; }
# EXIT/INT/TERM all reap the heartbeat, so an aborted run leaves no writer
# that keeps appending "alive" lines to a later run's log.
trap cleanup EXIT INT TERM

(
  start=$SECONDS
  while sleep "$HB_EVERY"; do
    printf '[%s +%8ss] ...heartbeat: alive, %s log lines, %s log bytes\n' \
      "$(date -Is)" "$(( SECONDS - start ))" \
      "$(wc -l <"$LOG")" "$(wc -c <"$LOG")" >>"$LOG"
  done
) &
HB_PID=$!

# timeout(1) owns the kill so a wedged run cannot outlive TIMEOUT.
# Inner `timeout` kills python; logstamp drains and exits; RC_FILE holds
# python's real status so we can tell 124 (hung) from a genuine failure.
stdbuf -oL -eL timeout -k 10 "$TIMEOUT" \
  python3 -u "$SCRIPT" "$@" > >(stdbuf -oL python3 -u "$HERE/logstamp.py" >>"$LOG") 2>&1
RC=$?
printf '%s' "$RC" > "$RC_FILE"

cleanup; wait "$HB_PID" 2>/dev/null

{
  echo "--- end of output ---"
  echo "=== run end   $(date -Is)  rc=$RC  ==="
  echo "log lines: $(wc -l < "$LOG")   log bytes: $(wc -c < "$LOG")"
  if [[ $RC -eq 124 ]]; then
    echo "TIMED OUT after ${TIMEOUT}s (killed by timeout(1))"
  elif [[ $RC -eq 137 ]]; then
    echo "KILLED (SIGKILL)"
  elif [[ $RC -ne 0 ]]; then
    echo "NONZERO EXIT ($RC) -- inspect FAIL lines above"
  fi
} >> "$LOG"

echo "rc=$RC  log=$LOG" >&2
exit $RC
