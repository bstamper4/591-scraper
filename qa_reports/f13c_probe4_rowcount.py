#!/usr/bin/env python3
"""MY OWN probe #4: explain the EXACT 666 rows. A 3-row gap over the analytic
663 kept is either (a) rows added by runs 1-2, or (b) duplicated/lost rows.

If the DB contains exactly {run1 kept} U {run2 new} U {run3 new} with no
duplicates and no extras, #6's `> 800` was a wrong threshold and nothing is lost.
"""
import os
import sys
import sqlite3
import tempfile
import shutil

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import scrape_591 as S                                    # noqa: E402

N = 1400
ids1 = list(range(N))
gone = {i for i in ids1 if i % 11 == 5}
new2 = [N + 500 + k for k in range(4)]
ids2 = [i for i in ids1 if i not in gone] + new2
new3 = [N + 900]
ids3 = ids2 + new3
bump = {i for i in ids1 if i % 13 == 0}


def survives_cheap(i):
    """Exactly the harness fixture's cheap-filter outcome for id index i."""
    if i % 41 == 0:                       # price 52,000 >= 50,000
        return False
    if i % 4 in (2, 3):                   # 4房2廳 / 1房1廳 not in {2,3}
        return False
    if i % 37 == 0:                       # card area 12坪 <= 17
        return False
    return True


kept1 = [i for i in ids1 if survives_cheap(i)]
kept2 = [i for i in ids2 if survives_cheap(i)]
kept3 = [i for i in ids3 if survives_cheap(i)]
print("=" * 78)
print("A. Analytic per-run kept sets")
print("=" * 78)
print(f"  run0 (full, {len(ids1)} ids) kept = {len(kept1)}")
print(f"  run1 (diff, {len(ids2)} ids) kept = {len(kept2)}")
print(f"  run2 (diff, {len(ids3)} ids) kept = {len(kept3)}")

union = {str(900000 + i) for i in kept1} | {str(900000 + i) for i in kept2} | \
    {str(900000 + i) for i in kept3}
print(f"  UNION of all three runs' ids = {len(union)}")
print()
print("  new ids run1 adds (not in run0's kept):",
      sorted({str(900000 + i) for i in kept2} - {str(900000 + i) for i in kept1}))
print("  new ids run2 adds:",
      sorted({str(900000 + i) for i in kept3} - {str(900000 + i) for i in kept2}))
print()
print(f"  PREDICTED final DB rowcount = {len(union)}   (harness measured 666)")
print(f"  MATCH: {len(union) == 666}")
print()
print("  663 (run0) + 2 (run1 new) + 1 (run2 new) = "
      f"{len(kept1)} + {len({str(900000+i) for i in kept2} - {str(900000+i) for i in kept1})} + "
      f"{len({str(900000+i) for i in kept3} - {str(900000+i) for i in kept2})} = {len(union)}")

print()
print("=" * 78)
print("B. Prove it on a REAL run: count distinct ids, duplicates, and diff-vs-predicted")
print("=" * 78)
import io
import contextlib
import csv as _csv


class FakeCookies:
    def set(self, *a, **k):
        pass

    def get_dict(self):
        return {"T591_TOKEN": "t"}


class FakeSession:
    def __init__(self):
        self.cookies = FakeCookies()
        self.headers = self

    def update(self, *a, **k):
        pass


