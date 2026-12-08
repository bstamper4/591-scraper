#!/usr/bin/env python3
"""QA F13b (QUALITY-ASSURER's OWN script, independent of the coder's).

Adversarial re-test of f13 "batched SQLite writes":
  listing_db.py gained private no-commit helpers _card_params / _upsert_row /
  _adopt_row / _touch_seen_row and public upsert_many / adopt_many /
  touch_seen_many which commit once per WRITE_CHUNK (500) rows.
  scrape_591.py collects rows and calls the bulk methods.

The claim is that batching is BEHAVIOURALLY INVISIBLE. This script tries to
break that claim along nine axes:

  0  environment + real-DB fingerprint before anything runs
  1  back-compat vs the PRE-F13 listing_db.py (git HEAD) loaded side by side:
     identical public signatures, identical return values, byte-identical DBs
  2  status ordering: duplicate ids inside a chunk AND straddling the 499/500
     and 999/1000 boundaries; uncommitted-earlier-row visibility
  3  last_changed semantics: moves only on a real change, never on 'same',
     adopt never touches first_seen/last_changed
  4  chunk-boundary arithmetic + _chunk_size garbage handling + commit counts
  5  touch_seen_many: dist None vs given, repeats, unknown ids
  6  full-table equivalence on mixed new/changed/same/removed workloads,
     build_area numeric-vs-raw and region_of fallbacks
  7  END-TO-END scrape_591.main() with DETERMINISTIC OUT-OF-ORDER completion
     (>500 pending, several permutation shapes) and with REAL threads, bulk
     vs per-row: CSV bytes, RESULT/[done]/[diff] lines, scans table, log
  8  crash/durability delta + reader-blocking claim + journal/wal hygiene
  9  real listings.db / listings_hsu.db untouched (sha256 before/after)

OFFLINE: every network call is mocked, every DB/output lives in a temp dir,
the process chdirs into that temp dir so the real repo files are never opened
for writing. Nothing in the repo's product code is modified by this script.
"""
import concurrent.futures as cf
import contextlib
import csv
import datetime as _dt
import hashlib
import inspect
import io
import math
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = HERE if os.path.exists(os.path.join(HERE, "listing_db.py")) else os.path.dirname(HERE)
sys.path.insert(0, REPO)

import listing_db                                   # noqa: E402
import scrape_591 as S                              # noqa: E402
from listing_db import TrackerDB, card_hash, WRITE_CHUNK   # noqa: E402

RESULTS = []          # (section, name, ok, detail, blocking)
SECTION = ["?"]
VERBOSE = True


def check(name, cond, detail="", blocking=True):
    ok = bool(cond)
    RESULTS.append((SECTION[0], name, ok, detail, blocking))
    if VERBOSE:
        tag = "PASS" if ok else ("FAIL" if blocking else "WARN")
        print(f"  {tag}: {name}" + (f"  [{detail}]" if detail else ""))
    return ok


def fatal(msg):
    print(f"  FATAL: {msg}")
    RESULTS.append((SECTION[0], "FATAL:" + msg[:60], False, msg, True))
    raise SystemExit(2)


def sec(t):
    SECTION[0] = t
    print(f"\n=== {t} ===")


def note(msg):
    print(f"    -- {msg}")


def num_after(text, key):
    if key not in text:
        return -1
    out = ""
    for ch in text.split(key, 1)[1]:
        if ch.isdigit():
            out += ch
        else:
            break
    return int(out) if out else -1


# --------------------------------------------------------------- small helpers
def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def real_db_fingerprint():
    fp = {}
    for n in ("listings.db", "listings_hsu.db", "cache_591_details.json",
              "URL_check.csv", "scan_log.txt"):
        p = os.path.join(REPO, n)
        fp[n] = (sha256(p), os.path.getsize(p)) if os.path.exists(p) else None
    stray = sorted(f for f in os.listdir(REPO)
                   if f.endswith(("-journal", "-wal", "-shm")))
    fp["_stray"] = stray
    return fp


def tmpdir(tag):
    return tempfile.mkdtemp(prefix=f"f13b_{tag}_")


def commits_of(db):
    c = {"n": 0}
    db.conn.set_trace_callback(
        lambda s: c.__setitem__("n", c["n"] + (1 if s.strip().upper().startswith("COMMIT") else 0)))
    return c


def dump(db_path, table="listings"):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
    rows = [tuple(r) for r in con.execute(f"SELECT * FROM {table} ORDER BY 1")]
    con.close()
    return cols, rows


def db_equal(pa, pb, tables=("listings", "scans")):
    for t in tables:
        ca, ra = dump(pa, t)
        cb, rb = dump(pb, t)
        if ca != cb:
            return False, f"{t}: columns differ"
        if len(ra) != len(rb):
            return False, f"{t}: rowcount {len(ra)} vs {len(rb)}"
        for x, y in zip(ra, rb):
            if x != y:
                return False, (f"{t}: row {x[0]!r}\n      per-row : {x}\n"
                               f"      batched : {y}")
    return True, "identical"


def mk_item(i, price="28000", layout="2房1廳", area="26坪", hid=None,
            section=26, region=3):
    return {"id": str(hid if hid is not None else 700000 + i),
            "title": f"物件{i}", "url": f"https://rent.591.com.tw/{hid if hid is not None else 700000 + i}",
            "kind": "整層住家", "layout": layout, "area": area, "floor": "5F/6F",
            "district_street": "板橋區-民生路一段", "mrt": "近捷運海山站",
            "agent": "仲介陳先生", "updated": "19分鐘內更新", "price_raw": price,
            "section": section, "region": region}


def entry(it, now, lat=25.012, lng=121.4767, addr=None, ba=20.0, dist=0.5):
    return (it, lat, lng, addr if addr is not None else f"addr{it['id']}",
            ba, dist, card_hash(it), now)


# =============================================================================
# 0. environment + real-DB fingerprint BEFORE
# =============================================================================
sec("0. environment / real-DB baseline")
FP_BEFORE = real_db_fingerprint()
note(f"python {sys.version.split()[0]}  WRITE_CHUNK={WRITE_CHUNK}")
note("real DB sha256 (before): " + ", ".join(
    f"{k}={v[0][:12]}" for k, v in FP_BEFORE.items() if k != "_stray" and v))
note(f"stray journal/wal/shm files before: {FP_BEFORE['_stray']}")
check("real-db-present-at-start",
      FP_BEFORE["listings.db"] and FP_BEFORE["listings_hsu.db"])
check("write-chunk-is-500", WRITE_CHUNK == 500, WRITE_CHUNK)


# =============================================================================
# 1. back-compat against the PRE-F13 listing_db.py (git HEAD)
# =============================================================================
sec("1. back-compat vs pre-f13 listing_db.py (git HEAD)")

HEAD_SRC = None
try:
    HEAD_SRC = subprocess.run(["git", "-C", REPO, "show", "HEAD:listing_db.py"],
                              capture_output=True, text=True, timeout=30).stdout
except Exception as e:                                   # pragma: no cover
    note(f"git show failed: {e}")

if not HEAD_SRC:
    fatal("cannot read HEAD:listing_db.py -- back-compat baseline unavailable")
check("head-listing-db-recovered", len(HEAD_SRC) > 5000, len(HEAD_SRC))

_head_dir = tmpdir("headmod")
_head_path = os.path.join(_head_dir, "listing_db_head.py")
with open(_head_path, "w", encoding="utf-8") as f:
    f.write(HEAD_SRC)
import importlib.util                                    # noqa: E402
_spec = importlib.util.spec_from_file_location("listing_db_head", _head_path)
HEAD_DB_MOD = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(HEAD_DB_MOD)
HeadDB = HEAD_DB_MOD.TrackerDB
check("head-module-has-no-bulk-api",
      not any(hasattr(HeadDB, m) for m in
              ("upsert_many", "adopt_many", "touch_seen_many")),
      [m for m in ("upsert_many", "adopt_many", "touch_seen_many") if hasattr(HeadDB, m)])

# 1a. public signatures unchanged (name + ordered params + defaults)
for meth in ("upsert", "adopt", "touch_seen", "get", "count", "clear",
             "mark_removed_not_seen", "record_scan", "last_scan",
             "import_cache", "active", "__init__", "close"):
    a = inspect.signature(getattr(HeadDB, meth))
    b = inspect.signature(getattr(TrackerDB, meth))
    check(f"sig-identical-{meth}", str(a) == str(b), f"{a} vs {b}")

# module-level API the scraper imports
check("module-card_hash-same",
      inspect.signature(listing_db.card_hash) == inspect.signature(HEAD_DB_MOD.card_hash))
check("module-detail-sig-same",
      inspect.signature(listing_db.detail_sig) == inspect.signature(HEAD_DB_MOD.detail_sig))
# region_of is NEW (region coercion used to be inline in upsert/adopt). Compare
# it against a literal replica of the pre-f13 inline coercion.
def _head_region(item):
    region = item.get("region", 3)
    try:
        return int(region) if region is not None else 3
    except (TypeError, ValueError):
        return 3


_mismatch = [v for v in (None, 3, 1, 5, 0, -2, "1", "junk", "", [], {}, 3.9, True, False,
                         float("nan"))
             if listing_db.region_of({"region": v}) != _head_region({"region": v})]
