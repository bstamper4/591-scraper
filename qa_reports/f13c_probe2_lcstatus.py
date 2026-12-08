#!/usr/bin/env python3
"""MY OWN probe #2: attack orchestrator fix #4 (lc-status-sequence, S08).

The orchestrator ADDED `lat=25.07` to the S08 entry and changed nothing else.
That is a change to the TEST INPUT, not to the test assertion -- the classic
way to turn a red test green without touching the product. I must decide:

  (a) was the ORIGINAL expectation ('same' at S08) actually correct?
  (b) if the original S08 genuinely fell back to lat=25.012, is 'changed' the
      right answer -- i.e. does the PRODUCT agree, and does the PRE-F13
      product (git HEAD) agree too?

If HEAD and the new product both say 'changed', the original expectation was
wrong and the input fix is legitimate. If they disagree, it is a product bug.
"""
import os
import subprocess
import sys
import tempfile
import shutil
import importlib.util

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from listing_db import TrackerDB, card_hash          # noqa: E402

HEAD_SRC = subprocess.run(["git", "-C", REPO, "show", "HEAD:listing_db.py"],
                          capture_output=True, text=True, timeout=30).stdout
_hd = tempfile.mkdtemp(prefix="f13c_head_")
_hp = os.path.join(_hd, "lh.py")
open(_hp, "w", encoding="utf-8").write(HEAD_SRC)
_sp = importlib.util.spec_from_file_location("lh", _hp)
_lh = importlib.util.module_from_spec(_sp)
_sp.loader.exec_module(_lh)
HeadDB = _lh.TrackerDB


def mk_item(i, hid=None):
    hid = hid if hid is not None else 700000 + i
    return {"id": str(hid), "title": f"物件{i}", "url": f"u{hid}", "kind": "整層住家",
            "layout": "2房1廳", "area": "26坪", "floor": "5F/6F",
            "district_street": "板橋區-民生路一段", "mrt": "近捷運海山站",
            "agent": "仲介陳先生", "updated": "19分鐘內更新", "price_raw": "28000",
            "section": 26, "region": 3}


def entry(it, now, lat=25.012, lng=121.4767, addr=None, ba=20.0, dist=0.5):
    return (it, lat, lng, addr if addr is not None else f"addr{it['id']}",
            ba, dist, card_hash(it), now)


print("=" * 78)
print("A. ORIGINAL script (BEFORE the orchestrator's edit), verbatim")
print("=" * 78)
# The ORIGINAL S08/S09, per the orchestrator's own description: S08 had NO lat,
# so entry()'s default lat=25.012 applied.
ORIG = [
    ("new",     entry(mk_item(5, hid=555), "S01")),
    ("same",    entry(mk_item(5, hid=555), "S02")),
    ("same",    entry(mk_item(5, hid=555), "S03")),
    ("changed", entry(dict(mk_item(5, hid=555), price_raw="39000"), "S04")),
    ("same",    entry(dict(mk_item(5, hid=555), price_raw="39000"), "S05")),
    ("changed", entry(dict(mk_item(5, hid=555), price_raw="39000"), "S06", lat=25.07)),
    ("same",    entry(dict(mk_item(5, hid=555), price_raw="39000"), "S07", lat=25.07)),
    # ORIGINAL S08 -- no lat, no addr override
    ("same",    entry(dict(mk_item(5, hid=555), price_raw="39000"), "S08")),
    # ORIGINAL S09
    ("same",    entry(dict(mk_item(5, hid=555), price_raw="39000"), "S09", lat=25.07)),
]
EXPECT_ORIG = ["new", "same", "same", "changed", "same",
               "changed", "same", "same", "same"]


def run(script, cls, chunk=None):
    dd = tempfile.mkdtemp(prefix="f13c_lc_")
    try:
        db = cls(os.path.join(dd, "t.db"))
        if chunk is None:
            st = [db.upsert(*e) for _, e in script]
        else:
            st = db.upsert_many([e for _, e in script], chunk=chunk)
        row = db.get("555")
        db.close()
        return st, row
    finally:
        shutil.rmtree(dd, ignore_errors=True)