def detail_for(i):
    if i % 23 == 0:
        raise RuntimeError("boom")
    if i % 29 == 0:
        return None, None, "", "見使照"
    lat = 25.012 + (i % 41) * 0.0016
    lng = 121.4767 + ((i // 41) % 41) * 0.0016
    ba = 11.0 if i % 6 == 0 else (20.0 + (i % 9))
    if i % 17 == 0:
        ba = "見使照"
    return lat, lng, f"新北市板橋區文化路{i}號", ba


class FakeNet:
    def __init__(self):
        self.pages = []

    def fetch_with_retry(self, session, url, headers=None, timeout=25, tries=5, kind="html"):
        text = ""
        if "section=" in url:
            q = dict(p.split("=", 1) for p in url.split("?", 1)[1].split("&") if "=" in p)
            if (q.get("region"), q.get("section")) == ("3", "26"):
                text = self.pages.pop(0) if self.pages else ""
        r = type("R", (), {"status_code": 200, "text": text})()
        return r

    def fetch_detail(self, session, hid):
        return detail_for(int(hid) - 900000)


class FrozenDT:
    @staticmethod
    def now():
        import datetime
        return datetime.datetime(2026, 9, 30, 12, 0, 0)


import concurrent.futures as cf
import random
import time


class StubPool:
    def __init__(self, *a, **k):
        self.n = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def submit(self, fn, *args, **kw):
        self.n += 1
        f = cf.Future()
        try:
            f.set_result(fn(*args, **kw))
        except BaseException as e:
            f.set_exception(e)
        return f


def make_ac(seed=7):
    def ac(futs):
        keys = list(futs)
        random.Random(seed).shuffle(keys)
        return iter(keys)
    return ac


def pages_for(ids, bump=()):
    out = []
    for s in range(0, len(ids), 30):
        out.append("<html>" + "".join(
            f'<div class="item-info"><div class="item-info-title">'
            f'<a href="https://rent.591.com.tw/{900000 + i}">案{i}</a></div>'
            f'<div class="item-info-txt">整層住家 '
            f'{["2房1廳", "3房2廳", "4房2廳", "1房1廳"][i % 4]} '
            f'{ "12坪" if i % 37 == 0 else "26坪"} 7F/8F</div>'
            f'<div class="item-info-txt">板橋區-文化路二段</div>'
            f'<div class="item-info-txt">近捷運海山站</div>'
            f'<div class="item-info-txt">仲介陳先生 19分鐘內更新</div>'
            f'<div class="item-info-price"><strong>'
            f'{"52,000" if i % 41 == 0 else ("30,000" if i in bump else "28,000")}'
            f'</strong></div></div>'
            for i in ids[s:s + 30]) + "</html>")
    return out


wd = tempfile.mkdtemp(prefix="f13c_p4_")
_CWD = os.getcwd()
try:
    # chdir into the temp dir so CACHE_FILE (repo cache_591_details.json) is not
    # found and the legacy cache import does not pollute the row count.
    os.chdir(wd)
    net = FakeNet()
    S.fetch_with_retry = net.fetch_with_retry
    S.fetch_detail = net.fetch_detail
    S.make_session = lambda region=3: FakeSession()
    S.thread_session = lambda: object()
    S.datetime = FrozenDT
    S.ThreadPoolExecutor = StubPool
    S.as_completed = make_ac(7)
    time.sleep = lambda s: None
    random.uniform = lambda a, b: 0.0
    os.environ["USE_PLAYWRIGHT"] = ""
    S._cf_cooldown_until = 0.0
    db_path = os.path.join(wd, "l.db")
    outs = []
    plan = [("full", ids1, set()), ("diff", ids2, bump), ("diff", ids3, bump)]
    for mode, ids, bp in plan:
        net.pages = pages_for(ids, bp)
        sys.argv = ["scrape_591.py", "--mode", mode, "--db", db_path,
                    "-o", os.path.join(wd, "results_2_5km.csv"),
                    "--scan-log", os.path.join(wd, "scan_log.txt"),
                    "--workers", "1", "--sections", "26", "--list-delay", "0"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            S.main()
        outs.append(buf.getvalue())
    con = sqlite3.connect(db_path)
    allids = [r[0] for r in con.execute("SELECT id FROM listings").fetchall()]
    removed = [r[0] for r in con.execute("SELECT id FROM listings WHERE removed=1").fetchall()]
    scans = [tuple(r) for r in con.execute("SELECT mode,listed,new,changed,removed,matched FROM scans")]
    con.close()
    allids_set = set(allids)
    print(f"  DB rows total          : {len(allids)}")
    print(f"  DISTINCT ids           : {len(allids_set)}")
    print(f"  duplicates             : {len(allids) - len(allids_set)}")
    print(f"  predicted union        : {len(union)}")
    print(f"  DB set == predicted?   : {allids_set == union}")
    print(f"  extra in DB not pred  : {sorted(allids_set - union)[:6]}")
    print(f"  missing from DB        : {sorted(union - allids_set)[:6]}")
    print(f"  removed-flagged rows   : {len(removed)}")
    print(f"  scans rows             : {scans}")
    for k, o in enumerate(outs):
        for l in o.splitlines():
            if l.startswith("RESULT ") or l.startswith("[diff] new="):
                print(f"   run{k}: {l}")
finally:
    os.chdir(_CWD)
    shutil.rmtree(wd, ignore_errors=True)
print()
print("DONE probe4")