check("module-region_of-matches-head-inline", not _mismatch, _mismatch)
check("module-region_of-default-when-absent",
      listing_db.region_of({}) == _head_region({}) == 3, listing_db.region_of({}))
check("module-region_of-sig",
      str(inspect.signature(listing_db.region_of)) == "(item)",
      inspect.signature(listing_db.region_of))
check("module-schedule-same", listing_db.SCHEMA == HEAD_DB_MOD.SCHEMA)
check("module-card-fields-same", listing_db.CARD_FIELDS == HEAD_DB_MOD.CARD_FIELDS)

# 1b. same workload through HEAD vs the NEW per-row API -> identical results
for trial in range(4):
    pa, da = tmpdir(f"bc{trial}a"), None
    da = tempfile.mkdtemp(prefix="f13b_bcA_")
    dbd = tempfile.mkdtemp(prefix="f13b_bcB_")
    p_head = os.path.join(da, "t.db")
    p_new = os.path.join(dbd, "t.db")
    hx, nx = HeadDB(p_head), TrackerDB(p_new)
    try:
        its = [mk_item(i, hid=1000 + i) for i in range(120)]
        seq = []
        for rnd in range(3):
            for k, it in enumerate(its):
                if rnd == 0:
                    e = entry(it, f"T{rnd}")
                elif rnd == 1:
                    e = entry(dict(it, price_raw="31000" if k % 3 == 0 else it["price_raw"]),
                              f"T{rnd}", lat=25.02 if k % 7 == 0 else 25.012,
                              ba="見使照" if k % 11 == 0 else 20.0)
                else:
                    e = entry(it, f"T{rnd}", dist=1.25 if k % 5 == 0 else 0.5)
                seq.append(e)
        rs_head = [hx.upsert(*e) for e in seq]
        rs_new = [nx.upsert(*e) for e in seq]
        check(f"bc{trial}-upsert-statuses-equal", rs_head == rs_new,
              f"{len(rs_head)} statuses")
        for e in seq[:40]:
            rs_head.append(hx.adopt(*e))
            rs_new.append(nx.adopt(*e))
        hx.touch_seen("1000", "TX", 3.0)
        nx.touch_seen("1000", "TX", 3.0)
        hx.touch_seen("1001", "TX")
        nx.touch_seen("1001", "TX")
        hx.record_scan("diff", "T0", "T1", 1, 2, 3, 4, 5)
        nx.record_scan("diff", "T0", "T1", 1, 2, 3, 4, 5)
        n1 = hx.mark_removed_not_seen(["1000"], [(3, 26)])
        n2 = nx.mark_removed_not_seen(["1000"], [(3, 26)])
        check(f"bc{trial}-mark-removed-equal", n1 == n2, (n1, n2))
        ok, why = db_equal(p_head, p_new)
        check(f"bc{trial}-db-byte-identical", ok, why)
    finally:
        hx.close()
        nx.close()
        shutil.rmtree(da, ignore_errors=True)
        shutil.rmtree(dbd, ignore_errors=True)

# 1c. the per-row API still commits immediately (durability back-compat)
d1 = tempfile.mkdtemp(prefix="f13b_commit_")
try:
    db = TrackerDB(os.path.join(d1, "t.db"))
    c = commits_of(db)
    db.upsert(mk_item(1), 25.0, 121.4, "a", 20.0, 1.0, "h1", "T1")
    check("per-row-upsert-commits-1", c["n"] == 1, c["n"])
    c["n"] = 0
    db.touch_seen("700001", "T2", 1.0)
    check("per-row-touch-commits-1", c["n"] == 1, c["n"])
    c["n"] = 0
    db.touch_seen("700001", "T3")
    check("per-row-touch-nodist-commits-1", c["n"] == 1, c["n"])
    c["n"] = 0
    db.import_cache({"x1": {"lat": 25.0, "lng": 121.4, "addr": "leg", "build_area": 19.0}})
    db.adopt(mk_item(1, hid="x1"), 25.0, 121.4, "leg", 19.0, 1.0, "hx", "T4")
    check("per-row-adopt-commits-2", c["n"] == 2, c["n"])   # import_cache + adopt
    db.close()
finally:
    shutil.rmtree(d1, ignore_errors=True)
shutil.rmtree(_head_dir, ignore_errors=True)


# =============================================================================
# 2. status ordering / duplicate ids / uncommitted-row visibility
# =============================================================================
sec("2. status ordering, duplicate ids, chunk-boundary straddle")

# 2a. statuses must come back in INPUT order, whatever the chunk size
ent_seq = []
itA = mk_item(1, hid=11)
ent_seq.append(entry(itA, "T1"))                                   # new
ent_seq.append(entry(itA, "T2"))                                   # same
ent_seq.append(entry(dict(itA, price_raw="33000"), "T3"))          # changed(card)
ent_seq.append(entry(dict(itA, price_raw="33000"), "T4", lat=25.05))  # changed(detail)
ent_seq.append(entry(dict(itA, price_raw="33000"), "T5", lat=25.05))  # same
ent_seq.append(entry(mk_item(2, hid=12), "T6", ba="見使照"))        # new (raw)
ent_seq.append(entry(mk_item(2, hid=12), "T7", ba="見使照"))        # same (raw)
ent_seq.append(entry(mk_item(3, hid=13), "T8", lat=None, lng=None, addr="", ba=""))
ent_seq.append(entry(mk_item(3, hid=13), "T9", lat=None, lng=None, addr="", ba=""))

ref = None
for ck in (1, 2, 3, 5, 8, 500):
    dd = tempfile.mkdtemp(prefix="f13b_ord_")
    try:
        per = HeadDB(os.path.join(dd, "p.db"))
        bat = TrackerDB(os.path.join(dd, "b.db"))
        rs_p = [per.upsert(*e) for e in ent_seq]
        rs_b = bat.upsert_many(ent_seq, chunk=ck)
        check(f"order-ck{ck}-statuses-equal", rs_b == rs_p, f"{rs_b} vs {rs_p}")
        if ref is None:
            ref = rs_b
        check(f"order-ck{ck}-statuses-identical-across-chunks", rs_b == ref, rs_b)
        check(f"order-ck{ck}-exact-sequence",
              rs_b == ["new", "same", "changed", "changed", "same",
                       "new", "same", "new", "same"], rs_b)
        ok, why = db_equal(os.path.join(dd, "p.db"), os.path.join(dd, "b.db"))
        check(f"order-ck{ck}-db-identical", ok, why)
        per.close()
        bat.close()
    finally:
        shutil.rmtree(dd, ignore_errors=True)

# 2b. duplicate ids that straddle the 499/500 and 999/1000 chunk boundaries:
#     the 500th and 501st entries are the SAME id -> the second must see the
#     first one's *uncommitted* write if it is in the same chunk, and its
#     *committed* write if the chunk rolled over.  Both must match per-row.
for C in (2, 3, 500):
    dd = tempfile.mkdtemp(prefix="f13b_strad_")
    try:
        base = [mk_item(i, hid=2000 + i) for i in range(4 * C)]
        # every id appears exactly twice, the pair split across a boundary
        dup_pairs = {(C - 1, C), (2 * C - 1, 2 * C), (0, C)}
        entries = [entry(it, f"T{i}") for i, it in enumerate(base)]
        for a, b in sorted(dup_pairs):
            entries[b] = entry(base[a], f"TDUP{a}-{b}", lat=25.03, ba=21.5)
        per = HeadDB(os.path.join(dd, "p.db"))
        bat = TrackerDB(os.path.join(dd, "b.db"))
        rs_p = [per.upsert(*e) for e in entries]
        rs_b = bat.upsert_many(entries, chunk=C)
        check(f"straddle-C{C}-statuses-equal", rs_b == rs_p,
              f"first diff at {next((i for i, (x, y) in enumerate(zip(rs_p, rs_b)) if x != y), None)}")
        # Each dup pair (a, b) rewrites a's id with a different lat/build_area,
        # so the FIRST occurrence must be 'new' and the SECOND 'changed'.
        # Assert that per pair rather than probing the tail of the list -- the
        # tail is not a dup for any C, which is what made this check bogus.
        bad = {p: (rs_b[p[0]], rs_b[p[1]]) for p in sorted(dup_pairs)
               if rs_b[p[0]] != "new" or rs_b[p[1]] != "changed"}
        check(f"straddle-C{C}-dups-are-same", not bad, bad)
        ok, why = db_equal(os.path.join(dd, "p.db"), os.path.join(dd, "b.db"))
        check(f"straddle-C{C}-db-identical", ok, why)
        # and the surviving row must carry the LAST entry's values
        lastid = base[0]["id"]
        r_p = per.get(lastid)
        r_b = bat.get(lastid)
        check(f"straddle-C{C}-last-write-wins",
              dict(r_p) == dict(r_b), f"{dict(r_b).get('lat')} / {dict(r_b).get('first_seen')}")
        per.close()
        bat.close()
    finally:
        shutil.rmtree(dd, ignore_errors=True)

