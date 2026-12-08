#!/usr/bin/env bash
# Dev-team WORK LOG — manual task timing, compatible with the worklog plugin.
#
# The plugin (.opencode/plugin/worklog.js) already records every session and
# tool call automatically. This script is for tasks that are NOT tool calls
# worth timing individually -- long agent dispatches, an overnight soak, a QA
# script run outside opencode.
#
# Both writers emit the SAME canonical TSV schema, parsed by workreport.sh:
#   1 iso | 2 session | 3 event | 4 tool | 5 ms | 6 model | 7 note
#   TASK_START / TASK_END rows. `ms` is blank on START, seconds*1000 on END.
#
# Usage:
#   ./logwork.sh start <task-id> <desc> [model]
#   ./logwork.sh end   <task-id> [status]
#   ./logwork.sh note  <task-id> <message...>
#   ./logwork.sh hang  <task-id> <reason...>     # end + HUNG marker
#
# NOTE: a `hang` here means "I observed this stall". A long wall-clock gap on a
# laptop is very often machine suspend, not a slow model -- call that out in the
# reason so it does not pollute per-model stats.

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$HERE/logs" "$HERE/logs/.state"
TSV="$HERE/logs/worklog.tsv"
LOG="$HERE/logs/work.log"
HDR=$'iso\tsession\tevent\ttool\tms\tmodel\tnote'

touch "$TSV" "$LOG"

# Normalize the header once, keeping any old rows in a sidecar. The plugin does
# the same thing; both must agree or workreport.sh reads garbage.
if [[ -s "$TSV" ]]; then
  if [[ "$(head -1 "$TSV")" != "$HDR" ]]; then
    bak="$TSV.legacy-$(date +%s)"
    mv "$TSV" "$bak"
    printf '%s\n' "$HDR" > "$TSV"
    printf '[%s] NOTE: legacy worklog.tsv moved to %s\n' "$(date -Is)" "$bak" >>"$LOG"
  fi
else
  printf '%s\n' "$HDR" > "$TSV"
fi

stamp() { date -Is; }
say()   { printf '[%s] %s\n' "$(stamp)" "$*" >>"$LOG"; printf '%s\n' "$*" >&2; }
row()   { printf '%s\n' "$1" >>"$TSV"; }

cmd="${1:-}"; shift || true

case "$cmd" in
  start)
    id="${1:?need task-id}"; desc="${2:-}"; model="${3:-unknown}"
    date +%s > "$HERE/logs/.state/$id.start"
    printf '%s' "$model" > "$HERE/logs/.state/$id.model"
    row "$(stamp)	$id	TASK_START	-		$model	$desc"
    say "START  $id  model=$model  $desc"
    ;;

  end)
    id="${1:?need task-id}"; status="${2:-done}"
    sf="$HERE/logs/.state/$id.start"
    if [[ ! -f "$sf" ]]; then say "END    $id  NO START RECORD"; exit 1; fi
    dur_ms=$(( ($(date +%s) - $(cat "$sf")) * 1000 ))
    model="unknown"
    [[ -f "$HERE/logs/.state/$id.model" ]] && model="$(cat "$HERE/logs/.state/$id.model")"
    row "$(stamp)	$id	TASK_END	-	$dur_ms	$model	$status"
    say "END    $id  dur=$(( dur_ms / 1000 ))s  status=$status"
    rm -f "$sf" "$HERE/logs/.state/$id.model"
    ;;

  note)
    id="${1:?need task-id}"; shift
    row "$(stamp)	$id	NOTE	-		unknown	$*"
    say "NOTE   $id  $*"
    ;;

  hang)
    id="${1:?need task-id}"; shift
    row "$(stamp)	$id	HANG	-		unknown	$*"
    "$HERE/logwork.sh" end "$id" "HUNG/ABORTED: $*" >/dev/null
    ;;

  *)
    echo "usage: $0 {start|end|note|hang} ..." >&2
    exit 64
    ;;
esac