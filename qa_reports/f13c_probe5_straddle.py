#!/usr/bin/env python3
"""MY OWN probe #5: attack fix #5 (straddle dups) + hunt for a real product
robustness bug in `_chunk_size`.

Hypothesis under test: `_chunk_size` catches (TypeError, ValueError) but
`int(float('inf'))` raises **OverflowError**, which escapes the guard.
Also `int(Decimal('Infinity'))`, and huge ints / objects with a hostile __int__.
"""
import os
import sys
import tempfile
import shutil
import subprocess
import importlib.util

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from listing_db import TrackerDB, WRITE_CHUNK, card_hash   # noqa: E402

HEAD_SRC = subprocess.run(["git", "-C", REPO, "show", "HEAD:listing_db.py"],
                          capture_output=True, text=True, timeout=30).stdout
_hd = tempfile.mkdtemp(prefix="f13c_head_")
_hp = os.path.join(_hd, "lh.py")
open(_hp, "w", encoding="utf-8").write(HEAD_SRC)
_sp = importlib.util.spec_from_file_location("lh5", _hp)
_lh = importlib.util.module_from_spec(_sp)
_sp.loader.exec_module(_lh)
HeadDB = _lh.TrackerDB

cs = TrackerDB._chunk_size

print("=" * 78)
print("A. `_chunk_size` robustness -- exhaustive sweep of hostile values")
print("=" * 78)
from decimal import Decimal                       # noqa: E402
from fractions import Fraction                   # noqa: E402


class Hostile:
    def __int__(self):
        raise RuntimeError("boom-from-int")


class Raising:
    def __int__(self):
        raise KeyboardInterrupt("interrupt-from-int")


cases = [
    (500, "int"), (1, "one"), (None, "none"), (0, "zero"), (0.0, "zero-float"),
    (-5, "negative"), (-1, "neg1"), ("abc", "garbage"), ("", "empty-str"),
    ("12", "num-str"), (3.9, "float"), (True, "bool-true"), (False, "bool-false"),
    ([], "list"), ({}, "dict"), (float("nan"), "nan"), (float("inf"), "INF"),
    (-float("inf"), "-INF"), (Decimal("Infinity"), "Decimal-Inf"),
    (Decimal("NaN"), "Decimal-NaN"), (Decimal("-Infinity"), "Decimal-NegInf"),
    (Fraction(3, 2), "Fraction-3/2"), (2**70, "huge-int"),
    (b"7", "bytes"), (object(), "bare-object"), (Hostile(), "hostile-RuntimeError"),
    (complex(1, 2), "complex"), (10**400, "very-huge-int"),
]
raised = []
for val, label in cases:
    try:
        got = cs(val)
        print(f"  OK    {label:22s} -> {got}")
    except Exception as e:
        raised.append((label, type(e).__name__, str(e)[:60]))
        print(f"  RAISE {label:22s} -> {type(e).__name__}: {str(e)[:60]}")

print()
print("=" * 78)
print("B. Does the escaping exception reach the PUBLIC bulk methods?")
print("=" * 78)


def mk_item(i, hid=None):
    hid = hid if hid is not None else 700000 + i
    return {"id": str(hid), "title": f"物件{i}", "url": f"u{hid}", "kind": "",
            "layout": "2房1廳", "area": "26坪", "floor": "", "district_street": "",
            "mrt": "", "agent": "", "updated": "", "price_raw": "28000",
            "section": 26, "region": 3}


def entry(it, now, lat=25.0, ba=20.0):
    return (it, lat, 121.4, f"a{it['id']}", ba, 1.0, card_hash(it), now)


for meth, arg in (("upsert_many", "entries"), ("adopt_many", "entries"),
                  ("touch_seen_many", "rows")):
    for badval in (float("inf"), Decimal("Infinity"), Hostile()):
        dd = tempfile.mkdtemp(prefix="f13c_cs_")
        try:
            db = TrackerDB(os.path.join(dd, "t.db"))
            try:
                if meth == "touch_seen_many":
                    db.touch_seen_many([("700001", 1.0)], "S1", chunk=badval)
                else:
                    db.upsert_many([entry(mk_item(1), "S1")], chunk=badval)
                print(f"  OK    {meth}(chunk={type(badval).__name__}) wrote rows")
            except Exception as e:
                print(f"  RAISE {meth}(chunk={badval!r:.20}) -> {type(e).__name__}: "
                      f"{str(e)[:60]}")
                print(f"        rows actually written: {db.count()}")
            db.close()
        finally:
            shutil.rmtree(dd, ignore_errors=True)

print()
print("  Is chunk=inf reachable from product code?  scrape_591 passes:")
import re                                                         # noqa: E402
src = open(os.path.join(REPO, "scrape_591.py"), encoding="utf-8").read()
for m in re.finditer(r".*_many\(.*", src):
    print("   ", m.group(0).strip())