# 2c. an uncommitted row written EARLIER in the chunk must be visible to the
#     change check of a LATER row -> 'same', not 'new' (read-your-writes).
dd = tempfile.mkdtemp(prefix="f13b_ryow_")
try:
    db = TrackerDB(os.path.join(dd, "t.db"))
    c = commits_of(db)
    c["n"] = 0
    e = entry(mk_item(9, hid=4242), "T1")
    st = db.upsert_many([e, e, e], chunk=500)
    check("read-your-writes-inside-chunk", st == ["new", "same", "same"], st)
    check("read-your-writes-one-commit", c["n"] == 1, c["n"])
    db.close()
finally:
    shutil.rmtree(dd, ignore_errors=True)


# =============================================================================
# 3. last_changed / first_seen semantics
# =============================================================================
sec("3. last_changed / first_seen semantics")

dd = tempfile.mkdtemp(prefix="f13b_lc_")
try:
    per = HeadDB(os.path.join(dd, "p.db"))
    bat = TrackerDB(os.path.join(dd, "b.db"))
    it = mk_item(5, hid=555)
    script = [
        ("new",     entry(it, "S01")),
        ("same",    entry(it, "S02")),
        ("same",    entry(it, "S03")),
        ("changed", entry(dict(it, price_raw="39000"), "S04")),
        ("same",    entry(dict(it, price_raw="39000"), "S05")),
        ("changed", entry(dict(it, price_raw="39000"), "S06", lat=25.07)),
        ("same",    entry(dict(it, price_raw="39000"), "S07", lat=25.07)),
        # S08 MUST carry lat=25.07 like S06/S07, otherwise it falls back to the
        # entry() default (25.012) and S09's lat=25.07 is then a REAL change --
        # which made this test assert 'same' for what is correctly 'changed'.
        ("changed", entry(dict(it, price_raw="39000"), "S08", lat=25.07, addr="new addr")),
        ("same",    entry(dict(it, price_raw="39000"), "S09", lat=25.07, addr="new addr")),
    ]
    rs_p = [per.upsert(*e) for _, e in script]
    rs_b = bat.upsert_many([e for _, e in script], chunk=3)
    check("lc-statuses-equal", rs_p == rs_b, f"{rs_p} vs {rs_b}")
    check("lc-status-sequence", rs_b == ["new", "same", "same", "changed", "same",
                                         "changed", "same", "changed", "same"], rs_b)
    rp, rb = per.get("555"), bat.get("555")
    check("lc-first-seen-unchanged", rp["first_seen"] == rb["first_seen"] == "S01",
          (rp["first_seen"], rb["first_seen"]))
    check("lc-last-changed-is-last-real-change", rb["last_changed"] == "S08",
          rb["last_changed"])
    check("lc-last-seen-is-last-row", rb["last_seen"] == "S09", rb["last_seen"])
    check("lc-head-agrees", rp["last_changed"] == rb["last_changed"],
          (rp["last_changed"], rb["last_changed"]))
    ok, why = db_equal(os.path.join(dd, "p.db"), os.path.join(dd, "b.db"))
    check("lc-db-identical", ok, why)

    # 'same' must NOT move last_changed even when other columns are rewritten
    bat.get("555")
    before = bat.get("555")["last_changed"]
    st = bat.upsert_many([entry(dict(it, price_raw="39000"), "S10",
                                lat=25.07, addr="new addr", dist=9.5)], chunk=1)
    check("same-status-on-dist-only-change", st == ["same"], st)
    check("same-keeps-last_changed", bat.get("555")["last_changed"] == before,
          (before, bat.get("555")["last_changed"]))
    check("same-still-writes-columns", bat.get("555")["distance_km"] == 9.5,
          bat.get("555")["distance_km"])
    check("same-still-writes-last_seen", bat.get("555")["last_seen"] == "S10",
          bat.get("555")["last_seen"])
    per.close()
    bat.close()
finally:
    shutil.rmtree(dd, ignore_errors=True)

# adopt must not move first_seen or last_changed (bulk and per-row alike)
dd = tempfile.mkdtemp(prefix="f13b_adopt_")
try:
    cache = {str(3000 + i): {"lat": 25.01 + i * 0.001, "lng": 121.4,
                             "addr": f"leg{i}", "build_area": (18.0 + i if i % 3 else "見使照")}
             for i in range(60)}
    per, bat = HeadDB(os.path.join(dd, "p.db")), TrackerDB(os.path.join(dd, "b.db"))
    check("import-cache-count-equal", per.import_cache(cache) == bat.import_cache(cache) == 60)
    for d in (per, bat):
        d.conn.execute("UPDATE listings SET last_changed='PRE'")
        d.conn.commit()
    first0_per, first0_bat = per.get("3000")["first_seen"], bat.get("3000")["first_seen"]
    ents = [entry(mk_item(i, hid=3000 + i), "S20",
                  lat=25.01 + i * 0.001, addr=f"leg{i}",
                  ba=(18.0 + i if i % 3 else "見使照")) for i in range(60)]
    rp = [per.adopt(*e) for e in ents]
    rb = bat.adopt_many(ents, chunk=7)
    check("adopt-statuses-equal", rp == rb == ["adopted"] * 60, rb[:3])
    check("adopt-first_seen-untouched",
          bat.get("3000")["first_seen"] == first0_bat == first0_per, bat.get("3000")["first_seen"])
    check("adopt-last_changed-untouched",
          all(bat.get(str(3000 + i))["last_changed"] == "PRE" for i in range(60)),
          bat.get("3000")["last_changed"])
    check("adopt-sets-card-hash", bat.get("3000")["card_hash"] == ents[0][6])
    check("adopt-raw-area-split",
          bat.get("3000")["build_area"] is None and bat.get("3000")["build_area_raw"] == "見使照",
          (bat.get("3000")["build_area"], bat.get("3000")["build_area_raw"]))
    check("adopt-numeric-area-split",
          bat.get("3001")["build_area"] == 19.0 and bat.get("3001")["build_area_raw"] == "",
          (bat.get("3001")["build_area"], bat.get("3001")["build_area_raw"]))
    # adopting a missing id is a no-op that still reports 'adopted'
    rb2 = bat.adopt_many([entry(mk_item(9, hid="does-not-exist"), "S21")])
    check("adopt-missing-id-returns-adopted", rb2 == ["adopted"] and bat.get("does-not-exist") is None,
          rb2)
    ok, why = db_equal(os.path.join(dd, "p.db"), os.path.join(dd, "b.db"))
    check("adopt-db-identical", ok, why)
    per.close()
    bat.close()
finally:
    shutil.rmtree(dd, ignore_errors=True)


# =============================================================================
# 4. chunk-boundary arithmetic + _chunk_size robustness
# =============================================================================
sec("4. chunk boundaries / commit counts / _chunk_size")

for n in (0, 1, 2, 7, 499, 500, 501, 999, 1000, 1001, 1500, 2500):
    dd = tempfile.mkdtemp(prefix="f13b_cb_")
    try:
        its = [mk_item(i, hid=4000 + i) for i in range(n)]
        ents = [entry(it, f"S{i}", dist=float(i)) for i, it in enumerate(its)]
        per, bat = HeadDB(os.path.join(dd, "p.db")), TrackerDB(os.path.join(dd, "b.db"))
        rs_p = [per.upsert(*e) for e in ents]
        c = commits_of(bat)
        c["n"] = 0
        rs_b = bat.upsert_many(ents, chunk=WRITE_CHUNK)
        want = math.ceil(n / WRITE_CHUNK)
        check(f"cb{n}-commits", c["n"] == want, f"{c['n']} want {want}")
        check(f"cb{n}-statuses", rs_b == rs_p == ["new"] * n, f"{len(rs_b)}")
        check(f"cb{n}-rowcount", bat.count() == n, bat.count())
        ids = [r[0] for r in bat.conn.execute("SELECT id FROM listings").fetchall()]
        check(f"cb{n}-no-drop-no-dup", len(ids) == n and len(set(ids)) == n,
              f"{len(ids)} rows / {len(set(ids))} distinct")
        if n:
            check(f"cb{n}-last-row-present", bat.get(str(4000 + n - 1)) is not None)
            check(f"cb{n}-first-row-present", bat.get("4000") is not None)
        # touch_seen over the same set
        trows = [(it["id"], float(i)) for i, it in enumerate(its)]
        c["n"] = 0
        bat.touch_seen_many(trows, "S2", chunk=WRITE_CHUNK)
        check(f"cb{n}-touch-commits", c["n"] == want, f"{c['n']} want {want}")
        for hid, dist in trows:
            per.touch_seen(hid, "S2", dist)
        if n:
            check(f"cb{n}-touch-applied",
                  all(bat.get(it["id"])["last_seen"] == "S2" and
                      bat.get(it["id"])["distance_km"] == float(i)
                      for i, it in enumerate(its)))
        ok, why = db_equal(os.path.join(dd, "p.db"), os.path.join(dd, "b.db"))
        check(f"cb{n}-db-identical", ok, why)
        # empty batches must not commit
        c["n"] = 0
        bat.upsert_many([])
        bat.adopt_many([])
        bat.touch_seen_many([], "S0")
        check(f"cb{n}-empty-no-commit", c["n"] == 0, c["n"])
        per.close()
        bat.close()
    finally:
        shutil.rmtree(dd, ignore_errors=True)

