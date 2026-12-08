#!/usr/bin/env python3
"""MY OWN probe #1: attack orchestrator fixes 1/2/3 (the crash-injection fixes).

Claims under attack:
  1. `Crash.n = 0` class attribute was a missing initialisation (TEST bug).
  2. `perrow` arm must also be a `Crash` (TEST bug).
  3. survivors: perrow 1199, bulk 1000 (was "== 500"); plus rc==9.

I do not trust the numbers. I reproduce the crash myself with my OWN harness,
sweep the crash point, and sweep the chunk size, and I check whether the
survivor count is what chunk arithmetic *must* give.
"""
import os
import subprocess
import sys
import tempfile
import shutil
import sqlite3

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

# --------------------------------------------------------------------------
# MY OWN crash source. Deliberately NOT the orchestrator's: mine counts the
# *writes attempted* and exposes the commit count via a marker table so I can
# see exactly how far the crash got.
SRC = r'''
import os, sys, sqlite3
sys.path.insert(0, {repo!r})
from listing_db import TrackerDB, card_hash

mode, path, n, killat, chunk = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5])

def it(i):
    return {{"id": str(700000 + i), "title": "t", "url": "u", "kind": "",
             "layout": "2房1廳", "area": "26坪", "floor": "", "district_street": "",
             "mrt": "", "agent": "", "updated": "", "price_raw": "28000",
             "section": 26, "region": 3}}

class Crash(TrackerDB):
    attempts = 0
    def _upsert_row(self, item, *a):
        Crash.attempts += 1
        # record how far we got in a SEPARATE committed file so we can see the
        # crash point independent of the listings table
        try:
            with open({prog!r}, "a") as f:
                f.write("%d\n" % Crash.attempts)
        except Exception:
            pass
        if Crash.attempts == killat:
            os._exit(9)
        return TrackerDB._upsert_row(self, item, *a)

entries = [(it(i), 25.0, 121.4, "a%d" % i, 20.0, float(i), card_hash(it(i)), "T0")
           for i in range(n)]
db = Crash(path)
if mode == "bulk":
    db.upsert_many(entries, chunk=chunk)
else:
    for e in entries:
        db.upsert(*e)
db.close()
print("OK")
'''

tmp = tempfile.mkdtemp(prefix="f13c_crash_")
prog = os.path.join(tmp, "attempts.txt")
crash_py = os.path.join(tmp, "crash.py")
with open(crash_py, "w", encoding="utf-8") as f:
    f.write(SRC.format(repo=REPO, prog=prog))


def survivors(p):
    con = sqlite3.connect(p)
    n = con.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
    mx = con.execute("SELECT MAX(last_seen) FROM listings").fetchone()[0]
    integ = con.execute("PRAGMA integrity_check").fetchone()[0]
    con.close()
    return n, mx, integ


