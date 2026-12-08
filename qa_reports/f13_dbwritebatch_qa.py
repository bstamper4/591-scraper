#!/usr/bin/env python3
"""QA F13: batched SQLite writes in listing_db.py + scrape_591.py.

Intended home: qa_reports/f13_dbwritebatch_qa.py (the coder's sandbox denies
qa_reports/**; the orchestrator/QA can move this file there unchanged).

A scan used to commit once per row (an fsync per row). Now the same SQL runs
through private no-commit helpers and the *_many bulk methods commit once per
WRITE_CHUNK (500) rows. This script proves the batching is invisible:

  A. unit level (temp DBs): statuses in input order, chunk-boundary
     completeness, per-chunk commit counts, and a full-table comparison of
     the per-row path vs the batched path;
  B. end-to-end: the SAME mocked scan run through scrape_591.main() with the
     batched path and with the bulk methods monkeypatched down to per-row
     calls -> the resulting listings + scans tables and the CSVs must be
     identical, while commits drop from N to ~ceil(N/500);
  C. a measured before/after benchmark (commits, ms per row).

Offline: every network call is mocked and every run happens in its own temp
dir, so the real listings.db / listings_hsu.db are never touched.
"""
import contextlib
import csv
import datetime as _dt
import io
import math
import os
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# works from the repo root and from qa_reports/ (where the file is meant to live)
REPO = HERE if os.path.exists(os.path.join(HERE, "listing_db.py")) else os.path.dirname(HERE)
sys.path.insert(0, REPO)

import listing_db
import scrape_591 as S
from listing_db import TrackerDB, card_hash, WRITE_CHUNK

PASSED = []


def check(name, cond, detail=""):
    ok = bool(cond)
    PASSED.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'}: {name} {detail}")
    if not ok:
        raise AssertionError(f"FAILED: {name} {detail}")


def num_after(text, key):
    """Integer right after `key` in `text` (RESULT / [done] line parsing)."""
    if key not in text:
        return -1
    tail = text.split(key, 1)[1]
    out = ""
    for ch in tail:
        if ch.isdigit():
            out += ch
        else:
            break
    return int(out) if out else -1


def tmpdb(tag):
    """Fresh temp DB path + its dir (never the real listings.db / _hsu.db)."""
    d = tempfile.mkdtemp(prefix=f"f13_{tag}_")
    return os.path.join(d, "t.db"), d


def commits_of(db):
    """{'n': commit-count} fed by SQLite's statement trace.

    Counting traced COMMIT statements (not Python calls) means the number
    is the real number of fsyncs, however the commit was triggered.
    """
    counter = {"n": 0}
    db.conn.set_trace_callback(
        lambda s: counter.__setitem__(
            "n", counter["n"] + (1 if s.strip().upper().startswith("COMMIT") else 0)))
    return counter


def dump(db_path, table="listings"):
    """(columns, rows) for a table, ordered by primary key -> comparable."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    rows = [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()]
    conn.close()
    return cols, rows


def db_equal(path_a, path_b, tables=("listings", "scans")):
    """(True, 'identical') when every column of every row matches."""
    for t in tables:
        ca, ra = dump(path_a, t)
        cb, rb = dump(path_b, t)
        if ca != cb:
            return False, f"{t}: columns differ {ca} vs {cb}"
        if len(ra) != len(rb):
            return False, f"{t}: row count {len(ra)} vs {len(rb)}"
        for x, y in zip(ra, rb):
            if x != y:
                return False, f"{t}: row {x[0]!r} differs\n  per-row:  {x}\n  batched: {y}"
    return True, "identical"


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return [dict(r) for r in csv.DictReader(f)]


def norm(text, workdir):
    """Strip the run's own temp dir so two runs' output is comparable."""
    return text.replace(workdir, "<TMP>")


def result_line(text):
    for line in text.splitlines():
        if line.startswith("RESULT "):
            return line
    return ""


# ---------------------------------------------------------------- fixtures
def mk_item(i, price=28000, layout="2房1廳", area="26坪", hid=None, section=26, region=3):
    """A parsed list card shaped exactly like parse_list_html's output."""
    return {"id": str(hid if hid is not None else 100000 + i),
            "title": f"listing {i}", "url": f"https://rent.591.com.tw/{100000 + i}",
            "kind": "整層住家", "layout": layout, "area": area, "floor": "3F/4F",
            "district_street": "板橋區-文化路二段", "mrt": "近捷運海山站",
            "agent": "仲介江小姐", "updated": "19分鐘內更新", "price_raw": str(price),
            "section": section, "region": region}


def layout_for(i):
    """2/3-bed layouts for most ids, a 4-bed one (dropped by --bedrooms)."""
    return ["2房1廳", "3房2廳", "4房2廳", "3房2廳"][i % 4]


def price_for(i, bump=()):
    if i % 53 == 0:
        return "52,000"                                 # dropped by --max-price 50000
    return "30,000" if i in bump else "28,000"


def area_for(i):
    return "12坪" if i % 103 == 0 else "26坪"     # 12坪 is dropped by --min-build-area


def is_kept(i):
    """Mirror of main()'s cheap list-card pre-filters, so the scenario can
    pick indices that really do reach the DB / the reuse path."""
    if i % 53 == 0:
        return False                                   # price filter
    if layout_for(i) not in ("2房1廳", "3房2廳"):
        return False                                   # bedroom filter
    if area_for(i) == "12坪":
        return False                                   # card-area prefilter
    return True