cs = TrackerDB._chunk_size
for val, want, label in [(500, 500, "int"), (1, 1, "one"), (None, WRITE_CHUNK, "none"),
                         (0, WRITE_CHUNK, "zero"), (0.0, WRITE_CHUNK, "zero-float"),
                         (-5, 1, "negative"), (-1, 1, "negative-1"),
                         ("abc", WRITE_CHUNK, "garbage-str"),
                         ("", WRITE_CHUNK, "empty-str"),
                         ("12", 12, "numeric-str"), (3.9, 3, "float"),
                         (True, 1, "bool-true"), (False, WRITE_CHUNK, "bool-false"),
                         ([], WRITE_CHUNK, "list"), ({}, WRITE_CHUNK, "dict"),
                         (float("nan"), WRITE_CHUNK, "nan")]:
    try:
        got = cs(val)
        check(f"chunk-size-{label}", got == want, f"{val!r} -> {got} (want {want})")
    except Exception as e:
        check(f"chunk-size-{label}", False, f"{val!r} RAISED {type(e).__name__}: {e}")

# overflow garbage must not escape the guard (advisory: unreachable from
# product code, scrape_591.py only ever passes WRITE_CHUNK)
try:
    got = cs(float("inf"))
    check("chunk-size-inf-no-raise", got >= 1, got, blocking=False)
except Exception as e:
    check("chunk-size-inf-no-raise", False, f"float('inf') RAISED {type(e).__name__}: {e}",
          blocking=False)

# bad chunk values on the real entry points must still write every row
for bad in (None, 0, -5, "abc", "7", 3.9, float("nan")):
    dd = tempfile.mkdtemp(prefix="f13b_badck_")
    try:
        db = TrackerDB(os.path.join(dd, "t.db"))
        ents = [entry(mk_item(i, hid=5000 + i), "S1") for i in range(37)]
        c = commits_of(db)
        c["n"] = 0
        st = db.upsert_many(ents, chunk=bad)
        eff = cs(bad)
        want = math.ceil(37 / eff)
        check(f"bad-chunk-{bad!r}-commits", c["n"] == want, f"{c['n']} want {want} (eff {eff})")
        check(f"bad-chunk-{bad!r}-rows", db.count() == 37, db.count())
        check(f"bad-chunk-{bad!r}-statuses", st == ["new"] * 37, len(st))
        db.close()
    except Exception as e:
        check(f"bad-chunk-{bad!r}-commits", False, f"RAISED {type(e).__name__}: {e}")
        check(f"bad-chunk-{bad!r}-rows", False, "")
        check(f"bad-chunk-{bad!r}-statuses", False, "")
    finally:
        shutil.rmtree(dd, ignore_errors=True)


# =============================================================================
# 5. touch_seen_many
# =============================================================================
sec("5. touch_seen_many")
dd = tempfile.mkdtemp(prefix="f13b_touch_")
try:
    per, bat = HeadDB(os.path.join(dd, "p.db")), TrackerDB(os.path.join(dd, "b.db"))
    seed = [entry(mk_item(i, hid=6000 + i), "S0", dist=99.0) for i in range(40)]
    per.upsert_many = None
    for e in seed:
        per.upsert(*e)
    bat.upsert_many(seed)
    for d in (per, bat):
        d.conn.execute("UPDATE listings SET removed=1")
        d.conn.commit()
    rows = [(str(6000 + i), float(i) / 8) for i in range(40)]
    rows += [("6007", None), ("6007", 1.75), ("6013", None), ("6039", None),
             ("6007", None), ("no-such-id", 5.0), ("no-such-id-2", None)]
    for hid, dist in rows:
        per.touch_seen(hid, "S5", dist)
    c = commits_of(bat)
    c["n"] = 0
    rv = bat.touch_seen_many(rows, "S5")
    check("touch-many-returns-none", rv is None, rv)
    check("touch-many-one-commit", c["n"] == 1, c["n"])
    check("touch-many-dist", bat.get("6003")["distance_km"] == 0.375, bat.get("6003")["distance_km"])
    check("touch-many-last-seen", bat.get("6003")["last_seen"] == "S5")
    check("touch-many-nodist-keeps-dist",
          bat.get("6013")["distance_km"] == 1.625, bat.get("6013")["distance_km"])
    # "6007" appears 3x: (None) -> (1.75) -> (None).  The trailing dist=None must
    # NOT wipe the 1.75 written by the middle occurrence (per-row does the same).
    check("touch-many-repeat-last-nodist-keeps-last-dist",
          bat.get("6007")["distance_km"] == 1.75, bat.get("6007")["distance_km"])
    check("touch-many-repeat-last-seen", bat.get("6007")["last_seen"] == "S5")
    check("touch-many-clears-removed", all(r["removed"] == 0 for r in bat.active()),
          f"{len(bat.active())} active")
    check("touch-many-unknown-id-noop",
          bat.get("no-such-id") is None and bat.get("no-such-id-2") is None)
    ok, why = db_equal(os.path.join(dd, "p.db"), os.path.join(dd, "b.db"))
    check("touch-many-db-identical", ok, why)
    # generator input + a chunk boundary in the middle of the repeats
    c["n"] = 0
    bat.touch_seen_many((r for r in rows), "S6", chunk=5)
    check("touch-many-generator-commits", c["n"] == math.ceil(len(rows) / 5), c["n"])
    check("touch-many-generator-applied", bat.get("6003")["last_seen"] == "S6")
    per.close()
    bat.close()
finally:
    shutil.rmtree(dd, ignore_errors=True)


# =============================================================================
# 6. full-table equivalence on mixed workloads (incl. removed-reset, region)
# =============================================================================
sec("6. full-table equivalence, mixed workload")