print("=" * 78)
print("A. Does the crash actually fire, and where? (my own harness)")
print("=" * 78)
rc_seen = {}
for mode in ("perrow", "bulk"):
    for killat in (1, 2, 499, 500, 501, 999, 1000, 1001, 1199, 1200, 1500, 1999, 2000, 5000):
        wd = tempfile.mkdtemp(prefix="f13c_run_")
        try:
            p = os.path.join(wd, "c.db")
            open(prog, "w").close()
            r = subprocess.run([sys.executable, crash_py, mode, p, "2000", str(killat), "500"],
                               capture_output=True, text=True, timeout=180)
            n, mx, integ = survivors(p)
            rc_seen.setdefault((mode, r.returncode), 0)
            rc_seen[(mode, r.returncode)] += 1
            jrn = os.path.exists(p + "-journal")
            # what the chunk arithmetic MUST give
            if mode == "bulk":
                completed = killat - 1
                want = (completed // 500) * 500
            else:
                want = killat - 1
            flag = "OK " if n == want else "MISMATCH"
            print(f"  {flag} {mode:6s} killat={killat:5d} rc={r.returncode:3d} "
                  f"survivors={n:5d} must-be={want:5d} last_seen={mx} integ={integ} "
                  f"journal={jrn} stderr={r.stderr.strip()[-60:]!r}")
        finally:
            shutil.rmtree(wd, ignore_errors=True)

print()
print(f"  distinct rc values seen: {rc_seen}")

print()
print("=" * 78)
print("B. Is `survived == 1000` the RIGHT answer, or was `== 500` right?")
print("=" * 78)
print("   bulk, chunk=500, n=2000. Commits land after entries 500 and 1000.")
print("   A crash during entry K>1000 leaves the partial 3rd chunk uncommitted.")
for killat in (1001, 1100, 1200, 1499, 1500):
    wd = tempfile.mkdtemp(prefix="f13c_run_")
    try:
        p = os.path.join(wd, "c.db")
        r = subprocess.run([sys.executable, crash_py, "bulk", p, "2000", str(killat), "500"],
                           capture_output=True, text=True, timeout=180)
        n, mx, integ = survivors(p)
        want = ((killat - 1) // 500) * 500
        print(f"  killat={killat:5d} -> survivors={n:5d} must-be={want:5d} "
              f"{'OK' if n == want else 'MISMATCH'}  (chunk-500 arithmetic)")
    finally:
        shutil.rmtree(wd, ignore_errors=True)

print()
print("=" * 78)
print("C. Survivor count as a function of chunk size (is 500 the loss bound?)")
print("=" * 78)
print("   n=2000, crash during entry 1200. bulk with chunk=C:")
for C in (1, 2, 7, 100, 499, 500, 501, 1000, 1999, 2000, 5000):
    wd = tempfile.mkdtemp(prefix="f13c_run_")
    try:
        p = os.path.join(wd, "c.db")
        r = subprocess.run([sys.executable, crash_py, "bulk", p, "2000", "1200", str(C)],
                           capture_output=True, text=True, timeout=180)
        n, mx, integ = survivors(p)
        want = ((1200 - 1) // C) * C
        print(f"  chunk={C:5d} -> survivors={n:5d} must-be={want:5d} "
              f"{'OK' if n == want else 'MISMATCH'} lost_vs_perrow={1199 - n}")
    finally:
        shutil.rmtree(wd, ignore_errors=True)

print()
print("=" * 78)
print("D. Does a WIPED/uncommitted chunk still leave a readable DB? (rollback)")
print("=" * 78)
for mode in ("perrow", "bulk"):
    wd = tempfile.mkdtemp(prefix="f13c_run_")
    try:
        p = os.path.join(wd, "c.db")
        r = subprocess.run([sys.executable, crash_py, mode, p, "2000", "1200", "500"],
                           capture_output=True, text=True, timeout=180)
        con = sqlite3.connect(p)
        # a hot journal means SQLite must roll back on first read
        hot = con.execute("PRAGMA journal_mode").fetchone()[0]
        n, mx, integ = con.execute("SELECT COUNT(*), MAX(last_seen) FROM listings").fetchone()[0], \
            con.execute("SELECT MAX(last_seen) FROM listings").fetchone()[0], \
            con.execute("PRAGMA integrity_check").fetchone()[0]
        fk = con.execute("PRAGMA foreign_key_check").fetchall()
        con.close()
        print(f"  {mode:6s} rc={r.returncode} survivors={n} last_seen={mx} "
              f"journal_mode={hot} integrity={integ} fk={fk}")
    finally:
        shutil.rmtree(wd, ignore_errors=True)

print()
print("=" * 78)
print("E. Worst case: what does the product actually guarantee on crash?")
print("   Claim under test: 'loses at most one uncommitted chunk'.")
print("   Sweep killat across a whole chunk period with chunk=500, n=2000.")
print("=" * 78)
worst = 0
bad = []
for killat in range(1000, 1501):
    wd = tempfile.mkdtemp(prefix="f13c_run_")
    try:
        p = os.path.join(wd, "c.db")
        r = subprocess.run([sys.executable, crash_py, "bulk", p, "2000", str(killat), "500"],
                           capture_output=True, text=True, timeout=180)
        n, mx, integ = survivors(p)
        want = ((killat - 1) // 500) * 500
        lost = 1199 - n
        if n < 1000:
            bad.append((killat, n, want))
        if lost > worst:
            worst = lost
    finally:
        shutil.rmtree(wd, ignore_errors=True)
print(f"  501 crash points swept (1000..1500, chunk=500)")
print(f"  worst rows-lost-vs-per-row = {worst}  (WRITE_CHUNK-1 = 499)")
print(f"  crash points surviving < 1000 rows: {bad if bad else 'none'}")

shutil.rmtree(tmp, ignore_errors=True)
print()
print("DONE probe1")