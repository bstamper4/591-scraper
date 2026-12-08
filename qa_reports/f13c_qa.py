#!/usr/bin/env python3
"""QA F13c -- QUALITY-ASSURER's INDEPENDENT verification of f13.

This is NOT a re-run of the orchestrator's script. It is written from scratch
to test the f13 claim directly:

  "listing_db.py's upsert_many / adopt_many / touch_seen_many (commit once
   per WRITE_CHUNK=500 rows) are BEHAVIOURALLY INVISIBLE versus the original
   per-row upsert/adopt/touch_seen, and scrape_591.py calling them changes
   nothing observable."

Sections
  0  environment, real-DB fingerprint before
  1  public API back-compat vs PRE-F13 listing_db.py (git HEAD), signatures,
     immediate-commit durability, DB bytes on mixed workloads
  2  the CORE claim, engine level: random workloads through HEAD-per-row vs
     bulk-at-many-chunk-sizes -> statuses, DB bytes, commit counts
  3  _flush_details semantics: every branch counted exactly as the per-row path
     (n_new/n_changed/n_same, no_geo, n_area, diff gate, keep_no_geo, radius,
     area_ok, err path) -- compared against a per-row reference run of main()
  4  END-TO-END scrape_591.main(): bulk vs per-row across adversarial
     completion orders and chunk sizes; DB, CSVs, scan_log, stdout all compared
  5  chunk boundaries 499/500/501/999/1000 + _chunk_size garbage
  6  real listings.db / listings_hsu.db untouched, no journal/wal left

OFFLINE: every network call is mocked; every DB/output lives in a temp dir and
the process chdirs into it. No product file is modified.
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
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = HERE if os.path.exists(os.path.join(HERE, "listing_db.py")) else os.path.dirname(HERE)
sys.path.insert(0, REPO)

import listing_db                                    # noqa: E402
import scrape_591 as S                               # noqa: E402
from listing_db import TrackerDB, card_hash, WRITE_CHUNK   # noqa: E402

RESULTS = []
SECTION = ["?"]
VERBOSE = True


def check(name, cond, detail="", blocking=True):
    ok = bool(cond)
    RESULTS.append((SECTION[0], name, ok, detail, blocking))
    if VERBOSE:
        print(f"  {'PASS' if ok else ('FAIL' if blocking else 'WARN')}: {name}"
              + (f"  [{detail}]" if detail else ""), flush=True)
    return ok


def sec(t):
    SECTION[0] = t
    print(f"\n=== {t} ===", flush=True)


# Optional slice gate: F13C_SECTIONS="0,1,2,3" runs only those numbered
# sections. This box has ~3.9GB RAM with <1.5GB available and the full run has
# OOM'd before, so a slice is the documented escape hatch.
ONLY = {s.strip() for s in os.environ.get("F13C_SECTIONS", "").split(",") if s.strip()}


def sliced(tag):
    """True when this slice should execute."""
    return (not ONLY) or tag in ONLY


def note(msg):
    print(f"    -- {msg}", flush=True)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


REAL_FILES = ("listings.db", "listings_hsu.db", "cache_591_details.json",
              "URL_check.csv", "scan_log.txt")


def fingerprint():
    fp = {}
    for n in REAL_FILES:
        p = os.path.join(REPO, n)
        fp[n] = sha256(p) if os.path.exists(p) else None
    fp["_stray"] = sorted(f for f in os.listdir(REPO)
                          if f.endswith(("-journal", "-wal", "-shm")))
    return fp


def commits_of(db):
    c = {"n": 0}
    db.conn.set_trace_callback(
        lambda s: c.__setitem__("n", c["n"] + (1 if s.strip().upper().startswith("COMMIT")
                                               else 0)))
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
                return False, f"{t}: row {x[0]!r}\n      ref : {x}\n      bulk: {y}"
    return True, "identical"


def mk_item(i, price="28000", layout="2房1廳", area="26坪", hid=None,
            section=26, region=3):
    h = hid if hid is not None else 700000 + i
    return {"id": str(h), "title": f"物件{i}", "url": f"https://rent.591.com.tw/{h}",
            "kind": "整層住家", "layout": layout, "area": area, "floor": "5F/6F",
            "district_street": "板橋區-民生路一段", "mrt": "近捷運海山站",
            "agent": "仲介陳先生", "updated": "19分鐘內更新", "price_raw": price,
            "section": section, "region": region}


def entry(it, now, lat=25.012, lng=121.4767, addr=None, ba=20.0, dist=0.5):
    return (it, lat, lng, addr if addr is not None else f"addr{it['id']}",
            ba, dist, card_hash(it), now)


# =============================================================================
sec("0. environment / real-DB baseline")
# =============================================================================
FP0 = fingerprint()
note(f"python {sys.version.split()[0]}  WRITE_CHUNK={WRITE_CHUNK}")
check("write-chunk-is-500", WRITE_CHUNK == 500, WRITE_CHUNK)
check("real-dbs-exist", FP0["listings.db"] and FP0["listings_hsu.db"])
check("no-stray-journal-before", not FP0["_stray"], FP0["_stray"])

HEAD_SRC = subprocess.run(["git", "-C", REPO, "show", "HEAD:listing_db.py"],
                          capture_output=True, text=True, timeout=30).stdout
if not HEAD_SRC:
    check("head-source-available", False, "cannot read HEAD:listing_db.py")
    sys.exit(2)
import importlib.util                                    # noqa: E402
_hd = tempfile.mkdtemp(prefix="f13c_head_")
_hp = os.path.join(_hd, "lh.py")
open(_hp, "w", encoding="utf-8").write(HEAD_SRC)
_sp = importlib.util.spec_from_file_location("f13c_lh", _hp)
_lh = importlib.util.module_from_spec(_sp)
_sp.loader.exec_module(_lh)
HeadDB = _lh.TrackerDB
check("head-db-loaded", HeadDB is not None, len(HEAD_SRC))
check("head-has-no-bulk-api",
      not any(hasattr(HeadDB, m) for m in ("upsert_many", "adopt_many", "touch_seen_many")))

# =============================================================================
sec("1. public API back-compat vs pre-f13 listing_db.py")
# =============================================================================
for meth in ("upsert", "adopt", "touch_seen", "get", "count", "clear",
             "mark_removed_not_seen", "record_scan", "last_scan",
             "import_cache", "active", "__init__", "close"):
    a, b = inspect.signature(getattr(HeadDB, meth)), inspect.signature(getattr(TrackerDB, meth))
    check(f"sig-identical-{meth}", str(a) == str(b), f"{a}")

check("module-card-hash-identical", listing_db.card_hash is _lh.card_hash or
      inspect.signature(listing_db.card_hash) == inspect.signature(_lh.card_hash))
check("module-detail-sig-identical",
      inspect.signature(listing_db.detail_sig) == inspect.signature(_lh.detail_sig))
check("module-schema-identical", listing_db.SCHEMA == _lh.SCHEMA)
check("module-card-fields-identical", listing_db.CARD_FIELDS == _lh.CARD_FIELDS)
check("new-region_of-is-additive-only", not hasattr(_lh, "region_of"))


def _head_region(item):
    region = item.get("region", 3)
    try:
        return int(region) if region is not None else 3
    except (TypeError, ValueError):
        return 3


mm = [v for v in (None, 3, 1, 5, 0, -2, "1", "junk", "", [], {}, 3.9, True, False,
                  float("nan"), "0", " 4 ")
      if listing_db.region_of({"region": v}) != _head_region({"region": v})]
check("region_of-matches-head-inline-coercion", not mm, mm)
check("region_of-default-3", listing_db.region_of({}) == 3)

# immediate-commit durability of the per-row API is unchanged
d1 = tempfile.mkdtemp(prefix="f13c_c_")
try:
    db = TrackerDB(os.path.join(d1, "t.db"))
    c = commits_of(db)
    db.upsert(mk_item(1), 25.0, 121.4, "a", 20.0, 1.0, "h1", "T1")
    check("per-row-upsert-commits-immediately", c["n"] == 1, c["n"])
    c["n"] = 0
    db.touch_seen("700001", "T2", 1.0)
    check("per-row-touch-dist-commits-immediately", c["n"] == 1, c["n"])
    c["n"] = 0
    db.touch_seen("700001", "T3")
    check("per-row-touch-nodist-commits-immediately", c["n"] == 1, c["n"])
    c["n"] = 0
    db.import_cache({"x1": {"lat": 25.0, "lng": 121.4, "addr": "L", "build_area": 19.0}})
    db.adopt(mk_item(1, hid="x1"), 25.0, 121.4, "L", 19.0, 1.0, "hx", "T4")
    check("per-row-adopt-commits-immediately", c["n"] == 2, c["n"])   # cache + adopt
    # an EXCEPTION mid-upsert must leave the earlier rows committed per-row
    d2 = tempfile.mkdtemp(prefix="f13c_exc_")
    try:
        db2 = TrackerDB(os.path.join(d2, "t.db"))
        db2.upsert(mk_item(1, hid="e1"), 25.0, 121.4, "a", 20.0, 1.0, "h", "T")
        try:
            db2.upsert({"id": "e2"}, 25.0, 121.4, "a", 20.0, 1.0, "h", "T")
        except Exception:
            pass
        con = sqlite3.connect(os.path.join(d2, "t.db"))
        n = con.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
        con.close()
        check("per-row-exception-keeps-earlier-commits", n == 1, n)
        db2.close()
    finally:
        shutil.rmtree(d2, ignore_errors=True)
    db.close()
finally:
    shutil.rmtree(d1, ignore_errors=True)

# mixed workload: HEAD per-row vs new per-row -> byte-identical DBs
for trial in range(3):
    da = tempfile.mkdtemp(prefix="f13c_mh_")
    dbd = tempfile.mkdtemp(prefix="f13c_mn_")
    try:
        hx = HeadDB(os.path.join(da, "t.db"))
        nx = TrackerDB(os.path.join(dbd, "t.db"))
        its = [mk_item(i, hid=1000 + i) for i in range(150)]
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
        rh = [hx.upsert(*e) for e in seq]
        rn = [nx.upsert(*e) for e in seq]
        check(f"per-row-statuses-equal-vs-HEAD-t{trial}", rh == rn, f"{len(rh)}")
        for e in seq[:50]:
            hx.adopt(*e)
            nx.adopt(*e)
        for hid in ("1000", "1001"):
            hx.touch_seen(hid, "TX", 3.0)
            nx.touch_seen(hid, "TX", 3.0)
            hx.touch_seen(hid, "TX")
            nx.touch_seen(hid, "TX")
        hx.record_scan("diff", "A", "B", 1, 2, 3, 4, 5)
        nx.record_scan("diff", "A", "B", 1, 2, 3, 4, 5)
        mh = hx.mark_removed_not_seen(["1000"], [(3, 26)])
        mn = nx.mark_removed_not_seen(["1000"], [(3, 26)])
        check(f"mark-removed-equal-t{trial}", mh == mn, (mh, mn))
        ok, why = db_equal(os.path.join(da, "t.db"), os.path.join(dbd, "t.db"))
        check(f"per-row-db-byte-identical-t{trial}", ok, why)
        hx.close()
        nx.close()
    finally:
        shutil.rmtree(da, ignore_errors=True)
        shutil.rmtree(dbd, ignore_errors=True)

# =============================================================================
sec("2. CORE CLAIM, engine level: bulk == per-row on random workloads")
# =============================================================================
CHUNKS = (1, 2, 7, 13, 137, 499, 500, 501, 1000, 5000)
rng = random.Random(20261001)
mismatch = []
commit_tbl = []
for trial in range(12 if sliced("2") else 0):
    n_items = rng.choice((1, 5, 40, 137, 400, 501, 700, 1200))
    items = [mk_item(i, hid=100000 + trial * 5000 + i) for i in range(n_items)]
    script = []
    for step in range(rng.randint(1, 4)):
        for k, it in enumerate(items):
            if step == 0:
                script.append(entry(it, f"S{step}"))
                continue
            if rng.random() < 0.35:
                it2 = dict(it, price_raw=str(rng.randint(20000, 60000)))
                ch2 = card_hash(it2)
            else:
                it2 = it
                ch2 = card_hash(it2)
            lat = None if rng.random() < 0.1 else round(rng.uniform(24.95, 25.08), 5)
            addr = rng.choice(["a", "bb", "", None])
            ba = rng.choice([20.0, "見使照", 12.0, None, "", 0.0])
            script.append((it2, lat, 121.4, addr, ba, round(rng.random() * 3, 3),
                           ch2, f"S{step}"))
    da = tempfile.mkdtemp(prefix="f13c_ra_")
    dbd = tempfile.mkdtemp(prefix="f13c_rb_")
    try:
        hx = HeadDB(os.path.join(da, "t.db"))
        nx = TrackerDB(os.path.join(dbd, "t.db"))
        rh = [hx.upsert(*e) for e in script]
        hx.close()
        nref = rh
        # HEAD's final DB, reused as the bulk seed so both start identical
        seed = os.path.join(dbd, "seed.db")
        shutil.copyfile(os.path.join(da, "t.db"), seed)
        for ck in CHUNKS:
            nb = TrackerDB(os.path.join(dbd, f"b{ck}.db"))
            shutil.copyfile(os.path.join(da, "t.db"), os.path.join(dbd, f"w{ck}.db"))
            nb.close()
            nb = TrackerDB(os.path.join(dbd, f"w{ck}.db"))
            nb.clear()
            c = commits_of(nb)
            c["n"] = 0
            rb = nb.upsert_many(script, chunk=ck)
            commit_tbl.append((trial, n_items, len(script), ck, c["n"],
                               math.ceil(len(script) / max(1, ck)) if ck else None))
            if rb != nref:
                mismatch.append((trial, ck, "statuses",
                                 next((i for i, (x, y) in enumerate(zip(nref, rb))
                                       if x != y), None)))
            ok, why = db_equal(os.path.join(da, "t.db"), os.path.join(dbd, f"w{ck}.db"))
            if not ok:
                mismatch.append((trial, ck, "db", why[:90]))
            nb.close()
        hx.close()
    finally:
        shutil.rmtree(da, ignore_errors=True)
        shutil.rmtree(dbd, ignore_errors=True)

check("bulk-statuses-and-db-identical-to-per-row-all-trials", not mismatch,
      mismatch[:4])
note(f"{len(commit_tbl)} bulk runs measured; sample: {commit_tbl[:5]}")
if commit_tbl:
    check("bulk-commit-count-is-ceil(n/chunk)",
          all(c == math.ceil(nrows / ck) for _t, _ni, nrows, ck, c, _w in commit_tbl),
          [x for x in commit_tbl if x[4] != math.ceil(x[2] / x[3])][:4])

# =============================================================================
sec("3. chunk boundaries 499/500/501/999/1000 + _chunk_size garbage")
# =============================================================================
BOUNDARIES = (0, 1, 499, 500, 501, 999, 1000, 1001, 1500) if sliced("3") else ()
for n in BOUNDARIES:
    da = tempfile.mkdtemp(prefix="f13c_ba_")
    dbd = tempfile.mkdtemp(prefix="f13c_bb_")
    try:
        hx = HeadDB(os.path.join(da, "t.db"))
        nx = TrackerDB(os.path.join(dbd, "t.db"))
        its = [mk_item(i, hid=4000 + i) for i in range(n)]
        ents = [entry(it, f"S{i}", dist=float(i)) for i, it in enumerate(its)]
        rh = [hx.upsert(*e) for e in ents]
        c = commits_of(nx)
        c["n"] = 0
        rb = nx.upsert_many(ents, chunk=WRITE_CHUNK)
        want = math.ceil(n / WRITE_CHUNK)
        check(f"n{n}-commits-ceil", c["n"] == want, f"{c['n']} want {want}")
        check(f"n{n}-statuses-equal", rb == rh == ["new"] * n, f"{len(rb)}")
        check(f"n{n}-rowcount", nx.count() == n, nx.count())
        ids = [r[0] for r in nx.conn.execute("SELECT id FROM listings").fetchall()]
        check(f"n{n}-no-drop-no-dup", len(ids) == n == len(set(ids)))
        trows = [(it["id"], float(i)) for i, it in enumerate(its)]
        c["n"] = 0
        nx.touch_seen_many(trows, "S2", chunk=WRITE_CHUNK)
        check(f"n{n}-touch-commits-ceil", c["n"] == want, f"{c['n']} want {want}")
        for hid, d in trows:
            hx.touch_seen(hid, "S2", d)
        ok, why = db_equal(os.path.join(da, "t.db"), os.path.join(dbd, "t.db"))
        check(f"n{n}-db-identical", ok, why)
        c["n"] = 0
        nx.upsert_many([])
        nx.adopt_many([])
        nx.touch_seen_many([], "S0")
        check(f"n{n}-empty-batch-no-commit", c["n"] == 0, c["n"])
        hx.close()
        nx.close()
    finally:
        shutil.rmtree(da, ignore_errors=True)
        shutil.rmtree(dbd, ignore_errors=True)

for val, want, label in [(500, 500, "int"), (1, 1, "one"), (None, WRITE_CHUNK, "none"),
                         (0, WRITE_CHUNK, "zero"), (0.0, WRITE_CHUNK, "zerofloat"),
                         (-5, 1, "neg"), (-1, 1, "neg1"), ("abc", WRITE_CHUNK, "garbage"),
                         ("", WRITE_CHUNK, "emptystr"), ("12", 12, "numstr"),
                         (3.9, 3, "float"), (True, 1, "booltrue"),
                         (False, WRITE_CHUNK, "boolfalse"), ([], WRITE_CHUNK, "list"),
                         ({}, WRITE_CHUNK, "dict"), (float("nan"), WRITE_CHUNK, "nan"),
                         (b"9", 9, "bytes"), (object(), WRITE_CHUNK, "bareobject")]:
    try:
        got = TrackerDB._chunk_size(val)
        check(f"chunk-size-{label}", got == want, f"{val!r} -> {got} (want {want})")
    except Exception as e:
        check(f"chunk-size-{label}", False, f"{val!r} RAISED {type(e).__name__}")

# hostile values that ESCAPE _chunk_size's (TypeError, ValueError) guard --
# reported as an advisory product-robustness finding, NOT a blocking failure,
# because scrape_591.py only ever passes the int WRITE_CHUNK.
for val, label in [(float("inf"), "inf"), (-float("inf"), "-inf")]:
    try:
        got = TrackerDB._chunk_size(val)
        note(f"_chunk_size({label}) -> {got}")
    except Exception as e:
        note(f"_chunk_size({label}) RAISES {type(e).__name__}: {e} "
             f"(ADVISORY: unreachable from scrape_591.py, which passes WRITE_CHUNK)")

# =============================================================================
sec("4/5. END-TO-END scrape_591.main(): bulk vs per-row")
# =============================================================================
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
        return _dt.datetime(2026, 9, 30, 12, 0, 0)


class CountingDB(TrackerDB):
    last = None

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.commits = {"n": 0}
        self.conn.set_trace_callback(
            lambda s: self.commits.__setitem__(
                "n", self.commits["n"] + (1 if s.strip().upper().startswith("COMMIT") else 0)))
        CountingDB.last = self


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


def make_ac(kind, seed=1):
    def ac(futs):
        keys = list(futs)
        if kind == "identity":
            pass
        elif kind == "reverse":
            keys = keys[::-1]
        elif kind == "shuffle":
            random.Random(seed).shuffle(keys)
        elif kind == "odds-first":
            keys = keys[0::2] + keys[1::2]
        elif kind == "halves-swapped":
            h = len(keys) // 2
            keys = keys[h:] + keys[:h]
        elif kind == "mod7":
            keys = sorted(keys, key=lambda f: int(futs[f]["id"]) % 7)
        return iter(keys)
    return ac


BULK = ("upsert_many", "adopt_many", "touch_seen_many")
PRIS = {b: getattr(TrackerDB, b) for b in BULK}
MODP = {
    "fetch_with_retry": S.fetch_with_retry, "fetch_detail": S.fetch_detail,
    "make_session": S.make_session, "thread_session": S.thread_session,
    "TrackerDB": S.TrackerDB, "datetime": S.datetime, "WRITE_CHUNK": S.WRITE_CHUNK,
    "as_completed": S.as_completed, "ThreadPoolExecutor": S.ThreadPoolExecutor,
    "sleep": time.sleep, "uniform": random.uniform, "argv": sys.argv,
    "cwd": os.getcwd(), "pw": os.environ.get("USE_PLAYWRIGHT", ""),
    "_cf": getattr(S, "_cf_cooldown_until", None),
}


def restore():
    for b in BULK:
        setattr(TrackerDB, b, PRIS[b])
    for k in ("fetch_with_retry", "fetch_detail", "make_session", "thread_session",
              "TrackerDB", "datetime", "WRITE_CHUNK", "as_completed",
              "ThreadPoolExecutor"):
        setattr(S, k, MODP[k])
    time.sleep = MODP["sleep"]
    random.uniform = MODP["uniform"]
    sys.argv = MODP["argv"]
    os.environ["USE_PLAYWRIGHT"] = MODP["pw"]
    os.chdir(MODP["cwd"])
    if MODP["_cf"] is not None:
        S._cf_cooldown_until = MODP["_cf"]


def run_main(tag, per_row, chunk, plan, order_kind, seed=1, workers=1,
             extra=(), keep_no_geo=False):
    wd = tempfile.mkdtemp(prefix=f"f13c_{tag}_")
    dbp = os.path.join(wd, "l.db")
    out = os.path.join(wd, "results_2_5km.csv")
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
        S.ThreadPoolExecutor = StubPool
        S.as_completed = make_ac(order_kind, seed)
        if per_row:
            TrackerDB.upsert_many = lambda self, entries, chunk=chunk: [
                self.upsert(*e) for e in entries]
            TrackerDB.adopt_many = lambda self, entries, chunk=chunk: [
                self.adopt(*e) for e in entries]
            TrackerDB.touch_seen_many = lambda self, rows, now, chunk=chunk: [
                self.touch_seen(hid, now, dist) for hid, dist in rows]
        for mode, ids, bp in plan:
            net.pages = pages_for(ids, bp)
            argv = ["scrape_591.py", "--mode", mode, "--db", dbp, "-o", out,
                    "--scan-log", log, "--workers", str(workers),
                    "--sections", "26", "--list-delay", "0"]
            if keep_no_geo:
                argv.append("--keep-no-geo")
            argv += list(extra)
            sys.argv = argv
            buf = io.StringIO()
            CountingDB.last = None
            with contextlib.redirect_stdout(buf):
                S.main()
            runs.append({"mode": mode, "out": buf.getvalue(),
                         "commits": CountingDB.last.commits["n"] if CountingDB.last else 0})
    finally:
        restore()
    csvs = {}
    for f in sorted(os.listdir(wd)):
        if f.endswith(".csv"):
            csvs[f] = open(os.path.join(wd, f), "rb").read()
    logtxt = open(log, encoding="utf-8").read() if os.path.exists(log) else ""
    return {"dir": wd, "db": dbp, "csvs": csvs, "log": logtxt, "runs": runs}


def nrm(t, wd):
    return t.replace(wd, "<TMP>")


N = 1400
ids1 = list(range(N))
GONE = {i for i in ids1 if i % 11 == 5}
NEW2 = [N + 500 + k for k in range(4)]
ids2 = [i for i in ids1 if i not in GONE] + NEW2
NEW3 = [N + 900]
ids3 = ids2 + NEW3
BUMP = {i for i in ids1 if i % 13 == 0}
PLAN = [("full", ids1, set()), ("diff", ids2, BUMP), ("diff", ids3, BUMP)]
note(f"plan: {N} ids; run1 drops {len(GONE)}, adds {len(NEW2)}; run2 adds {len(NEW3)}; "
     f"{len(BUMP)} price bumps")

E2E = [
    ("identity-ck500", "identity", 1, None),
    ("shuffle-ck500", "shuffle", 3, None),
    ("reverse-ck500", "reverse", 1, None),
    ("oddsfirst-ck500", "odds-first", 1, None),
    ("halves-ck500", "halves-swapped", 1, None),
    ("mod7-ck500", "mod7", 1, None),
    ("shuffle-ck13", "shuffle", 11, 13),
    ("shuffle-ck137", "shuffle", 5, 137),
    ("shuffle-ck5000", "shuffle", 2, 5000),
]
summary = []
E2E = E2E if sliced("4") else []
for name, kind, seed, ck in E2E:
    b = run_main(name + "-bulk", False, ck, PLAN, kind, seed)
    p = run_main(name + "-row", True, ck, PLAN, kind, seed)
    try:
        det = [int(re.search(r"detail-calls=(\d+)", r["out"]).group(1))
               if re.search(r"detail-calls=(\d+)", r["out"]) else -1 for r in b["runs"]]
        note(f"{name}: detail-calls={det} commits bulk={[r['commits'] for r in b['runs']]} "
             f"per-row={[r['commits'] for r in p['runs']]}")
        check(f"{name}-crosses-write-chunk", max(det) > WRITE_CHUNK, f"max={max(det)}")
        check(f"{name}-commits-drop",
              all(x["commits"] < y["commits"] for x, y in zip(b["runs"], p["runs"])),
              f"{[r['commits'] for r in b['runs']]} vs {[r['commits'] for r in p['runs']]}")
        check(f"{name}-db-identical", *db_equal(b["db"], p["db"]))
        check(f"{name}-csv-bytes-identical", b["csvs"] == p["csvs"],
              f"{sorted(b['csvs'])} vs {sorted(p['csvs'])}")
        check(f"{name}-scan-log-identical", nrm(b["log"], b["dir"]) == nrm(p["log"], p["dir"]))
        for i, (rb, rp) in enumerate(zip(b["runs"], p["runs"])):
            check(f"{name}-run{i}-stdout-identical",
                  nrm(rb["out"], b["dir"]) == nrm(rp["out"], p["dir"]),
                  nrm(rb["out"], b["dir"]).splitlines()[-1][:100])
        summary.append((name, [r["commits"] for r in b["runs"]],
                        [r["commits"] for r in p["runs"]], det))
    finally:
        shutil.rmtree(b["dir"], ignore_errors=True)
        shutil.rmtree(p["dir"], ignore_errors=True)

# --- _flush_details branch accounting vs a per-row reference run -----------
BRANCH_RUNS = (("branches", "shuffle", 9, 500, False),
               ("branches-nogeo", "shuffle", 9, 500, True)) if sliced("5") else ()
for name, kind, seed, ck, kng in BRANCH_RUNS:
    b = run_main(name + "-bulk", False, ck, PLAN, kind, seed, keep_no_geo=kng)
    p = run_main(name + "-row", True, ck, PLAN, kind, seed, keep_no_geo=kng)
    try:
        allb = "".join(r["out"] for r in b["runs"])
        note(f"[{name}] reuse: {' | '.join(l for l in allb.splitlines() if l.startswith('[diff] reuse:'))[:200]}")
        note(f"[{name}] done : {' | '.join(l for l in allb.splitlines() if l.startswith('[done]'))[:200]}")
        note(f"[{name}] diff : {' | '.join(l for l in allb.splitlines() if l.startswith('[diff] new='))[:220]}")
        note(f"[{name}] detail-err lines: {allb.count('[detail-err]')}")
        def nm(t, k):
            m = re.search(re.escape(k) + r"\s*(\d+)", t)
            return int(m.group(1)) if m else -1
        # every counter the per-row path produced must be reproduced exactly
        for i, (rb, rp) in enumerate(zip(b["runs"], p["runs"])):
            for key in ("no-geo", "area<=", "new=", "changed=", "unchanged=",
                        "adopted=", "detail-calls=", "removed=", "matched="):
                vb, vp = nm(rb["out"], key), nm(rp["out"], key)
                check(f"{name}-run{i}-counter[{key}]-equal", vb == vp, f"{vb} vs {vp}")
        check(f"{name}-no-geo-counted", all(nm(r["out"], "no-geo") > 0 for r in b["runs"]),
              [nm(r["out"], "no-geo") for r in b["runs"]])
        check(f"{name}-area-counted", all(nm(r["out"], "area<=") > 0 for r in b["runs"]),
              [nm(r["out"], "area<=") for r in b["runs"]])
        check(f"{name}-detail-err-seen", "[detail-err]" in allb, allb.count("[detail-err]"))
        check(f"{name}-new-changed-same-all-present",
              all(nm(r["out"], "new=") > 0 for r in b["runs"]) and
              any(nm(r["out"], "changed=") > 0 for r in b["runs"]) and
              any(nm(r["out"], "unchanged=") > 0 for r in b["runs"]),
              [nm(r["out"], "new=") for r in b["runs"]])
        check(f"{name}-removed-counted",
              any(nm(r["out"], "removed=") > 0 for r in b["runs"][1:]),
              [nm(r["out"], "removed=") for r in b["runs"]])
        # err-path rows are written with lat/lng None (detail fetch failed)
        con = sqlite3.connect(b["db"])
        con.row_factory = sqlite3.Row
        n_null = con.execute("SELECT COUNT(*) FROM listings WHERE lat IS NULL").fetchone()[0]
        con.close()
        check(f"{name}-err-and-nogeo-rows-written-with-null-lat", n_null > 0, n_null)
        # diff CSVs carry new-ids only
        dated = sorted(k for k in b["csvs"] if k.startswith("results_2_5km_"))
        check(f"{name}-two-dated-diff-csvs", len(dated) == 2, sorted(b["csvs"]))
        if dated:
            d1 = list(csv.DictReader(
                b["csvs"][dated[0]].decode("utf-8-sig").splitlines()))
            got1 = {r["id"] for r in d1}
            new1 = {str(900000 + i) for i in NEW2}
            surviving = {str(900000 + i) for i in NEW2
                         if i % 41 != 0 and i % 4 not in (2, 3) and i % 37 != 0}
            check(f"{name}-diff-csv-contains-only-this-run-new",
                  got1 == surviving, f"{sorted(got1)} want {sorted(surviving)}")
            check(f"{name}-diff-csv-has-no-old-ids",
                  not (got1 & {str(900000 + i) for i in ids1}),
                  sorted(got1 & {str(900000 + i) for i in ids1})[:5])
        if kng:
            full = b["csvs"].get("results_2_5km.csv", b"").decode("utf-8-sig")
            rows = list(csv.DictReader(full.splitlines()))
            n_nogeo = sum(1 for r in rows if r["distance_km"] == "" and r["lat"] == "")
            note(f"[{name}] keep-no-geo sentinel rows in full CSV: {n_nogeo}")
            check(f"{name}-nogeo-sentinel-rows-emitted", n_nogeo > 20, n_nogeo)
            check(f"{name}-nogeo-sentinel-distance-blank",
                  all(r["distance_km"] == "" for r in rows if r["lat"] == ""))
            check(f"{name}-nogeo-sentinel-lat-lng-blank",
                  all(r["lat"] == "" and r["lng"] == "" for r in rows
                      if r["distance_km"] == "" and r["lat"] == ""))
        check(f"{name}-csvs-identical", b["csvs"] == p["csvs"])
        check(f"{name}-db-identical", *db_equal(b["db"], p["db"]))
    finally:
        shutil.rmtree(b["dir"], ignore_errors=True)
        shutil.rmtree(p["dir"], ignore_errors=True)

# --- the scan path must use ONLY the bulk API ------------------------------
src = open(os.path.join(REPO, "scrape_591.py"), encoding="utf-8").read()
check("src-no-per-row-db-writers",
      not any(x in src for x in ("db.upsert(", "db.adopt(", "db.touch_seen(")),
      [x for x in ("db.upsert(", "db.adopt(", "db.touch_seen(") if x in src])
check("src-uses-bulk-writers",
      all(x in src for x in ("db.upsert_many(", "db.adopt_many(", "db.touch_seen_many(")))
check("src-imports-write-chunk",
      "from listing_db import TrackerDB, card_hash, WRITE_CHUNK" in src)
check("src-single-insert-statement",
      open(os.path.join(REPO, "listing_db.py"), encoding="utf-8")
      .read().count("INSERT INTO listings") == 1)

for r in summary:
    note(f"commits {r[0]}: bulk={r[1]} per-row={r[2]} detail-calls={r[3]}")

# =============================================================================
sec("6. real data untouched")
# =============================================================================
FP1 = fingerprint()
for k in REAL_FILES:
    if FP0.get(k) and FP1.get(k):
        check(f"real-{k}-sha256-unchanged", FP0[k] == FP1[k],
              f"{FP0[k][:12]} -> {FP1[k][:12]}")
check("no-stray-journal-after", not FP1["_stray"], FP1["_stray"])
check("cwd-restored", os.getcwd() == MODP["cwd"], os.getcwd())
check("scrape-mocks-restored",
      S.fetch_detail is MODP["fetch_detail"] and S.TrackerDB is MODP["TrackerDB"]
      and S.WRITE_CHUNK == MODP["WRITE_CHUNK"])
check("trackerdb-class-restored", all(getattr(TrackerDB, b) is PRIS[b] for b in BULK))

shutil.rmtree(_hd, ignore_errors=True)
npass = sum(1 for r in RESULTS if r[2])
nfail = sum(1 for r in RESULTS if not r[2] and r[4])
nwarn = sum(1 for r in RESULTS if not r[2] and not r[4])
print("\n" + "=" * 78)
print(f"QA F13c: {len(RESULTS)} checks, {npass} PASS, {nfail} FAIL, {nwarn} WARN")
if nfail:
    print("\nBLOCKING FAILURES:")
    for s, nm, ok, dt, _b in RESULTS:
        if not ok and _b:
            print(f"  [{s}] {nm}  {dt}")
if nwarn:
    print("\nADVISORY:")
    for s, nm, ok, dt, _b in RESULTS:
        if not ok and not _b:
            print(f"  [{s}] {nm}  {dt}")
print("=" * 78)
sys.exit(0 if nfail == 0 else 1)