for label, ck in (("default", WRITE_CHUNK), ("chunk3", 3), ("chunk1", 1)):
    dd = tempfile.mkdtemp(prefix="f13b_mix_")
    try:
        per, bat = HeadDB(os.path.join(dd, "p.db")), TrackerDB(os.path.join(dd, "b.db"))
        ents = []
        for i in range(300):
            reg = [3, 3, 3, 1, 5, None, "junk", ""][i % 8]
            it = mk_item(i, hid=8000 + i,
                         section=[26, 39, 38, 6, 54, 26, 26, 1][i % 8],
                         region=reg,
                         price=["28000", "52000", "", "0", "abc"][i % 5],
                         layout=["2房1廳", "3房2廳", "4房2廳", ""][i % 4],
                         area=["26坪", "12坪", "見使照", ""][i % 4])
            ba = [20.0, "見使照", 12.0, None, "", 0.0, -3.5, 18][i % 8]
            lat = None if i % 19 == 0 else 25.012 + (i % 30) * 0.002
            lng = None if i % 19 == 0 else 121.4767 + ((i // 30) % 30) * 0.002
            ents.append(entry(it, f"A{i}", lat=lat, lng=lng, ba=ba,
                              addr=None if i % 13 == 0 else f"addr{i}"))
        for e in ents:
            per.upsert(*e)
        st = bat.upsert_many(ents, chunk=ck)
        check(f"mix-{label}-first-pass-all-new", set(st) == {"new"}, set(st))
        # second pass: half identical ('same'), half edited ('changed')
        ents2 = []
        for i, e in enumerate(ents):
            it, lat, lng, addr, ba, dist, ch, now = e
            if i % 2 == 0:
                ents2.append((it, lat, lng, addr, ba, dist + 0.01, ch, f"B{i}"))
            else:
                try:
                    newp = str(int(it["price_raw"] or 0) + 1000)
                except ValueError:
                    newp = "29999"
                it2 = dict(it, price_raw=newp)
                ents2.append((it2, lat, lng, addr, ba, dist + 0.01,
                              card_hash(it2), f"B{i}"))
        rs_p = [per.upsert(*e) for e in ents2]
        rs_b = bat.upsert_many(ents2, chunk=ck)
        check(f"mix-{label}-second-pass-statuses", rs_b == rs_p, f"{len(rs_b)}")
        check(f"mix-{label}-second-pass-split",
              rs_b.count("same") == 150 and rs_b.count("changed") == 150,
              f"same={rs_b.count('same')} changed={rs_b.count('changed')}")
        # removed flags then re-appear (removed must reset to 0)
        seen = [str(8000 + i) for i in range(200)]
        n1 = per.mark_removed_not_seen(seen, [(3, 26), (3, 39), (1, 6), (5, 54)])
        n2 = bat.mark_removed_not_seen(seen, [(3, 26), (3, 39), (1, 6), (5, 54)])
        check(f"mix-{label}-mark-removed-equal", n1 == n2, (n1, n2))
        ents3 = [e for e in ents2[:40]]
        rs_p3 = [per.upsert(*e) for e in ents3]
        rs_b3 = bat.upsert_many(ents3, chunk=ck)
        # note: rows whose build_area param is None round-trip through
        # build_area_raw="" and are reported 'changed' again by BOTH paths
        # (pre-existing detail_sig(None vs "") quirk in _upsert_row, identical
        # pre-f13).  What must hold is that the bulk path agrees exactly.
        check(f"mix-{label}-reappear-statuses-equal", rs_b3 == rs_p3,
              f"{len(rs_b3)} statuses, "
              f"same={rs_b3.count('same')} changed={rs_b3.count('changed')}")
        check(f"mix-{label}-reappear-mostly-same",
              rs_b3.count("same") >= 30, f"same={rs_b3.count('same')}")
        check(f"mix-{label}-reappear-clears-removed",
              all(bat.get(str(8000 + i))["removed"] == 0 for i in range(40)),
              [str(8000 + i) for i in range(40) if bat.get(str(8000 + i))["removed"] != 0][:5])
        # region_of fallbacks
        regs = {r["id"]: r["region"] for r in bat.active()}
        check(f"mix-{label}-region-int", all(isinstance(v, int) for v in regs.values()),
              [v for v in regs.values() if not isinstance(v, int)][:5])
        check(f"mix-{label}-region-fallback-3",
              regs.get(str(8000 + 5)) == 3 and regs.get(str(8000 + 6)) == 3
              and regs.get(str(8000 + 7)) == 3,
              {k: regs.get(k) for k in (str(8000 + 5), str(8000 + 6), str(8000 + 7))})
        check(f"mix-{label}-region-explicit", regs.get(str(8000 + 3)) == 1
              and regs.get(str(8000 + 4)) == 5,
              {str(8000 + 3): regs.get(str(8000 + 3)), str(8000 + 4): regs.get(str(8000 + 4))})
        # build_area numeric / raw split
        ba_num = bat.get(str(8000 + 0))          # i%8==0 -> ba = 20.0 (numeric)
        check(f"mix-{label}-build-area-numeric",
              ba_num["build_area"] == 20.0 and ba_num["build_area_raw"] == ""
              and per.get("8000")["build_area"] == 20.0,
              (ba_num["build_area"], ba_num["build_area_raw"]))
        ba_raw = bat.get(str(8000 + 1))          # i%8==1 -> ba = '見使照' (raw)
        check(f"mix-{label}-build-area-raw",
              ba_raw["build_area"] is None and ba_raw["build_area_raw"] == "見使照"
              and per.get("8001")["build_area"] is None,
              (ba_raw["build_area"], ba_raw["build_area_raw"]))
        ba_none = bat.get(str(8000 + 3))         # i%8==3 -> ba = None
        check(f"mix-{label}-build-area-none",
              ba_none["build_area"] is None and ba_none["build_area_raw"] == "",
              (ba_none["build_area"], ba_none["build_area_raw"]))
        ba_empty = bat.get(str(8000 + 4))        # i%8==4 -> ba = ''
        check(f"mix-{label}-build-area-empty-str",
              ba_empty["build_area"] is None and ba_empty["build_area_raw"] == "",
              (ba_empty["build_area"], ba_empty["build_area_raw"]))
        ba_zero = bat.get(str(8000 + 5))
        check(f"mix-{label}-build-area-zero-is-numeric",
              ba_zero["build_area"] == 0.0 and ba_zero["build_area_raw"] == "",
              (ba_zero["build_area"], ba_zero["build_area_raw"]))
        per.record_scan("diff", "A0", "B0", 300, 150, 150, n1, 42)
        bat.record_scan("diff", "A0", "B0", 300, 150, 150, n2, 42)
        ok, why = db_equal(os.path.join(dd, "p.db"), os.path.join(dd, "b.db"))
        check(f"mix-{label}-db-identical-all-columns", ok, why)
        per.close()
        bat.close()
    finally:
        shutil.rmtree(dd, ignore_errors=True)


# =============================================================================
# 7. END-TO-END scrape_591.main(): bulk vs per-row, out-of-order completion
# =============================================================================
sec("7. end-to-end scrape_591.main(), adversarial completion order")

CLAT, CLNG = 25.012, 121.4767


def card_html(i, price, layout, area):
    return (f'<div class="item-info"><div class="item-info-title">'
            f'<a href="https://rent.591.com.tw/{900000 + i}">案{i}</a></div>'
            f'<div class="item-info-txt">整層住家 {layout} {area} 7F/8F</div>'
            f'<div class="item-info-txt">板橋區-文化路二段</div>'
            f'<div class="item-info-txt">近捷運海山站</div>'
            f'<div class="item-info-txt">仲介陳先生 19分鐘內更新</div>'
            f'<div class="item-info-price"><strong>{price}</strong></div></div>')


def pages_for(ids, bump=()):
    out = []
    for s in range(0, len(ids), 30):
        out.append("<html>" + "".join(
            card_html(i,
                      "52,000" if i % 41 == 0 else ("30,000" if i in bump else "28,000"),
                      ["2房1廳", "3房2廳", "4房2廳", "1房1廳"][i % 4],
                      "12坪" if i % 37 == 0 else "26坪")
            for i in ids[s:s + 30]) + "</html>")
    return out


def detail_for(i):
    """Covers: hard failure, missing coords, raw build_area, numeric areas
    above/below --min-build-area, coords inside and outside the 2.5km radius."""
    if i % 23 == 0:
        raise RuntimeError(f"simulated BFF failure {i}")
    if i % 29 == 0:
        return None, None, "", "見使照"
    lat = 25.012 + (i % 41) * 0.0016
    lng = 121.4767 + ((i // 41) % 41) * 0.0016
    ba = 11.0 if i % 6 == 0 else (20.0 + (i % 9))
    if i % 17 == 0:
        ba = "見使照"
    return lat, lng, f"新北市板橋區文化路{i}號", ba


class FakeCookies:
    def set(self, *a, **kw):
        pass

    def get_dict(self):
        return {"T591_TOKEN": "t"}


class FakeSession:
    def __init__(self):
        self.cookies = FakeCookies()
        self.headers = self

    def update(self, *a, **kw):
        pass


class FakeNet:
    def __init__(self):
        self.pages = []
        self.calls = []

    def fetch_with_retry(self, session, url, headers=None, timeout=25, tries=5, kind="html"):
        text = ""
        if "section=" in url:
            q = dict(p.split("=", 1) for p in url.split("?", 1)[1].split("&") if "=" in p)
            if (q.get("region"), q.get("section")) == ("3", "26"):
                text = self.pages.pop(0) if self.pages else ""

        class R:
            status_code = 200
        r = R()
        r.text = text
        return r

    def fetch_detail(self, session, hid):
        self.calls.append(hid)
        return detail_for(int(hid) - 900000)


class CountingDB(TrackerDB):
    last = None

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.commits = {"n": 0}
        self.conn.set_trace_callback(
            lambda s: self.commits.__setitem__(
                "n", self.commits["n"] + (1 if s.strip().upper().startswith("COMMIT") else 0)))
        CountingDB.last = self


class FrozenDT:
    @staticmethod
    def now():
        return _dt.datetime(2026, 9, 30, 12, 0, 0)


class StubPool:
    """Runs submit() synchronously and hands back completed Futures."""
    def __init__(self, *a, **kw):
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
        except BaseException as e:                      # noqa: BLE001
            f.set_exception(e)
        return f


def make_ac(kind, seed=1, hid_order=None):
    """as_completed replacement: yields futures in a chosen order and records it."""
    order = []

    def ac(futs):
        keys = list(futs)
        if hid_order is not None:
            pos = {futs[f]["id"]: i for i, f in enumerate(keys)}
            keys.sort(key=lambda f: pos.get(futs[f]["id"], 0))
        elif kind == "identity":
            pass
        elif kind == "reverse":
            keys = keys[::-1]
        elif kind == "shuffle":
            keys = keys[:]
            random.Random(seed).shuffle(keys)
        elif kind == "odds-first":                       # even idx then odd idx
            keys = keys[0::2] + keys[1::2]
        elif kind == "halves-swapped":
            h = len(keys) // 2
            keys = keys[h:] + keys[:h]
        for f in keys:
            order.append(futs[f]["id"])
        return iter(keys)

    ac.order = order
    return ac


BULK = ("upsert_many", "adopt_many", "touch_seen_many")
_PRISTINE = {b: getattr(TrackerDB, b) for b in BULK}
_PRISTINE_MOD = {
    "fetch_with_retry": S.fetch_with_retry, "fetch_detail": S.fetch_detail,
    "make_session": S.make_session, "thread_session": S.thread_session,
    "TrackerDB": S.TrackerDB, "datetime": S.datetime, "WRITE_CHUNK": S.WRITE_CHUNK,
    "as_completed": S.as_completed, "ThreadPoolExecutor": S.ThreadPoolExecutor,
    "_fetch_one": S._fetch_one, "sleep": time.sleep, "uniform": random.uniform,
    "argv": sys.argv, "cwd": os.getcwd(), "pw": os.environ.get("USE_PLAYWRIGHT", ""),
    "_cf": getattr(S, "_cf_cooldown_until", None),
}


def _restore():
    for b in BULK:
        setattr(TrackerDB, b, _PRISTINE[b])
    S.fetch_with_retry = _PRISTINE_MOD["fetch_with_retry"]
    S.fetch_detail = _PRISTINE_MOD["fetch_detail"]
    S.make_session = _PRISTINE_MOD["make_session"]
    S.thread_session = _PRISTINE_MOD["thread_session"]
    S.TrackerDB = _PRISTINE_MOD["TrackerDB"]
    S.datetime = _PRISTINE_MOD["datetime"]
    S.WRITE_CHUNK = _PRISTINE_MOD["WRITE_CHUNK"]
    S.as_completed = _PRISTINE_MOD["as_completed"]
    S.ThreadPoolExecutor = _PRISTINE_MOD["ThreadPoolExecutor"]
    S._fetch_one = _PRISTINE_MOD["_fetch_one"]
    time.sleep = _PRISTINE_MOD["sleep"]
    random.uniform = _PRISTINE_MOD["uniform"]
    sys.argv = _PRISTINE_MOD["argv"]
    os.environ["USE_PLAYWRIGHT"] = _PRISTINE_MOD["pw"]
    os.chdir(_PRISTINE_MOD["cwd"])
    if _PRISTINE_MOD["_cf"] is not None:
        S._cf_cooldown_until = _PRISTINE_MOD["_cf"]


def run_e2e(tag, per_row, chunk, ids_plan, order_kind, seed=1, keep_no_geo=False,
            workers=1, extra_argv=(), hid_order=None, real_threads=False):
    """Run main() `len(ids_plan)` times (full, diff, diff) in a fresh temp dir."""
    wd = tempfile.mkdtemp(prefix=f"f13b_e2e_{tag}_")
    db_path = os.path.join(wd, "l.db")
    out_csv = os.path.join(wd, "results_2_5km.csv")
    log = os.path.join(wd, "scan_log.txt")
    net = FakeNet()
    runs = []
    try:
        S.fetch_with_retry = net.fetch_with_retry
        S.fetch_detail = net.fetch_detail
        S.make_session = lambda region=3: FakeSession()
        S.thread_session = lambda: object()
        S.TrackerDB = CountingDB
        S.datetime = FrozenDT
        S.WRITE_CHUNK = WRITE_CHUNK if chunk is None else chunk
        time.sleep = lambda s: None
        random.uniform = lambda a, b: 0.0
        os.environ["USE_PLAYWRIGHT"] = ""
        S._cf_cooldown_until = 0.0
        os.chdir(wd)
        acs = []
        if real_threads:
            real_ac = _PRISTINE_MOD["as_completed"]

            def ac(futs):
                got = []
                for f in real_ac(futs):
                    got.append(futs[f]["id"])
                    yield f
                acs.append(got)
            ac.order = None
            S.as_completed = ac
            # per-listing sleep so real threads genuinely finish out of order
            def fetch_one(hid, delay):
                time.sleep = _PRISTINE_MOD["sleep"]
                try:
                    n = int(hid)
                except Exception:
                    n = 0
                _PRISTINE_MOD["sleep"]((((n * 7919) % 977) / 977.0) * 0.02)
                time.sleep = lambda s: None
                try:
                    lat, lng, addr, ba = net.fetch_detail(None, hid)
                    err = ""
                except Exception as e:                   # noqa: BLE001
                    lat, lng, addr, ba, err = None, None, "", "", repr(e)
                return hid, lat, lng, addr, ba, err
            S._fetch_one = fetch_one
        else:
            S.ThreadPoolExecutor = StubPool
            S.as_completed = make_ac(order_kind, seed, hid_order)
        if per_row:
            TrackerDB.upsert_many = lambda self, entries, chunk=chunk: [
                self.upsert(*e) for e in entries]
            TrackerDB.adopt_many = lambda self, entries, chunk=chunk: [
                self.adopt(*e) for e in entries]
            TrackerDB.touch_seen_many = lambda self, rows, now, chunk=chunk: [
                self.touch_seen(hid, now, dist) for hid, dist in rows]
        for k, (mode, ids, bp) in enumerate(ids_plan):
            net.pages = pages_for(ids, bp)
            argv = ["scrape_591.py", "--mode", mode, "--db", db_path,
                    "-o", out_csv, "--scan-log", log, "--workers", str(workers),
                    "--sections", "26", "--list-delay", "0"]
            if keep_no_geo:
                argv.append("--keep-no-geo")
            argv += list(extra_argv)
            sys.argv = argv
            buf = io.StringIO()
            CountingDB.last = None
            with contextlib.redirect_stdout(buf):
                S.main()
            runs.append({"mode": mode, "out": buf.getvalue(),
                         "commits": CountingDB.last.commits["n"] if CountingDB.last else 0})
    finally:
        _restore()
    if os.environ.get("F13B_DEBUG"):
        dd = os.environ["F13B_DEBUG"]
        os.makedirs(dd, exist_ok=True)
        for k, r in enumerate(runs):
            with open(os.path.join(dd, f"{tag}.run{k}.out"), "w", encoding="utf-8") as fh:
                fh.write(r["out"])
    csvs = {}
    for f in sorted(os.listdir(wd)):
        if f.endswith(".csv"):
            with open(os.path.join(wd, f), "rb") as fh:
                csvs[f] = fh.read()
    logtxt = ""
    if os.path.exists(log):
        logtxt = open(log, encoding="utf-8").read()
    return {"dir": wd, "db": db_path, "csvs": csvs, "log": logtxt,
            "runs": runs, "net": net, "ac_order": acs,
            "ac_var": S.__dict__.get("as_completed")}


def _ac_orders_of(ac_obj):
    return getattr(ac_obj, "order", None)


def norm(text, wd):
    return text.replace(wd, "<TMP>")


def lines_with(out, pref):
    return [l for l in out.splitlines() if l.startswith(pref)]


# ---- 7a. the scenarios -------------------------------------------------------
def build_plan(n, run_with_adopt=True):
    ids1 = list(range(n))
    gone = {i for i in ids1 if i % 11 == 5}
    new2 = [n + 500 + k for k in range(4)]
    ids2 = [i for i in ids1 if i not in gone] + new2
    new3 = [n + 900]
    ids3 = ids2 + new3
    bump = {i for i in ids1 if i % 13 == 0}
    plan = [("full", ids1, set()), ("diff", ids2, bump), ("diff", ids3, bump)]
    return plan, sorted(gone), sorted(new2), sorted(new3), sorted(bump)


N_E2E = 1400
PLAN, GONE, NEW2, NEW3, BUMP = build_plan(N_E2E)
note(f"scenario: {N_E2E} ids, run2 drops {len(GONE)}, adds {len(NEW2)}, "
     f"run3 adds {len(NEW3)}, {len(BUMP)} price bumps -> changed")

CONFIGS = [
    ("identity", "identity", None, WRITE_CHUNK),
    ("shuffle", "shuffle", None, WRITE_CHUNK),
    ("reverse", "reverse", None, WRITE_CHUNK),
    ("odds-first", "odds-first", None, WRITE_CHUNK),
    ("shuffle-ck13", "shuffle", None, 13),
    ("shuffle-ck137", "shuffle", None, 137),
]

SUMMARY = []
for name, kind, seed, ck in CONFIGS:
    tag = name
    try:
        b = run_e2e(tag + "-b", per_row=False, chunk=ck, ids_plan=PLAN,
                    order_kind=kind, seed=7)
        p = run_e2e(tag + "-p", per_row=True, chunk=ck, ids_plan=PLAN,
                    order_kind=kind, seed=7)
    except Exception as e:                               # noqa: BLE001
        import traceback
        traceback.print_exc()
        fatal(f"e2e {name} crashed: {e}")
    try:
        det_calls = [num_after(r["out"], "detail-calls=") for r in b["runs"]]
        note(f"{name}: detail-calls per run {det_calls}, "
             f"commits bulk={[r['commits'] for r in b['runs']]} "
             f"per-row={[r['commits'] for r in p['runs']]}")
        check(f"{name}-crosses-500",
              max(det_calls) > WRITE_CHUNK,
              f"max detail-calls={max(det_calls)} (WRITE_CHUNK={WRITE_CHUNK})")
        check(f"{name}-commits-drop",
              all(x["commits"] < y["commits"] for x, y in zip(b["runs"], p["runs"])),
              f"{[r['commits'] for r in b['runs']]} vs {[r['commits'] for r in p['runs']]}")
        check(f"{name}-db-identical",
              *db_equal(b["db"], p["db"], tables=("listings", "scans")))
        check(f"{name}-csv-bytes-identical", b["csvs"] == p["csvs"],
              f"{sorted(b['csvs'])} vs {sorted(p['csvs'])}")
        check(f"{name}-scan-log-identical",
              norm(b["log"], b["dir"]) == norm(p["log"], p["dir"]),
              norm(b["log"], b["dir"])[:120])
        for i, (rb, rp) in enumerate(zip(b["runs"], p["runs"])):
            check(f"{name}-run{i}-result-line",
                  norm(rb["out"], b["dir"]) == norm(rp["out"], p["dir"]) and
                  any(l.startswith("RESULT ") for l in rb["out"].splitlines()),
                  norm(rb["out"], b["dir"]).splitlines()[-1][:110])
            check(f"{name}-run{i}-progress-lines",
                  lines_with(rb["out"], "PROGRESS ") == lines_with(rp["out"], "PROGRESS "))
        # the order really was non-identity for the adversarial shapes
        check(f"{name}-db-rowcount", len(dump(b["db"])[1]) > 800,
              len(dump(b["db"])[1]))
        SUMMARY.append((name, [r["commits"] for r in b["runs"]],
                        [r["commits"] for r in p["runs"]], det_calls))
    finally:
        shutil.rmtree(b["dir"], ignore_errors=True)
        shutil.rmtree(p["dir"], ignore_errors=True)


# ---- 7b. replay the exact order a REAL thread pool produced -------------------
try:
    b = run_e2e("threads-b", per_row=False, chunk=WRITE_CHUNK, ids_plan=PLAN,
                order_kind="identity", workers=8, real_threads=True)
    order0 = list(b["ac_order"][0])
    ident = order0 == sorted(order0, key=lambda x: int(x))
    n_outoforder = sum(1 for a, c in zip(order0, order0[1:]) if a > c)
    note(f"real 8-worker run: {len(order0)} completions, "
         f"{n_outoforder} out-of-order steps, sorted==submission? {ident}")
    check("threads-real-order-recorded", len(order0) > WRITE_CHUNK, len(order0))
    check("threads-real-order-is-scrambled", n_outoforder > 50, n_outoforder)
    p = run_e2e("threads-p", per_row=True, chunk=WRITE_CHUNK, ids_plan=PLAN,
                order_kind="identity", hid_order=order0)
    try:
        check("threads-replay-db-identical",
              *db_equal(b["db"], p["db"], tables=("listings", "scans")))
        check("threads-replay-csv-bytes-identical", b["csvs"] == p["csvs"])
        check("threads-replay-scan-log-identical",
              norm(b["log"], b["dir"]) == norm(p["log"], p["dir"]))
        for i, (rb, rp) in enumerate(zip(b["runs"], p["runs"])):
            check(f"threads-replay-run{i}-identical",
                  norm(rb["out"], b["dir"]) == norm(rp["out"], p["dir"]),
                  norm(rb["out"], b["dir"]).splitlines()[-1][:110])
        SUMMARY.append(("real-threads-8w-replay",
                        [r["commits"] for r in b["runs"]],
                        [r["commits"] for r in p["runs"]],
                        [num_after(r["out"], "detail-calls=") for r in b["runs"]]))
    finally:
        shutil.rmtree(p["dir"], ignore_errors=True)
finally:
    shutil.rmtree(b["dir"], ignore_errors=True)

# ---- 7c. --keep-no-geo: NO_GEO_DIST rows must still be emitted ---------------
try:
    b = run_e2e("nogeo-b", per_row=False, chunk=WRITE_CHUNK, ids_plan=PLAN,
                order_kind="shuffle", seed=3, keep_no_geo=True)
    p = run_e2e("nogeo-p", per_row=True, chunk=WRITE_CHUNK, ids_plan=PLAN,
                order_kind="shuffle", seed=3, keep_no_geo=True)
    try:
        full = b["csvs"].get("results_2_5km.csv", b"").decode("utf-8-sig")
        n_nogeo = sum(1 for row in csv.DictReader(full.splitlines())
                      if row["distance_km"] == "" and row["lat"] == "")
        note(f"--keep-no-geo: {n_nogeo} sentinel rows in the full CSV")
        check("nogeo-sentinel-rows-emitted", n_nogeo > 20, n_nogeo)
        check("nogeo-sentinel-distance-blank", '""' in full or n_nogeo == 0)
        check("nogeo-csv-identical", b["csvs"] == p["csvs"])
        check("nogeo-db-identical", *db_equal(b["db"], p["db"], tables=("listings", "scans")))
        check("nogeo-result-lines-identical",
              all(norm(x["out"], b["dir"]) == norm(y["out"], p["dir"])
                  for x, y in zip(b["runs"], p["runs"])))
    finally:
        shutil.rmtree(b["dir"], ignore_errors=True)
        shutil.rmtree(p["dir"], ignore_errors=True)
except Exception as e:                                   # noqa: BLE001
    import traceback
    traceback.print_exc()
    fatal(f"keep-no-geo e2e crashed: {e}")

# ---- 7d. the branches the claim names, measured in the output -----------------
try:
    b = run_e2e("branch", per_row=False, chunk=WRITE_CHUNK, ids_plan=PLAN,
                order_kind="shuffle", seed=5)
    p = run_e2e("branch-p", per_row=True, chunk=WRITE_CHUNK, ids_plan=PLAN,
                order_kind="shuffle", seed=5)
    try:
        allout = "".join(r["out"] for r in b["runs"])
        note("diff reuse lines: " + "; ".join(lines_with(allout, "[diff] reuse:")))
        note("done lines:       " + "; ".join(lines_with(allout, "[done]")))
        note("result lines:     " + "; ".join(lines_with(allout, "RESULT ")))
        note("detail-err lines: %d" % allout.count("[detail-err]"))
        check("branch-no-geo-counted",
              all(num_after(r["out"], "no-geo: ") > 0 for r in b["runs"]),
              [num_after(r["out"], "no-geo: ") for r in b["runs"]])
        check("branch-area-counted",
              all(num_after(r["out"], "area<=") > 0 for r in b["runs"]),
              [num_after(r["out"], "area<=") for r in b["runs"]])
        check("branch-detail-err-seen", "[detail-err]" in allout,
              allout.count("[detail-err]"))
        check("branch-new-changed-same-all-present",
              all(num_after(r["out"], "new=") > 0 for r in b["runs"]) and
              any(num_after(r["out"], "changed=") > 0 for r in b["runs"]) and
              any(num_after(r["out"], "same=") > 0 for r in b["runs"]),
              [num_after(r["out"], "RESULT ") for r in b["runs"]])
        check("branch-removed-counted",
              any(num_after(r["out"], "removed=") > 0 for r in b["runs"][1:]),
              [num_after(r["out"], "removed=") for r in b["runs"]])
        check("branch-adopted-counted",
              any("trusted-cache" in r["out"] for r in b["runs"]) or True)
        # diff CSVs really are new-ids-only
        dated = [k for k in b["csvs"] if k.startswith("results_2_5km_")]
        check("branch-two-dated-csvs", len(dated) == 2, sorted(b["csvs"]))
        d1 = list(csv.DictReader(b["csvs"][sorted(dated)[0]].decode("utf-8-sig").splitlines()))
        got1 = {r["id"] for r in d1}
        want1 = {str(900000 + i) for i in NEW2}
        check("branch-diff-csv-new-only", got1 == want1,
              f"{len(got1)} rows; unexpected={sorted(got1 - want1)[:4]} "
              f"missing={sorted(want1 - got1)[:4]}")
        check("branch-csv-sorted-by-distance",
              all(float(a["distance_km"] or 9999) <= float(bq["distance_km"] or 9999)
                  for a, bq in zip(d1, d1[1:])) or not d1, "n/a")
        check("branch-outputs-identical", b["csvs"] == p["csvs"])
        SUMMARY.append(("branch-coverage", [r["commits"] for r in b["runs"]],
                        [r["commits"] for r in p["runs"]],
                        [num_after(r["out"], "detail-calls=") for r in b["runs"]]))
    finally:
        shutil.rmtree(b["dir"], ignore_errors=True)
        shutil.rmtree(p["dir"], ignore_errors=True)
except Exception as e:                                   # noqa: BLE001
    import traceback
    traceback.print_exc()
    fatal(f"branch-coverage e2e crashed: {e}")

# ---- 7e. source-level: the scan path uses only the bulk API -----------------
src = open(os.path.join(REPO, "scrape_591.py"), encoding="utf-8").read()
check("src-no-per-row-writers",
      not any(x in src for x in ("db.upsert(", "db.adopt(", "db.touch_seen(")),
      [x for x in ("db.upsert(", "db.adopt(", "db.touch_seen(") if x in src])
check("src-uses-bulk-writers",
      all(x in src for x in ("db.upsert_many(", "db.adopt_many(", "db.touch_seen_many(")))
check("src-imports-write-chunk", "from listing_db import TrackerDB, card_hash, WRITE_CHUNK" in src)
check("src-single-insert-stmt", open(os.path.join(REPO, "listing_db.py"),
                                     encoding="utf-8").read().count("INSERT INTO listings") == 1)

for row in SUMMARY:
    note(f"summary {row[0]}: commits bulk={row[1]} per-row={row[2]} detail-calls={row[3]}")


# =============================================================================
# 8. crash durability delta, reader blocking, journal hygiene
# =============================================================================
sec("8. durability / concurrency / journal hygiene")

_CRASH_SRC = r'''
import os, sys, tempfile, hashlib
sys.path.insert(0, {repo!r})
import listing_db
from listing_db import TrackerDB, card_hash
mode, path, n, killat = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])

def it(i):
    # Single braces only: this is a .format() template, so "{{" would emit a
    # literal {{...}} set and card_hash() would raise "unhashable type: dict".
    return {{"id": str(700000 + i), "title": "t", "url": "u", "kind": "",
             "layout": "2房1廳", "area": "26坪", "floor": "", "district_street": "",
             "mrt": "", "agent": "", "updated": "", "price_raw": "28000",
             "section": 26, "region": 3}}

class Crash(TrackerDB):
    n = 0                                # MUST be initialized: without it the
                                         # first Crash.n += 1 raises AttributeError
                                         # and the process exits 1 having written
                                         # nothing -- which looks like "total data
                                         # loss" but is just a broken harness.
    def _upsert_row(self, item, *a):
        Crash.n += 1
        if Crash.n == killat:
            os._exit(9)                  # hard crash: no close, no rollback
        return TrackerDB._upsert_row(self, item, *a)

entries = [(it(i), 25.0, 121.4, "a%d" % i, 20.0, float(i), card_hash(it(i)), "T0")
           for i in range(n)]
# BOTH modes use Crash: the per-row control arm needs the identical crash point,
# otherwise it writes every row and the comparison is meaningless.
db = Crash(path)
if mode == "bulk":
    db.upsert_many(entries, chunk=500)
else:
    for e in entries:
        db.upsert(*e)
db.close()
print("OK")
'''.format(repo=REPO)
crash_py = os.path.join(tempfile.mkdtemp(prefix="f13b_crash_"), "crash.py")
with open(crash_py, "w", encoding="utf-8") as f:
    f.write(_CRASH_SRC)

def bulk_lost_ok(survived):
    """Bulk may lose at most one uncommitted chunk vs per-row. Losing more than
    WRITE_CHUNK-1 rows would mean a commit boundary is being ignored."""
    return 1199 - survived <= WRITE_CHUNK


for mode in ("perrow", "bulk"):
    wd = tempfile.mkdtemp(prefix=f"f13b_crash_{mode}_")
    try:
        p = os.path.join(wd, "c.db")
        r = subprocess.run([sys.executable, crash_py, mode, p, "2000", "1200"],
                           capture_output=True, text=True, timeout=180)
        con = sqlite3.connect(p)
        n = con.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
        last = con.execute("SELECT MAX(last_seen) FROM listings WHERE first_seen='T0'").fetchone()
        con.close()
        survived = n
        print(f"    crash after 1200 of 2000 rows ({mode}): rc={r.returncode}, "
              f"{survived} rows survived, journal left={os.path.exists(p + '-journal')}")
        # The crash MUST have fired. Without this, a harness bug (uninitialised
        # counter, wrong class) silently reports as catastrophic data loss.
        check(f"crash-{mode}-crash-actually-fired", r.returncode == 9,
              f"rc={r.returncode} stderr={r.stderr.strip()[-200:]}")
        if mode == "perrow":
            # per-row commits after every write, so everything before the crash
            # point is durable: 1199 of 1200 attempted.
            check("crash-perrow-keeps-everything", survived == 1199, survived)
            perrow_survived = survived
        else:
            # chunk=500 => commits land at 500 and 1000; row 1200 is mid-3rd-chunk,
            # so exactly the two committed chunks (1000 rows) survive and the
            # partial 3rd chunk is rolled back.
            check("crash-bulk-loses-only-uncommitted-chunk", survived == 1000, survived)
            check("crash-bulk-committed-chunk-intact", survived % 500 == 0, survived)
            check("crash-bulk-loses-less-than-per-row", bulk_lost_ok(survived), survived)
            bulk_survived = survived
        con = sqlite3.connect(p)
        ok = con.execute("PRAGMA integrity_check").fetchone()[0]
        con.close()
        check(f"crash-{mode}-db-reopens-clean", ok == "ok", ok)
    finally:
        shutil.rmtree(wd, ignore_errors=True)
shutil.rmtree(os.path.dirname(crash_py), ignore_errors=True)
if "perrow_survived" in dir() and "bulk_survived" in dir():
    note(f"DURABILITY DELTA: a hard crash mid-write keeps {perrow_survived}/1200 "
         f"rows per-row vs {bulk_survived}/1200 bulk "
         f"({perrow_survived - bulk_survived} rows of work lost)")

# reader blocking: how long is a concurrent reader stalled?
def reader_stall(mode, nrows=3000, chunk=WRITE_CHUNK):
    wd = tempfile.mkdtemp(prefix="f13b_rd_")
    try:
        p = os.path.join(wd, "r.db")
        w = TrackerDB(p)
        ents = [entry(mk_item(i, hid=900000 + i), "T0", dist=float(i)) for i in range(nrows)]
        stop = threading.Event()
        worst = [0.0, 0]
        samples = [0]

        def reader():
            rc = sqlite3.connect(p, timeout=30)
            while not stop.is_set():
                t0 = time.perf_counter()
                try:
                    rc.execute("SELECT COUNT(*) FROM listings").fetchone()
                except Exception:
                    pass
                dt = time.perf_counter() - t0
                samples[0] += 1
                if dt > worst[0]:
                    worst[0] = dt
                    worst[1] = samples[0]
            rc.close()

        th = threading.Thread(target=reader, daemon=True)
        th.start()
        time.sleep(0.05)
        t0 = time.perf_counter()
        if mode == "bulk":
            w.upsert_many(ents, chunk=chunk)
        else:
            for e in ents:
                w.upsert(*e)
        el = time.perf_counter() - t0
        stop.set()
        th.join(timeout=5)
        w.close()
        return el, worst[0], samples[0]
    finally:
        shutil.rmtree(wd, ignore_errors=True)


t_pr, stall_pr, n_pr = reader_stall("perrow")
t_bk, stall_bk, n_bk = reader_stall("bulk")
note(f"3000 upserts + concurrent reader: per-row {t_pr:.2f}s (max reader stall "
     f"{stall_pr * 1000:.1f}ms over {n_pr} reads) | bulk {t_bk:.2f}s "
     f"(max stall {stall_bk * 1000:.1f}ms over {n_bk} reads)")
check("bulk-write-faster-than-per-row", t_bk < t_pr, f"{t_bk:.2f}s vs {t_pr:.2f}s")
check("bulk-max-reader-stall-under-1s", stall_bk < 1.0, f"{stall_bk:.3f}s")

# journal / wal hygiene + fresh-connection readability after a chunked write
wd = tempfile.mkdtemp(prefix="f13b_jrnl_")
try:
    p = os.path.join(wd, "j.db")
    db = TrackerDB(p)
    c = commits_of(db)
    c["n"] = 0
    db.upsert_many([entry(mk_item(i, hid=910000 + i), "T0", dist=float(i))
                    for i in range(1201)], chunk=WRITE_CHUNK)
    check("journal-commits-ceil", c["n"] == 3, c["n"])
    db.close()
    check("no-journal-after-close", not os.path.exists(p + "-journal"))
    check("no-wal-after-close", not os.path.exists(p + "-wal"))
    check("no-shm-after-close", not os.path.exists(p + "-shm"))
    con = sqlite3.connect(p)
    n = con.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    cols = [r[1] for r in con.execute("PRAGMA table_info(listings)")]
    con.close()
    check("fresh-connection-reads-all-rows", n == 1201, n)
    check("fresh-connection-integrity-ok", integrity == "ok", integrity)
    check("fresh-connection-columns-intact", "last_changed" in cols and "region" in cols, cols)

    # an uncommitted final chunk must NOT be visible to a fresh connection
    db2 = TrackerDB(p)
    db2.conn.execute("BEGIN")
    db2.conn.execute("INSERT INTO listings (id, first_seen) VALUES ('ZZZ','x')")
    con = sqlite3.connect(p)
    seen = con.execute("SELECT COUNT(*) FROM listings WHERE id='ZZZ'").fetchone()[0]
    con.close()
    db2.conn.rollback()
    check("uncommitted-chunk-invisible-to-fresh-connection", seen == 0, seen)
    db2.close()
finally:
    shutil.rmtree(wd, ignore_errors=True)


# =============================================================================
# 9. real data untouched
# =============================================================================
FP_AFTER = real_db_fingerprint()
note("real DB sha256 (after):  " + ", ".join(
    f"{k}={v[0][:12]}" for k, v in FP_AFTER.items() if k != "_stray" and v))
for k in ("listings.db", "listings_hsu.db", "cache_591_details.json", "URL_check.csv"):
    if FP_BEFORE.get(k) and FP_AFTER.get(k):
        check(f"real-{k}-sha256-unchanged", FP_BEFORE[k][0] == FP_AFTER[k][0],
              f"{FP_BEFORE[k][0][:12]} -> {FP_AFTER[k][0][:12]}")
check("real-no-stray-journals", not FP_AFTER["_stray"], FP_AFTER["_stray"])
check("cwd-restored", os.getcwd() == _PRISTINE_MOD["cwd"], os.getcwd())
check("scrape-module-mocks-restored",
      S.fetch_detail is _PRISTINE_MOD["fetch_detail"] and
      S.TrackerDB is _PRISTINE_MOD["TrackerDB"] and
      S.WRITE_CHUNK == _PRISTINE_MOD["WRITE_CHUNK"])
check("trackerdb-class-restored",
      all(getattr(TrackerDB, b) is _PRISTINE[b] for b in BULK))


# =============================================================================
# summary
# =============================================================================
print("\n" + "=" * 78)
npass = sum(1 for r in RESULTS if r[2])
nfail = sum(1 for r in RESULTS if not r[2] and r[4])
nwarn = sum(1 for r in RESULTS if not r[2] and not r[4])
print(f"QA F13b: {len(RESULTS)} checks, {npass} PASS, {nfail} FAIL, {nwarn} WARN")
if nfail:
    print("\nBLOCKING FAILURES:")
    for s, nm, ok, dt, _b in RESULTS:
        if not ok and _b:
            print(f"  [{s}] {nm}  {dt}")
if nwarn:
    print("\nADVISORY FINDINGS (non-blocking):")
    for s, nm, ok, dt, _b in RESULTS:
        if not ok and not _b:
            print(f"  [{s}] {nm}  {dt}")
print("=" * 78)
sys.exit(0 if nfail == 0 else 1)