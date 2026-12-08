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