#!/usr/bin/env python3
"""Work-log report — reads logs/worklog.tsv (canonical schema).

CANONICAL SCHEMA, shared by .opencode/plugin/worklog.js and logwork.sh:
    1 iso | 2 session | 3 event | 4 tool | 5 ms | 6 model | 7 note
events: SESSION_START SESSION_END MODEL TOOL TASK_START TASK_END NOTE HANG

Both writers emit this, so this report is the single place that turns the
session record into the numbers we actually want: where did wall-clock go, and
is the slow model earning its time?

  ./workreport.sh            human-readable
  ./workreport.sh --tsv      per-row dump
  ./workreport.sh --tools    slowest tool calls
"""
import collections
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TSV = os.path.join(HERE, "logs", "worklog.tsv")
HDR = ["iso", "session", "event", "tool", "ms", "model", "note"]

if not os.path.exists(TSV):
    sys.exit(f"no worklog at {TSV}")

rows = []
with open(TSV, encoding="utf-8") as fh:
    head = fh.readline().rstrip("\n").split("\t")
    if head != HDR:
        sys.exit(f"unexpected header in {TSV}:\n  got      {head}\n"
                 f"  expected {HDR}\n  (delete it or let the plugin normalize it)")
    for line in fh:
        p = line.rstrip("\n").split("\t")
        if len(p) >= 3:
            rows.append(p + [""] * (len(HDR) - len(p)))


def ms_of(r):
    try:
        return int(r[4])
    except (ValueError, IndexError):
        return -1


def is_suspend_flag(r):
    return "SUSPEND" in (r[6] or "").upper()


if "--tsv" in sys.argv:
    print("\t".join(HDR))
    for r in rows:
        print("\t".join(r))
    sys.exit(0)

tools = [r for r in rows if r[2] == "TOOL" and ms_of(r) >= 0]
tasks = []
open_t = {}
for r in rows:
    if r[2] == "TASK_START":
        open_t[r[1]] = {"model": r[5], "desc": r[6]}
    elif r[2] == "TASK_END":
        m = open_t.pop(r[1], {"model": "?", "desc": ""})
        tasks.append((r[1], ms_of(r), r[6], m["model"], m["desc"]))
for tid, m in open_t.items():
    tasks.append((tid, -1, "RUNNING", m["model"], m["desc"]))

hangs = [r for r in rows if r[2] == "HANG"] + [r for r in rows if is_suspend_flag(r)]
sess = sorted({r[1] for r in rows if r[1].startswith("s")})

print("=" * 74)
print("WORK LOG SUMMARY   source: logs/worklog.tsv")
print("=" * 74)
print(f"sessions recorded : {len(sess)}")
print(f"rows              : {len(rows)}   tool calls: {len(tools)}   "
      f"tasks: {len(tasks)}")
if tools:
    tot = sum(ms_of(r) for r in tools) / 1000
    susp = sum(ms_of(r) for r in tools if is_suspend_flag(r)) / 1000
    print(f"tool wall clock   : {tot:.0f}s total, "
          f"{susp:.0f}s flagged as suspend (excluded from stats below)")
    clean = [ms_of(r) for r in tools if not is_suspend_flag(r)]
    if clean:
        cs = sorted(clean)
        print(f"  real compute    : {sum(clean)/1000:.0f}s over {len(clean)} calls, "
              f"median {cs[len(cs)//2]/1000:.1f}s, max {max(clean)/1000:.0f}s")

print()
print("--- slowest tool calls ---")
for r in sorted(tools, key=lambda x: -ms_of(x))[:10]:
    flag = "  <== SUSPEND" if is_suspend_flag(r) else ""
    print(f"  {ms_of(r)/1000:>8.0f}s  {r[3]:<10} {r[5]:<28}{flag}")

print()
print("--- per-model tool time (suspend excluded) ---")
agg = collections.defaultdict(lambda: {"n": 0, "tot": 0, "max": 0})
for r in tools:
    if is_suspend_flag(r):
        continue
    a = agg[r[5]]
    a["n"] += 1
    a["tot"] += ms_of(r)
    a["max"] = max(a["max"], ms_of(r))
if agg:
    print(f"  {'model':<30} {'n':>3} {'total s':>9} {'mean s':>8} {'max s':>8}")
    for m, a in sorted(agg.items(), key=lambda kv: -kv[1]["tot"]):
        print(f"  {m:<30} {a['n']:>3} {a['tot']/1000:>9.0f} "
              f"{a['tot']/a['n']/1000:>8.2f} {a['max']/1000:>8.0f}")
else:
    print("  (no clean tool rows yet)")

if tasks:
    print()
    print("--- manual tasks ---")
    for tid, ms, status, model, desc in sorted(tasks, key=lambda x: -x[1]):
        d = f"{ms/1000:.0f}s" if ms >= 0 else "-"
        print(f"  {d:>8}  {status:<22} {model:<26} {tid}  {desc[:40]}")

if hangs:
    print()
    print(f"--- HANG / SUSPEND flags ({len(hangs)}) ---")
    for r in hangs[-10:]:
        print(f"  {r[0]}  {r[2]:<5} {r[3]:<10} {r[6][:70]}")
    print("  NOTE: on a laptop, a wall-clock gap much larger than the output")
    print("  implies the machine slept. That is hardware, not model speed -- do")
    print("  not use it to compare models.")

print("=" * 74)