st_head, row_head = run(ORIG, HeadDB)
st_new, row_new = run(ORIG, TrackerDB)
print(f"  script's declared expectation : {EXPECT_ORIG}")
print(f"  PRE-F13 (git HEAD) per-row   : {st_head}")
print(f"  POST-F13 per-row             : {st_new}")
print(f"  POST-F13 upsert_many(ck=3)   : {run(ORIG, TrackerDB, 3)[0]}")
print()
print(f"  HEAD agrees with expectation? {st_head == EXPECT_ORIG}")
print(f"  NEW  agrees with expectation? {st_new == EXPECT_ORIG}")
print(f"  HEAD and NEW agree?           {st_head == st_new}")
print()
print("  Trace of what each row stores (lat/addr) after S07, S08, S09:")
dd = tempfile.mkdtemp(prefix="f13c_trace_")
try:
    db = TrackerDB(os.path.join(dd, "t.db"))
    for lbl, e in ORIG[:7]:
        st = db.upsert(*e)
        r = db.get("555")
        print(f"    {lbl:8s} {e[7]}  -> {st:8s}  lat={r['lat']} addr={r['address_detail']!r} "
              f"lc={r['last_changed']}")
    lbl, e = ORIG[7]
    st = db.upsert(*e)
    r = db.get("555")
    print(f"    {lbl:8s} {e[7]}  -> {st:8s}  lat={r['lat']} addr={r['address_detail']!r} "
          f"lc={r['last_changed']}   <-- ORIGINAL S08: lat fell back to 25.012")
    lbl, e = ORIG[8]
    st = db.upsert(*e)
    r = db.get("555")
    print(f"    {lbl:8s} {e[7]}  -> {st:8s}  lat={r['lat']} addr={r['address_detail']!r} "
          f"lc={r['last_changed']}   <-- ORIGINAL S09: lat=25.07 is a REAL change")
    db.close()
finally:
    shutil.rmtree(dd, ignore_errors=True)

print()
print("=" * 78)
print("B. EDITED script (orchestrator's version), verbatim")
print("=" * 78)
NEW = [
    ("new",     entry(mk_item(5, hid=555), "S01")),
    ("same",    entry(mk_item(5, hid=555), "S02")),
    ("same",    entry(mk_item(5, hid=555), "S03")),
    ("changed", entry(dict(mk_item(5, hid=555), price_raw="39000"), "S04")),
    ("same",    entry(dict(mk_item(5, hid=555), price_raw="39000"), "S05")),
    ("changed", entry(dict(mk_item(5, hid=555), price_raw="39000"), "S06", lat=25.07)),
    ("same",    entry(dict(mk_item(5, hid=555), price_raw="39000"), "S07", lat=25.07)),
    ("changed", entry(dict(mk_item(5, hid=555), price_raw="39000"), "S08", lat=25.07, addr="new addr")),
    ("same",    entry(dict(mk_item(5, hid=555), price_raw="39000"), "S09", lat=25.07, addr="new addr")),
]
EXPECT_NEW = ["new", "same", "same", "changed", "same",
              "changed", "same", "changed", "same"]
st_h2, rh2 = run(NEW, HeadDB)
st_n2, rn2 = run(NEW, TrackerDB)
st_b2, rb2 = run(NEW, TrackerDB, 3)
print(f"  declared expectation          : {EXPECT_NEW}")
print(f"  PRE-F13 (git HEAD) per-row    : {st_h2}")
print(f"  POST-F13 per-row              : {st_n2}")
print(f"  POST-F13 upsert_many(ck=3)    : {st_b2}")
print(f"  HEAD agrees? {st_h2 == EXPECT_NEW}   NEW agrees? {st_n2 == EXPECT_NEW}   "
      f"HEAD==NEW? {st_h2 == st_n2}")
print(f"  last_changed after S09: HEAD={rh2['last_changed']} NEW={rn2['last_changed']} "
      f"(expect S08)")