print()
print("=" * 78)
print("C. Attack fix #5: is `straddle-C*-dups-are-same` actually testing dups?")
print("=" * 78)
for C in (2, 3, 500):
    base = [mk_item(i, hid=2000 + i) for i in range(4 * C)]
    dup_pairs = {(C - 1, C), (2 * C - 1, 2 * C), (0, C)}
    entries = [entry(it, f"T{i}") for i, it in enumerate(base)]
    for a, b in sorted(dup_pairs):
        entries[b] = entry(base[a], f"TDUP{a}-{b}")
    idat = [e[0]["id"] for e in entries]          # AFTER all overwrites
    from collections import Counter
    cnt = Counter(idat)
    print(f"  C={C}: dup_pairs declared = {sorted(dup_pairs)}")
    genuine = []
    for a, b in sorted(dup_pairs):
        same = idat[a] == idat[b]
        n_occ = cnt[idat[b]]
        if same and n_occ > 1:
            genuine.append((a, b))
        print(f"     pair ({a:4d},{b:4d}): entries[{a}].id={idat[a]} "
              f"entries[{b}].id={idat[b]}  same_id={same} "
              f"occurrences_of_that_id={n_occ}"
              f"{'' if (same and n_occ > 1) else '   *** NOT A REAL DUP ***'}")
    print(f"     GENUINE dup pairs: {genuine}  ({len(genuine)}/{len(dup_pairs)})")
    print()

print("  So for the pairs that ARE genuine, the check asserts first=='new' and")
print("  second=='changed', which DOES prove read-your-writes (a second")
print("  occurrence could only be 'changed', never 'new', if it saw the first).")
print("  That is a genuine, non-vacuous assertion.")

print()
print("=" * 78)
print("D. My OWN stronger dup test: same-chunk AND cross-chunk, exact ids")
print("=" * 78)
viol = []
for C in (2, 3, 7, 500, 501, 999, 1000):
    dd = tempfile.mkdtemp(prefix="f13c_dup_")
    try:
        base = [mk_item(i, hid=2000 + i) for i in range(3 * C)]
        entries = [entry(it, f"T{i}") for i, it in enumerate(base)]
        # NON-OVERLAPPING pairs: each target index b is written at most once,
        # so no pair clobbers another. Inside-chunk pairs (2k, 2k+1) and
        # across-boundary pairs (a, a+C) for a in even positions only.
        pairs = []
        taken = set()
        for k in range(0, C - 1, 2):
            pairs.append((k, k + 1, "inside-chunk"))
            taken.add(k)
            taken.add(k + 1)
        for a in range(0, C, 2):
            if a + C < len(base) and a not in taken and (a + C) not in taken:
                pairs.append((a, a + C, "across-boundary"))
                taken.add(a)
                taken.add(a + C)
        for a, b, kind in pairs:
            entries[b] = entry(base[a], f"D{kind}{a}-{b}", ba=33.0)
        per, bat = HeadDB(os.path.join(dd, "p.db")), TrackerDB(os.path.join(dd, "b.db"))
        rs_p = [per.upsert(*e) for e in entries]
        rs_b = bat.upsert_many(entries, chunk=C)
        if rs_p != rs_b:
            viol.append((C, "bulk != per-row"))
        for a, b, kind in pairs:
            if rs_b[a] != "new":
                viol.append((C, kind, a, b, "first not new", rs_b[a]))
            if rs_b[b] != "changed":
                viol.append((C, kind, a, b, "second not changed", rs_b[b]))
        con_ok = all(per.get(base[a]["id"]) == bat.get(base[a]["id"])
                     for a, b, _k in pairs)
        if not con_ok:
            viol.append((C, "final row differs"))
        print(f"  C={C:4d} pairs={len(pairs):5d} statuses-identical={rs_p == rs_b} "
              f"final-rows-identical={con_ok} "
              f"all-new-then-changed="
              f"{all(rs_b[a] == 'new' and rs_b[b] == 'changed' for a, b, _k in pairs)}")
        per.close()
        bat.close()
    finally:
        shutil.rmtree(dd, ignore_errors=True)
print(f"  VIOLATIONS: {viol[:8] if viol else 'NONE'}  (total {len(viol)})")

print()
print("=" * 78)
print("E. Does the product differ from PRE-F13 on a BAD chunk value?")
print("   (HEAD has no bulk API, so the fair comparison is: does the row set")
print("    written by upsert_many(chunk=X) equal upsert() per row?)")
print("=" * 78)
for bad in (float("inf"), Decimal("Infinity"), 0, None, -5, "abc", "7", 3.9,
            float("nan"), 10**9):
    dd = tempfile.mkdtemp(prefix="f13c_bc_")
    try:
        p, q = os.path.join(dd, "p.db"), os.path.join(dd, "b.db")
        per, bat = HeadDB(p), TrackerDB(q)
        ents = [entry(mk_item(i, hid=5000 + i), "S1") for i in range(37)]
        rs_p = [per.upsert(*e) for e in ents]
        err = None
        try:
            st = bat.upsert_many(ents, chunk=bad)
        except Exception as e:
            err = f"{type(e).__name__}: {str(e)[:50]}"
            st = None
        n = bat.count()
        label = repr(bad)[:20]
        print(f"  chunk={label:>22}  err={str(err):<40} rows={n:3d} "
              f"statuses_ok={st == rs_p if st is not None else 'N/A'}")
        per.close()
        bat.close()
    finally:
        shutil.rmtree(dd, ignore_errors=True)

shutil.rmtree(_hd, ignore_errors=True)
print()
print("DONE probe5")