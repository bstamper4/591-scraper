#!/usr/bin/env python3
"""QA F7: scan reports + append-only log. Offline, stdlib only."""
import os
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import scrape_591 as S
from listing_db import TrackerDB


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}: {name} {detail}")
    if not cond:
        raise AssertionError(f"FAILED {name} {detail}")


# 1. header constant
check("header-exact",
      S.SCAN_LOG_HEADER == "# started -> finished | mode | listed new changed removed matched | csv",
      repr(S.SCAN_LOG_HEADER))

# 2. format_scan_line content
line = S.format_scan_line("2026-09-24 10:00:00", "2026-09-24 10:05:00",
                          "diff", 100, 5, 2, 1, 7, "results_diff.csv")
check("fmt-mode", "mode=diff" in line, line)
check("fmt-counts", all(k in line for k in
      ("listed=100", "new=5", "changed=2", "removed=1", "matched=7")), line)
check("fmt-csv", "csv=results_diff.csv" in line, line)
check("fmt-times", "2026-09-24 10:00:00 -> 2026-09-24 10:05:00" in line, line)
# parse back counts
m = re.search(r"listed=(\d+) new=(\d+) changed=(\d+) removed=(\d+) matched=(\d+)", line)
check("fmt-roundtrip", m and tuple(map(int, m.groups())) == (100, 5, 2, 1, 7),
      m.groups() if m else line)

# 3. append_scan_log: creates header + 1 line when missing
tmp = tempfile.NamedTemporaryFile(suffix=".log", delete=False)
tmp.close()
os.unlink(tmp.name)
S.append_scan_log(tmp.name, "2026-09-24 10:00:00", "2026-09-24 10:05:00",
                  "diff", 100, 5, 2, 1, 7, "results_diff.csv")
text = open(tmp.name, encoding="utf-8").read().splitlines()
check("append-creates-header", text[0] == S.SCAN_LOG_HEADER, text[0] if text else "")
check("append-one-line", len(text) == 2, len(text))
check("append-line-content", "mode=diff" in text[1] and "csv=results_diff.csv" in text[1],
      text[1])

# 4. second append: no duplicate header
S.append_scan_log(tmp.name, "2026-09-24 11:00:00", "2026-09-24 11:02:00",
                  "full", 200, 200, 0, 0, 50, "results_2_5km.csv")
text = open(tmp.name, encoding="utf-8").read().splitlines()
check("append-no-dup-header", len(text) == 3 and text[0] == S.SCAN_LOG_HEADER,
      len(text))
check("append-second-mode", "mode=full" in text[2], text[2])
os.unlink(tmp.name)

# 5. backfill: no-op when file exists
tmp2 = tempfile.NamedTemporaryFile(suffix=".log", delete=False, mode="w", encoding="utf-8")
tmp2.write(S.SCAN_LOG_HEADER + "\nold-line\n")
tmp2.close()
db_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
db_tmp.close()
db = TrackerDB(db_tmp.name)
try:
    db.record_scan("diff", "2026-09-24 09:00:00", "2026-09-24 09:01:00",
                   10, 1, 0, 0, 1)
    n = S.backfill_scan_log(db, tmp2.name)
    check("backfill-noop-exists", n == 0, n)
    check("backfill-noop-keeps",
          open(tmp2.name, encoding="utf-8").read().splitlines() == [S.SCAN_LOG_HEADER, "old-line"])
finally:
    db.close()
    os.unlink(tmp2.name)
    os.unlink(db_tmp.name)

# 6. backfill: builds from scans table, csv shown as '-'
db_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
db_tmp.close()
log_path = db_tmp.name + ".log"
db = TrackerDB(db_tmp.name)
try:
    db.record_scan("full", "2026-09-24 08:00:00", "2026-09-24 08:10:00",
                   100, 100, 0, 0, 30)
    db.record_scan("diff", "2026-09-24 09:00:00", "2026-09-24 09:01:00",
                   100, 5, 2, 1, 7)
    n = S.backfill_scan_log(db, log_path)
    check("backfill-count-2", n == 2, n)
    lines = open(log_path, encoding="utf-8").read().splitlines()
    check("backfill-header-lines", len(lines) == 3 and lines[0] == S.SCAN_LOG_HEADER,
          len(lines))
    check("backfill-csv-dash", all("csv=-" in ln for ln in lines[1:]), lines[1:])
    check("backfill-order", "mode=full" in lines[1] and "mode=diff" in lines[2], lines[1:])
finally:
    db.close()
    os.unlink(db_tmp.name)
    if os.path.exists(log_path):
        os.unlink(log_path)

# 7. backfill: empty DB -> header only, returns 0
db_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
db_tmp.close()
log_path = db_tmp.name + ".log"
db = TrackerDB(db_tmp.name)
try:
    n = S.backfill_scan_log(db, log_path)
    check("backfill-empty-0", n == 0, n)
    lines = open(log_path, encoding="utf-8").read().splitlines()
    check("backfill-empty-header", lines == [S.SCAN_LOG_HEADER], lines)
finally:
    db.close()
    os.unlink(db_tmp.name)
    if os.path.exists(log_path):
        os.unlink(log_path)

# 8. argparse contract
out = subprocess.check_output([sys.executable, "scrape_591.py", "--help"], text=True)
check("help-scan-log", "--scan-log" in out)
check("help-scan-log-default", "scan_log.txt" in out)
src = open("scrape_591.py", encoding="utf-8").read()
check("src-scan-log-default", 'default="scan_log.txt"' in src or "default='scan_log.txt'" in src)
check("src-record-then-append",
      src.index("backfill_scan_log") < src.index("record_scan") < src.index("append_scan_log"))

print("\nQA F7: ALL passed")