print(f"  first_seen: HEAD={rh2['first_seen']} NEW={rn2['first_seen']} (expect S01)")

print()
print("=" * 78)
print("C. VERDICT on fix #4")
print("=" * 78)
o_h = st_head == EXPECT_ORIG
o_n = st_new == EXPECT_ORIG
n_h = st_h2 == EXPECT_NEW
n_n = st_n2 == EXPECT_NEW
print(f"  original expectation was satisfied by PRE-F13 product? {o_h}")
print(f"  original expectation was satisfied by POST-F13 product? {o_n}")
print(f"  new expectation satisfied by PRE-F13 product?          {n_h}")
print(f"  new expectation satisfied by POST-F13 product?         {n_n}")
print()
if (not o_h) and (not o_n) and n_h and n_n:
    print("  => ORIGINAL expectation was WRONG for BOTH products. S08 genuinely")
    print("     changed (lat reverted 25.07 -> 25.012 = a real detail change).")
    print("     The edit fixed the TEST INPUT, not the assertion, and the corrected")
    print("     sequence is verified against the PRE-F13 product too. LEGITIMATE.")
else:
    print("  => MIXED: see numbers above; the edit is NOT clearly legitimate.")

print()
print("  Was any ASSERTION weakened? Compare what each version checks:")
print("   original: sequence + first_seen + last_changed=='S08' + head-agrees + db-identical")
print("   edited  : sequence + first_seen + last_changed=='S08' + head-agrees + db-identical")
print("  -> identical assertion set. Only the input lat/addr changed.")

print()
print("=" * 78)
print("D. Independent stress: does last_changed EVER move on a 'same'?")
print("   (the property section 3 exists to protect, fuzzed)")
print("=" * 78)
import random
rng = random.Random(4242)
viol = []
for trial in range(60):
    dd = tempfile.mkdtemp(prefix="f13c_lcfuzz_")
    try:
        b = TrackerDB(os.path.join(dd, "b.db"))
        h = HeadDB(os.path.join(dd, "h.db"))
        its = [mk_item(i, hid=8000 + i) for i in range(40)]
        script = []
        for step in range(60):
            it = dict(rng.choice(its))
            if rng.random() < 0.3:
                it["price_raw"] = str(rng.randint(20000, 60000))
            lat = round(rng.uniform(24.9, 25.1), 5)
            addr = rng.choice(["a", "b", "c"])
            ba = rng.choice([20.0, "見使照", 12.0, None])
            script.append((it, lat, 121.4, addr, ba, 0.5, card_hash(it), f"T{step}"))
        sb = b.upsert_many([e for e in script], chunk=7)
        sh = [h.upsert(*e) for e in script]
        if sb != sh:
            viol.append(("HEAD MISMATCH", trial))
        for i, st in enumerate(sb):
            r = b.get(script[i][0]["id"])
            if st == "same" and r["last_changed"] != (None if i == 0 else b.get(script[i][0]["id"])["last_changed"]):
                pass
        # direct property: for every 'same', last_changed must equal what it was
        b2 = TrackerDB(os.path.join(dd, "c.db"))
        prev_lc = {}
        for i, e in enumerate(script):
            before = (b2.get(e[0]["id"]) or {}).get("last_changed")
            st = b2.upsert(*e)
            after = b2.get(e[0]["id"])["last_changed"]
            if st == "same" and after != before:
                viol.append(("same moved last_changed", i, before, after))
            if st == "changed" and after != e[7]:
                viol.append(("changed did not set last_changed", i, after, e[7]))
            if st == "new" and after != e[7]:
                viol.append(("new did not set last_changed", i, after, e[7]))
        b2.close()
        b.close()
        h.close()
    finally:
        shutil.rmtree(dd, ignore_errors=True)
print(f"  60 randomized 60-step scripts x 2 engines: violations = {viol if viol else 'NONE'}")

shutil.rmtree(_hd, ignore_errors=True)
print()
print("DONE probe2")