def detail_for(i):
    """(lat, lng, addr, build_area) for index `i`, covering every branch.

    i%17 -> fetch error (raised; _fetch_one turns it into lat/lng None and
            empty addr/area, and the row is still written)
    i%19 -> coords missing without an error (the no-geo branch)
    else   -> unique coords (deterministic CSV sort), spread over ~4km so
              some fall outside the 2.5km radius; build_area 12.0 (below
              --min-build-area 17) on i%5, raw "見使照" on i%23.
    """
    if i % 17 == 0:
        raise RuntimeError(f"simulated BFF failure {i}")
    if i % 19 == 0:
        return None, None, "", "見使照"
    lat = 25.012 + (i % 37) * 0.002
    lng = 121.4767 + ((i // 37) % 37) * 0.002
    ba = 12.0 if i % 5 == 0 else (20.0 + (i % 7))
    if i % 23 == 0:
        ba = "見使照"
    return lat, lng, f"新北市板橋區文化路{i}號", ba


def clean_index(i):
    """True when index `i` survives the cheap filters, has geo coords inside
    the radius and a numeric build_area over 17 — i.e. a brand-new listing
    that must reach the output CSV in diff mode."""
    if not is_kept(i):
        return False
    try:
        lat, lng, _addr, ba = detail_for(i)
    except RuntimeError:
        return False
    if lat is None or lng is None or not isinstance(ba, (int, float)) or ba <= 17:
        return False
    return S.haversine_km(25.012, 121.4767, lat, lng) <= 2.5


def pick_clean(n, start):
    out, i = [], start
    while len(out) < n and i < start + 200000:
        if clean_index(i):
            out.append(i)
        i += 1
    assert len(out) == n, f"no {n} clean indices from {start}"
    return out


# ============================================================== A. unit level
print("=== A. listing_db unit level (temp DBs) ===")
check("write-chunk-500", WRITE_CHUNK == 500, WRITE_CHUNK)

# --- A1. the public per-row API still commits immediately (unchanged) ---
path, d = tmpdb("row")
db = TrackerDB(path)
try:
    cnt = commits_of(db)
    cnt["n"] = 0
    db.upsert(mk_item(1), 25.0, 121.4, "a", 20.0, 1.0, "h1", "T1")
    check("per-row-upsert-commits", cnt["n"] == 1, cnt["n"])
    cnt["n"] = 0
    db.touch_seen("100001", "T2", 1.0)
    check("per-row-touch-commits", cnt["n"] == 1, cnt["n"])
    cnt["n"] = 0
    db.touch_seen("100001", "T3")
    check("per-row-touch-nodist-commits", cnt["n"] == 1, cnt["n"])
    cnt["n"] = 0
    db.import_cache({"7": {"lat": 25.0, "lng": 121.4, "addr": "leg", "build_area": 19.0}})
    db.adopt(mk_item(7, hid=7), 25.0, 121.4, "leg", 19.0, 1.0, "h7", "T4")
    check("per-row-adopt-commits", cnt["n"] == 2, cnt["n"])  # import_cache + adopt
finally:
    db.close()
    shutil.rmtree(d, ignore_errors=True)

# --- A2. statuses: upsert_many == upsert, in input order ---
def mixed_entries():
    """new / same / changed(card) / changed(detail) / same / new-with-raw-area /
    same / new-failed-fetch / same / same — plus a raw build_area and a
    non-default region."""
    it1 = mk_item(1)
    h1 = card_hash(it1)
    it1b = dict(it1, price_raw="30000")           # card change -> changed
    h1b = card_hash(it1b)
    it2 = mk_item(2, hid=2)
    h2 = card_hash(it2)
    it3 = mk_item(3, hid=3, region=5, section=54)
    h3 = card_hash(it3)
    return [
        (it1, 25.01, 121.47, "addr1", 20.0, 0.5, h1, "T1"),      # new
        (it1, 25.01, 121.47, "addr1", 20.0, 0.5, h1, "T2"),      # same
        (it1b, 25.01, 121.47, "addr1", 20.0, 0.5, h1b, "T3"),     # changed (card)
        (it1b, 25.02, 121.47, "addr1", 20.0, 0.6, h1b, "T4"),     # changed (detail)
        (it1b, 25.02, 121.47, "addr1", 20.0, 0.6, h1b, "T5"),     # same
        (it2, 25.01, 121.48, "addr2", "見使照", 0.7, h2, "T6"),   # new, raw build_area
        (it2, 25.01, 121.48, "addr2", "見使照", 0.7, h2, "T7"),   # same (raw vs raw)
        (it3, None, None, "", "", None, h3, "T8"),               # new, failed fetch
        (it3, None, None, "", "", None, h3, "T9"),               # same
        (it1b, 25.02, 121.47, "addr1", 20.0, 0.6, h1b, "T10"),   # same
    ]


pa, da = tmpdb("mix_a")
pb, dbdir = tmpdb("mix_b")
dba, dbb = TrackerDB(pa), TrackerDB(pb)
try:
    ent = mixed_entries()
    per_row = [dba.upsert(*e) for e in ent]
    dba.record_scan("diff", "T0", "T9", len(ent), per_row.count("new"),
                    per_row.count("changed"), 0, 3)
    cnt = commits_of(dbb)
    cnt["n"] = 0
    batched = dbb.upsert_many(ent)
    check("upsert-many-statuses-equal", batched == per_row, f"{batched} vs {per_row}")
    check("upsert-many-statuses-in-order",
          batched == ["new", "same", "changed", "changed", "same",
                      "new", "same", "new", "same", "same"], batched)
    check("upsert-many-one-chunk-one-commit", cnt["n"] == 1, cnt["n"])
    dbb.record_scan("diff", "T0", "T9", len(ent), per_row.count("new"),
                    per_row.count("changed"), 0, 3)
    ok, why = db_equal(pa, pb)
    check("upsert-many-db-identical", ok, why)

    # every behavioral detail preserved through the batch path
    r1 = dbb.get("100001")
    check("batch-first-seen", r1["first_seen"] == "T1", r1["first_seen"])
    check("batch-last-changed", r1["last_changed"] == "T4", r1["last_changed"])
    check("batch-last-seen", r1["last_seen"] == "T10", r1["last_seen"])
    r2 = dbb.get("2")
    check("batch-raw-build-area",
          r2["build_area"] is None and r2["build_area_raw"] == "見使照",
          (r2["build_area"], r2["build_area_raw"]))
    check("batch-region-coerced", dbb.get("3")["region"] == 5, dbb.get("3")["region"])
    check("batch-failed-fetch-row-written",
          dbb.get("3")["lat"] is None and dbb.get("3")["address_detail"] == "")
    dbb.conn.execute("UPDATE listings SET removed=1")
    dbb.conn.commit()
    dbb.upsert_many([(mk_item(1), 25.01, 121.47, "addr1", 20.0, 0.5, "h", "T11")])
    check("batch-clears-removed", dbb.get("100001")["removed"] == 0)
    dbb.upsert_many([(dict(mk_item(50), id="50", region=None), 25.0, 121.4, "a", 20.0,
                       1.0, "h50", "T1")])
    check("batch-region-default-3", dbb.get("50")["region"] == 3, dbb.get("50")["region"])
    dbb.upsert_many([(dict(mk_item(51), id="51", region="junk"), 25.0, 121.4, "a", 20.0,
                       1.0, "h51", "T1")])
    check("batch-region-bad-default-3", dbb.get("51")["region"] == 3,
          dbb.get("51")["region"])
finally:
    dba.close()
    dbb.close()
    shutil.rmtree(da, ignore_errors=True)
    shutil.rmtree(dbdir, ignore_errors=True)

# --- A3. adopt: first_seen/last_changed untouched, one copy of the SQL ---
pa, da = tmpdb("adopt_a")
pb, dbdir = tmpdb("adopt_b")
dba, dbb = TrackerDB(pa), TrackerDB(pb)
try:
    cache = {str(900 + i): {"lat": 25.0 + i * 0.001, "lng": 121.4, "addr": f"leg{i}",
                           "build_area": (18.0 + i if i % 3 else "見使照")}
             for i in range(20)}
    check("import-cache-count", dba.import_cache(cache) == 20)
    dbb.import_cache(cache)
    for db_ in (dba, dbb):
        db_.conn.execute("UPDATE listings SET last_changed='OLD' WHERE id='900'")
        db_.conn.commit()
    before = dba.get("900")["first_seen"]
    entries = []
    for i in range(20):
        it = mk_item(i, hid=900 + i)
        c = cache[str(900 + i)]
        entries.append((it, c["lat"], 121.4, c["addr"], c["build_area"],
                        1.0 + i, card_hash(it), "T9"))
    per_row = [dba.adopt(*e) for e in entries]
    cnt = commits_of(dbb)
    cnt["n"] = 0
    batched = dbb.adopt_many(entries)
    check("adopt-many-statuses", batched == per_row == ["adopted"] * 20, batched[:3])
    check("adopt-many-one-commit", cnt["n"] == 1, cnt["n"])
    check("adopt-first-seen-untouched", dbb.get("900")["first_seen"] == before)
    check("adopt-last-changed-untouched", dbb.get("900")["last_changed"] == "OLD")
    check("adopt-hash-set", dbb.get("900")["card_hash"] == entries[0][6])
    check("adopt-raw-build-area", dbb.get("903")["build_area"] is None
          and dbb.get("903")["build_area_raw"] == "見使照",
          (dbb.get("903")["build_area"], dbb.get("903")["build_area_raw"]))
    ok, why = db_equal(pa, pb)
    check("adopt-many-db-identical", ok, why)
finally:
    dba.close()
    dbb.close()
    shutil.rmtree(da, ignore_errors=True)
    shutil.rmtree(dbdir, ignore_errors=True)

# --- A4. touch_seen: both SQL forms, removed reset, order for repeats ---
pa, da = tmpdb("touch_a")
pb, dbdir = tmpdb("touch_b")
dba, dbb = TrackerDB(pa), TrackerDB(pb)
try:
    def seed(db_):
        db_.upsert_many([(mk_item(i, hid=i), 25.0, 121.4, f"a{i}", 20.0, 9.0,
                          f"h{i}", "T0") for i in range(30)])
        db_.conn.execute("UPDATE listings SET removed=1")
        db_.conn.commit()
    seed(dba)
    seed(dbb)
    rows = [(str(i), float(i) / 10) for i in range(30)]
    rows += [("7", None), ("7", 1.75), ("13", None), ("29", None)]
    for hid, dist in rows:
        dba.touch_seen(hid, "T5", dist)
    cnt = commits_of(dbb)
    cnt["n"] = 0
    dbb.touch_seen_many(rows, "T5")
    check("touch-many-one-commit", cnt["n"] == 1, cnt["n"])
    check("touch-many-last-seen", dbb.get("3")["last_seen"] == "T5")
    check("touch-many-dist", dbb.get("3")["distance_km"] == 0.3, dbb.get("3")["distance_km"])
    check("touch-many-nodist-keeps-dist", dbb.get("13")["distance_km"] == 1.3,
          dbb.get("13")["distance_km"])
    check("touch-many-repeat-last-wins", dbb.get("7")["distance_km"] == 1.75,
          dbb.get("7")["distance_km"])
    check("touch-many-clears-removed", all(r["removed"] == 0 for r in dbb.active()),
          "some rows still removed")
    check("touch-many-unknown-id-noop", dbb.get("99") is None)
    ok, why = db_equal(pa, pb)
    check("touch-many-db-identical", ok, why)
    cnt["n"] = 0
    dbb.touch_seen_many((r for r in rows), "T6")     # generator input
    check("touch-many-generator", cnt["n"] == 1, cnt["n"])
    check("touch-many-generator-applied", dbb.get("3")["last_seen"] == "T6")
finally:
    dba.close()
    dbb.close()
    shutil.rmtree(da, ignore_errors=True)
    shutil.rmtree(dbdir, ignore_errors=True)

# --- A5. chunk boundaries: 0, 1, 499, 500, 501, 1000, 1001 ---
for n in [0, 1, 499, 500, 501, 1000, 1001]:
    pa, da = tmpdb(f"b_a{n}")
    pb, dbdir = tmpdb(f"b_b{n}")
    dba, dbb = TrackerDB(pa), TrackerDB(pb)
    try:
        items = [mk_item(i) for i in range(n)]
        entries = [(it, 25.0, 121.4, f"a{i}", 20.0, float(i), f"h{i}", "T0")
                   for i, it in enumerate(items)]
        per_row = [dba.upsert(*e) for e in entries]
        cnt = commits_of(dbb)
        cnt["n"] = 0
        batched = dbb.upsert_many(entries)
        want = math.ceil(n / WRITE_CHUNK)
        check(f"chunk-{n}-commits", cnt["n"] == want, f"{cnt['n']} want {want}")
        check(f"chunk-{n}-statuses", batched == per_row, f"{len(batched)} statuses")
        check(f"chunk-{n}-rows", dbb.count() == n, dbb.count())
        check(f"chunk-{n}-unique-ids",
              len({r[0] for r in dbb.conn.execute("SELECT id FROM listings")}) == n)
        check(f"chunk-{n}-last-row-written",
              (dbb.get(str(100000 + n - 1)) is not None) if n else (dbb.count() == 0))
        dba.record_scan("full", "T0", "T1", n, n, 0, 0, n)
        dbb.record_scan("full", "T0", "T1", n, n, 0, 0, n)
        ok, why = db_equal(pa, pb)
        check(f"chunk-{n}-db-identical", ok, why)
        trows = [(it["id"], float(i)) for i, it in enumerate(items)]
        cnt["n"] = 0
        dbb.touch_seen_many(trows, "T2")
        check(f"chunk-{n}-touch-commits", cnt["n"] == want, f"{cnt['n']} want {want}")
        for i, it in enumerate(items):
            dba.touch_seen(it["id"], "T2", float(i))
        check(f"chunk-{n}-touch-applied",
              all(dbb.get(it["id"])["last_seen"] == "T2" for it in items))
        ok, why = db_equal(pa, pb)
        check(f"chunk-{n}-touch-db-identical", ok, why)
        cnt["n"] = 0
        dbb.upsert_many([])
        dbb.adopt_many([])
        dbb.touch_seen_many([], "T0")
        check(f"chunk-{n}-empty-no-commit", cnt["n"] == 0, cnt["n"])
    finally:
        dba.close()
        dbb.close()
        shutil.rmtree(da, ignore_errors=True)
        shutil.rmtree(dbdir, ignore_errors=True)

# --- A6. chunk keyword override + generator input ---
p, d = tmpdb("chunkkw")
db = TrackerDB(p)
try:
    entries = [(mk_item(i), 25.0, 121.4, "a", 20.0, 1.0, f"h{i}", "T0") for i in range(25)]
    cnt = commits_of(db)
    cnt["n"] = 0
    check("chunk-kw-10-statuses", db.upsert_many(entries, chunk=10) == ["new"] * 25)
    check("chunk-kw-10-commits", cnt["n"] == 3, cnt["n"])
    cnt["n"] = 0
    db.upsert_many((e for e in entries), chunk=1)
    check("chunk-kw-1-commits", cnt["n"] == 25, cnt["n"])
    check("chunk-kw-1-same-after", db.upsert_many(entries[:1], chunk=1) == ["same"])
    cnt["n"] = 0
    db.upsert_many([], chunk=0)
    db.touch_seen_many([], "T0", chunk=0)
    check("chunk-zero-falls-back", cnt["n"] == 0, cnt["n"])
    check("chunk-count-25", db.count() == 25, db.count())
finally:
    db.close()
    shutil.rmtree(d, ignore_errors=True)

# --- A7. removed-detection after bulk writes ---
pa, da = tmpdb("rem_a")
pb, dbdir = tmpdb("rem_b")
dba, dbb = TrackerDB(pa), TrackerDB(pb)
try:
    ent = [(mk_item(i, hid=1000 + i, section=26), 25.0, 121.4, "a", 20.0, 1.0,
            f"h{i}", "T0") for i in range(10)]
    ent += [(mk_item(i, hid=2000 + i, section=6, region=1), 25.0, 121.4, "a", 20.0,
             1.0, f"g{i}", "T0") for i in range(5)]
    for e in ent:
        dba.upsert(*e)
    dbb.upsert_many(ent)
    seen = [str(1000 + i) for i in range(8)]
    n1 = dba.mark_removed_not_seen(seen, [(3, 26), (1, 6)])
    n2 = dbb.mark_removed_not_seen(seen, [(3, 26), (1, 6)])
    check("removed-same-count", n1 == n2 == 7, (n1, n2))
    ok, why = db_equal(pa, pb)
    check("removed-db-identical", ok, why)
    check("active-only-unremoved", len(dbb.active()) == 15 - n2, (len(dbb.active()), n2))
finally:
    dba.close()
    dbb.close()
    shutil.rmtree(da, ignore_errors=True)
    shutil.rmtree(dbdir, ignore_errors=True)


# ========================================================== B. end-to-end scan
print("=== B. scrape_591.main(): batched path vs per-row path ===")


class FakeCookies:
    def set(self, *a, **kw):
        pass

    def get_dict(self):
        return {}


class FakeSession:
    def __init__(self):
        self.cookies = FakeCookies()
        self.headers = self

    def update(self, *a, **kw):
        pass


def card_html(i, price="28,000", layout="2房1廳", area="26坪"):
    """One list card as parse_list_html expects it."""
    return (f'<div class="item-info"><div class="item-info-title">'
            f'<a href="https://rent.591.com.tw/{100000 + i}">T{i}</a></div>'
            f'<div class="item-info-txt">整層住家 {layout} {area} 3F/4F</div>'
            f'<div class="item-info-txt">板橋區-文化路二段</div>'
            f'<div class="item-info-txt">近捷運海山站</div>'
            f'<div class="item-info-txt">仲介江小姐 19分鐘內更新</div>'
            f'<div class="item-info-price"><strong>{price}</strong></div></div>')


def pages_for(ids, bump=()):
    """One section's pages of 30 cards (then a short page ends the crawl)."""
    out = []
    for start in range(0, len(ids), 30):
        out.append("<html>" + "".join(
            card_html(i, price=price_for(i, bump), layout=layout_for(i),
                      area=area_for(i))
            for i in ids[start:start + 30]) + "</html>")
    return out


class FakeNet:
    """Mocked network: list pages from a per-run script, details from detail_for."""

    def __init__(self):
        self.pages = []
        self.detail_calls = []

    def fetch_with_retry(self, session, url, headers=None, timeout=25, tries=5, kind="html"):
        text = ""
        if "&section=" in url:
            q = dict(p.split("=", 1) for p in url.split("?", 1)[1].split("&") if "=" in p)
            if (q.get("region"), q.get("section")) == ("3", "26"):
                text = self.pages.pop(0) if self.pages else ""

        class R:
            status_code = 200
        r = R()
        r.text = text
        return r

    def fetch_detail(self, session, hid):
        self.detail_calls.append(hid)
        return detail_for(int(hid) - 100000)


class CountingDB(TrackerDB):
    """TrackerDB + a statement trace that counts COMMITs (incl. main()'s own)."""

    last = None

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.commits = {"n": 0}
        self.conn.set_trace_callback(
            lambda s: self.commits.__setitem__(
                "n", self.commits["n"] + (1 if s.strip().upper().startswith("COMMIT") else 0)))
        CountingDB.last = self


class FrozenDatetime:
    """Stand-in for scrape_591.datetime with a pinned clock, so two runs of the
    same scenario stamp identical first_seen / last_seen / scans rows."""

    @staticmethod
    def now():
        return _dt.datetime(2026, 9, 30, 12, 0, 0)


BULK = ("upsert_many", "adopt_many", "touch_seen_many")
REUSE_RE = re.compile(r"\[diff\] reuse: (\d+) unchanged \+ (\d+) trusted-cache, "
                      r"(\d+) need detail fetch")


def run_scenario(tag, per_row, chunk, n):
    """Run full -> diff -> diff in a fresh temp dir. Returns paths + stdout."""
    workdir = tempfile.mkdtemp(prefix=f"f13_e2e_{tag}_")
    db_path = os.path.join(workdir, "listings.db")
    out_csv = os.path.join(workdir, "results_2_5km.csv")
    scan_log = os.path.join(workdir, "scan_log.txt")

    ids1 = list(range(n))
    gone = {i for i in ids1 if is_kept(i) and i % 11 == 5}   # vanish for run 2
    ids2 = [i for i in ids1 if i not in gone] + pick_clean(3, 900001)  # 3 new in run 2
    ids3 = list(ids2) + pick_clean(1, 950001)                        # 1 new in run 3
    bump = {i for i in ids1 if is_kept(i) and i % 11 == 0}   # price edit -> changed
    adopt_idx = [i for i in ids2 if clean_index(i)][:4]      # -> legacy cache rows

    net = FakeNet()
    orig = {
        "fetch_with_retry": S.fetch_with_retry, "fetch_detail": S.fetch_detail,
        "make_session": S.make_session, "thread_session": S.thread_session,
        "TrackerDB": S.TrackerDB, "datetime": S.datetime, "WRITE_CHUNK": S.WRITE_CHUNK,
        "sleep": time.sleep, "uniform": random.uniform, "argv": sys.argv,
        "cwd": os.getcwd(), "pw": os.environ.get("USE_PLAYWRIGHT", ""),
        "bulk": {b: getattr(TrackerDB, b) for b in BULK},
    }
    runs = []
    try:
        S.fetch_with_retry = net.fetch_with_retry
        S.fetch_detail = net.fetch_detail
        S.make_session = lambda region=3: FakeSession()
        S.thread_session = lambda: object()
        S.TrackerDB = CountingDB
        S.datetime = FrozenDatetime
        S.WRITE_CHUNK = WRITE_CHUNK if chunk is None else chunk
        time.sleep = lambda s: None
        random.uniform = lambda a, b: 0.0
        os.environ["USE_PLAYWRIGHT"] = ""
        S._cf_cooldown_until = 0.0
        os.chdir(workdir)
        if per_row:
            # reference implementation: identical code path, one commit per row
            TrackerDB.upsert_many = lambda self, entries, chunk=chunk: [
                self.upsert(*e) for e in entries]
            TrackerDB.adopt_many = lambda self, entries, chunk=chunk: [
                self.adopt(*e) for e in entries]
            TrackerDB.touch_seen_many = lambda self, rows, now, chunk=chunk: [
                self.touch_seen(hid, now, dist) for hid, dist in rows]
        # run 1 stores the un-bumped cards; runs 2/3 show the bumped price, so
        # those listings are refetched and reported as 'changed'
        plan = [("full", ids1, set()), ("diff", ids2, bump), ("diff", ids3, bump)]
        for k, (mode, ids, bp) in enumerate(plan):
            if k == 1:
                # seed legacy JSON-cache rows (card_hash NULL) so the diff run
                # takes the trust-cache adopt path
                seed = TrackerDB(db_path)
                for i in adopt_idx:
                    seed.conn.execute("DELETE FROM listings WHERE id=?", (str(100000 + i),))
                seed.conn.commit()
                lat, lng, addr, ba = detail_for(adopt_idx[0])
                seed.import_cache({str(100000 + i): {"lat": lat, "lng": lng,
                                                      "addr": "legacy addr",
                                                      "build_area": 19.5}
                                   for i in adopt_idx})
                seed.close()
            net.pages = pages_for(ids, bp)
            sys.argv = ["scrape_591.py", "--mode", mode, "--db", db_path,
                        "-o", out_csv, "--scan-log", scan_log, "--workers", "1",
                        "--sections", "26"]
            buf = io.StringIO()
            CountingDB.last = None
            with contextlib.redirect_stdout(buf):
                S.main()
            runs.append({"mode": mode, "out": buf.getvalue(),
                         "commits": CountingDB.last.commits["n"] if CountingDB.last else 0})
    finally:
        for b in BULK:
            setattr(TrackerDB, b, orig["bulk"][b])
        S.fetch_with_retry = orig["fetch_with_retry"]
        S.fetch_detail = orig["fetch_detail"]
        S.make_session = orig["make_session"]
        S.thread_session = orig["thread_session"]
        S.TrackerDB = orig["TrackerDB"]
        S.datetime = orig["datetime"]
        S.WRITE_CHUNK = orig["WRITE_CHUNK"]
        time.sleep = orig["sleep"]
        random.uniform = orig["uniform"]
        sys.argv = orig["argv"]
        os.environ["USE_PLAYWRIGHT"] = orig["pw"]
        os.chdir(orig["cwd"])
    return {"dir": workdir, "db": db_path, "full_csv": out_csv, "log": scan_log,
            "runs": runs, "net": net, "bump": sorted(bump), "adopt_idx": adopt_idx,
            "ids1": ids1, "ids2": ids2, "ids3": ids3,
            "diff_csvs": sorted(os.path.join(workdir, f) for f in os.listdir(workdir)
                                if f.startswith("results_2_5km_"))}


# B1. the mocked scan really does exercise every write path
small = run_scenario("small", per_row=False, chunk=None, n=60)
try:
    txt = "".join(r["out"] for r in small["runs"])
    rlines = [result_line(r["out"]) for r in small["runs"]]
    check("scenario-has-changed-rows", len(small["bump"]) >= 2, small["bump"])
    check("scenario-has-adopt-rows", len(small["adopt_idx"]) == 4, small["adopt_idx"])
    check("e2e-three-runs", len(small["runs"]) == 3 and all(rlines), rlines)
    check("e2e-result-line-format",
          all(rl.startswith("RESULT matched=") for rl in rlines), rlines[-1])
    check("e2e-new-counters", max(num_after(rl, "new=") for rl in rlines) > 0, rlines[-1])
    check("e2e-changed-counters", max(num_after(rl, "changed=") for rl in rlines) > 0,
          rlines[-1])
    check("e2e-same-counters", max(num_after(rl, "same=") for rl in rlines) > 0,
          rlines[-1])
    check("e2e-adopted-counters", max(num_after(rl, "adopted=") for rl in rlines) > 0,
          rlines[-1])
    check("e2e-removed-counters", max(num_after(rl, "removed=") for rl in rlines) > 0,
          rlines[-1])
    check("e2e-no-geo-branch", max(num_after(r["out"], "no-geo: ") for r in small["runs"]) > 0)
    check("e2e-detail-err-branch", "[detail-err]" in txt)
    check("e2e-area-filter-branch", max(num_after(r["out"], "area<=") for r in small["runs"]) > 0)
    check("e2e-price-filter-branch", "price<50000: dropped 0" not in txt)
    check("e2e-reuse-line", "[diff] reuse:" in txt)
    check("e2e-trust-cache-line", "trusted-cache" in txt)
    check("e2e-full-csv-nonempty", len(read_csv(small["full_csv"])) > 0)
    check("e2e-diff-csv-new-only", {r["id"] for r in read_csv(small["diff_csvs"][0])}
          == {str(100000 + i) for i in pick_clean(3, 900001)},
          [r["id"] for r in read_csv(small["diff_csvs"][0])])
    check("e2e-scan-log", len(open(small["log"], encoding="utf-8").read().splitlines()) == 4)
    cols_, rows_ = dump(small["db"])
    check("e2e-listing-count", len(rows_) > 40, len(rows_))
    # `removed` is not the last column: region was added by ALTER TABLE
    ridx = cols_.index("removed")
    check("e2e-removed-rows-flagged", any(r[ridx] == 1 for r in rows_),
          [r[0] for r in rows_ if r[ridx] == 1])
    check("e2e-scan-rows", len(dump(small["db"], "scans")[1]) == 3,
          len(dump(small["db"], "scans")[1]))
finally:
    shutil.rmtree(small["dir"], ignore_errors=True)

# B2. THE main check: same scenario, batched path vs per-row path
N = 900          # big enough that the detail phase crosses the 500-row chunk
t0 = time.perf_counter()
batched = run_scenario("batched", per_row=False, chunk=None, n=N)
t_batched = time.perf_counter() - t0
t0 = time.perf_counter()
perrow = run_scenario("perrow", per_row=True, chunk=None, n=N)
t_perrow = time.perf_counter() - t0
try:
    ok, why = db_equal(batched["db"], perrow["db"], tables=("listings", "scans"))
    check("e2e-db-identical", ok, why)
    check("e2e-db-rows-written", len(dump(batched["db"])[1]) > 500,
          len(dump(batched["db"])[1]))
    check("e2e-full-csv-identical",
          read_csv(batched["full_csv"]) == read_csv(perrow["full_csv"]),
          f"{len(read_csv(batched['full_csv']))} vs {len(read_csv(perrow['full_csv']))}")
    check("e2e-full-csv-has-location-col", "location" in read_csv(batched["full_csv"])[0])
    check("e2e-diff-csvs-identical",
          [read_csv(p) for p in batched["diff_csvs"]]
          == [read_csv(p) for p in perrow["diff_csvs"]])
    check("e2e-diff-csv-names-identical",
          [os.path.basename(p) for p in batched["diff_csvs"]]
          == [os.path.basename(p) for p in perrow["diff_csvs"]],
          [os.path.basename(p) for p in batched["diff_csvs"]])
    for b, p in zip(batched["runs"], perrow["runs"]):
        tag = b["mode"]
        # the RESULT line carries the CSV path, so normalize the two temp dirs
        bl, pl = (norm(result_line(b["out"]), batched["dir"]),
                  norm(result_line(p["out"]), perrow["dir"]))
        check(f"e2e-{tag}-result-line-identical", bl == pl, f"{bl} | {pl}")
        check(f"e2e-{tag}-progress-identical",
              [l for l in b["out"].splitlines() if l.startswith("PROGRESS ")]
              == [l for l in p["out"].splitlines() if l.startswith("PROGRESS ")])
        check(f"e2e-{tag}-commits-drop", b["commits"] < p["commits"],
              f"batched={b['commits']} per-row={p['commits']}")
    # ~ceil(N/500) commits per write phase, not one per row
    for i, (b, p) in enumerate(zip(batched["runs"], perrow["runs"])):
        out = b["out"]
        # "[diff] reuse: A unchanged + B trusted-cache, C need detail fetch"
        m = REUSE_RE.search(out)
        n_touch, n_adopt = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
        n_upsert = num_after(out, "detail-calls=")
        c = WRITE_CHUNK
        want = -(-n_touch // c) + -(-n_adopt // c) + -(-n_upsert // c) + 5
        check(f"e2e-run{i}-commits-are-chunked", b["commits"] <= want,
              f"{b['commits']} commits, <= {want} "
              f"(touch={n_touch} adopt={n_adopt} upsert={n_upsert})")
        check(f"e2e-run{i}-per-row-commits-were-per-row",
              p["commits"] >= n_touch + n_adopt + n_upsert,
              f"{p['commits']} >= {n_touch + n_adopt + n_upsert}")
    check("e2e-detail-phase-crosses-500",
          any(num_after(r["out"], "detail-calls=") > WRITE_CHUNK for r in batched["runs"]),
          [num_after(r["out"], "detail-calls=") for r in batched["runs"]])
    print(f"    commits per run (full,diff,diff): "
          f"batched={[r['commits'] for r in batched['runs']]} "
          f"per-row={[r['commits'] for r in perrow['runs']]}")
    print(f"    wall clock (network mocked, temp DB): batched={t_batched:.2f}s "
          f"per-row={t_perrow:.2f}s")
finally:
    shutil.rmtree(batched["dir"], ignore_errors=True)
    shutil.rmtree(perrow["dir"], ignore_errors=True)

# B3. the scraper's own chunk boundary, with WRITE_CHUNK patched small
b2 = run_scenario("chunk7", per_row=False, chunk=7, n=60)
p2 = run_scenario("chunk7row", per_row=True, chunk=7, n=60)
try:
    ok, why = db_equal(b2["db"], p2["db"], tables=("listings", "scans"))
    check("e2e-chunk7-db-identical", ok, why)
    check("e2e-chunk7-csv-identical",
          read_csv(b2["full_csv"]) == read_csv(p2["full_csv"]))
    check("e2e-chunk7-commits-drop",
          b2["runs"][0]["commits"] < p2["runs"][0]["commits"],
          f"{b2['runs'][0]['commits']} vs {p2['runs'][0]['commits']}")
    check("e2e-chunk7-commits-scale", b2["runs"][0]["commits"] >= 8,
          f"{b2['runs'][0]['commits']} commits for ~40 rows at chunk=7")
    check("e2e-chunk7-result-line-identical",
          norm(result_line(b2["runs"][0]["out"]), b2["dir"])
          == norm(result_line(p2["runs"][0]["out"]), p2["dir"]))
finally:
    shutil.rmtree(b2["dir"], ignore_errors=True)
    shutil.rmtree(p2["dir"], ignore_errors=True)

# B4. the scan path no longer calls the per-row writers
src = open(os.path.join(REPO, "scrape_591.py"), encoding="utf-8").read()
check("src-no-per-row-touch", "db.touch_seen(" not in src)
check("src-no-per-row-adopt", "db.adopt(" not in src)
check("src-no-per-row-upsert", "db.upsert(" not in src)
check("src-uses-bulk", all(m in src for m in ("db.touch_seen_many(", "db.adopt_many(",
                                            "db.upsert_many(")))
check("src-imports-write-chunk", "WRITE_CHUNK" in src)
check("src-no-new-cli-flag", "--chunk" not in src and "--db-chunk" not in src)
ldb = open(os.path.join(REPO, "listing_db.py"), encoding="utf-8").read()
check("src-helpers-exist", all(h in ldb for h in
                               ("_upsert_row", "_adopt_row", "_touch_seen_row",
                                "upsert_many", "adopt_many", "touch_seen_many")))
check("src-stdlib-only", "import requests" not in ldb and "import numpy" not in ldb)
# one copy of the SQL / change-detection: the INSERT and the conditional
# last_changed UPDATE exist only inside _upsert_row
check("src-single-insert-stmt", ldb.count("INSERT INTO listings") == 1,
      ldb.count("INSERT INTO listings"))
check("src-single-last-changed", ldb.count("last_changed=?") == 1,
      ldb.count("last_changed=?"))
check("src-single-change-test", ldb.count("old_sig != detail_sig(") == 1,
      ldb.count("old_sig != detail_sig("))
# touch_seen x2 forms + upsert UPDATE + adopt UPDATE
check("src-removed-reset-4-sites", ldb.count("removed=0 WHERE id=?") == 4,
      ldb.count("removed=0 WHERE id=?"))
check("real-db-untouched", os.path.getsize(os.path.join(REPO, "listings.db")) > 0)


# ================================================================ C. benchmark
print("=== C. measured before/after (temp DB, real fsyncs) ===")


def bench(n, chunk):
    """Upsert n fresh rows: chunk=None -> the old per-row path (1 commit each)."""
    p, d = tmpdb("bench")
    db = TrackerDB(p)
    try:
        rows = [(mk_item(i), 25.0 + (i % 100) * 0.0001, 121.4, f"addr{i}",
                 20.0 + (i % 7), float(i), f"h{i}", "T0") for i in range(n)]
        cnt = commits_of(db)
        cnt["n"] = 0
        t0 = time.perf_counter()
        if chunk is None:
            for e in rows:
                db.upsert(*e)                       # the old per-row path
        else:
            db.upsert_many(rows, chunk=chunk)
        return time.perf_counter() - t0, cnt["n"]
    finally:
        db.close()
        shutil.rmtree(d, ignore_errors=True)


NB = 1000
t_row, c_row = bench(NB, None)
t_chunk, c_chunk = bench(NB, WRITE_CHUNK)
t_chunk7, c_chunk7 = bench(NB, 7)
print(f"    {NB} fresh upserts, per-row commit : {t_row:6.2f}s  {c_row:4d} commits  "
      f"{t_row / NB * 1000:8.3f} ms/row")
print(f"    {NB} fresh upserts, chunk={WRITE_CHUNK:<4d}      : {t_chunk:6.2f}s  {c_chunk:4d} commits  "
      f"{t_chunk / NB * 1000:8.4f} ms/row")
print(f"    {NB} fresh upserts, chunk=7        : {t_chunk7:6.2f}s  {c_chunk7:4d} commits  "
      f"{t_chunk7 / NB * 1000:8.4f} ms/row")
check("bench-chunk-faster", t_chunk < t_row / 5, f"{t_chunk:.2f}s vs {t_row:.2f}s")
check("bench-commit-count", c_chunk == math.ceil(NB / WRITE_CHUNK) == 2,
      (c_chunk, math.ceil(NB / WRITE_CHUNK)))
check("bench-per-row-commit-count", c_row == NB, c_row)

# nothing left half-written: no journal, DB fully readable after chunked writes
p, d = tmpdb("jrnl")
db = TrackerDB(p)
try:
    db.upsert_many([(mk_item(i), 25.0, 121.4, "a", 20.0, 1.0, f"h{i}", "T0")
                    for i in range(50)], chunk=10)
    db.close()
    check("no-journal-left", not os.path.exists(p + "-journal"))
    check("db-readable-after-chunks", len(dump(p)[1]) == 50)
finally:
    try:
        db.close()
    except Exception:
        pass
    shutil.rmtree(d, ignore_errors=True)

print(f"\nQA F13: ALL {len(PASSED)} checks passed")
