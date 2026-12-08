#!/usr/bin/env python3
"""QA F3: SQLite tracker DB. Offline, tmp DB."""
import sys, os, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from listing_db import TrackerDB, card_hash

def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}: {name} {detail}")
    if not cond:
        raise AssertionError(f"FAILED {name} {detail}")

tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
tmp.close()
db = TrackerDB(tmp.name)
try:
    base = {"title": "T", "price_raw": "28000", "layout": "2房1廳", "area": "26坪",
            "floor": "3F", "district_street": "ds", "mrt": "m", "agent": "a",
            "updated": "19分鐘內更新", "url": "http://x/1", "id": "1", "bedrooms": 2, "section": 26}
    h1 = card_hash(base)
    check("hash-stable", card_hash(dict(base)) == h1)
    upd_only = dict(base, updated="5分鐘內更新")
    # updated excluded from hash per listing_db CARD_FIELDS
    check("hash-updated-ignored", card_hash(upd_only) == h1)
    changed = dict(base, price_raw="30000")
    check("hash-price-diff", card_hash(changed) != h1)

    st = db.upsert(base, 25.0, 121.5, "addr", 20.0, 1.0, h1, "2026-09-24 10:00:00")
    check("upsert-new", st == "new", st)
    check("count-1", db.count() == 1)
    row = db.get("1")
    check("get-build", row["build_area"] == 20.0, row["build_area"])
    check("first-seen", row["first_seen"] == "2026-09-24 10:00:00")

    st = db.upsert(dict(base), 25.0, 121.5, "addr", 20.0, 1.0, h1, "2026-09-24 11:00:00")
    check("upsert-same", st == "same", st)
    row2 = db.get("1")
    check("same-no-change-ts", row2["last_changed"] == "2026-09-24 10:00:00", row2["last_changed"])

    st = db.upsert(changed, 25.0, 121.5, "addr", 20.0, 1.0, card_hash(changed), "2026-09-24 12:00:00")
    check("upsert-changed-card", st == "changed", st)
    check("changed-ts", db.get("1")["last_changed"] == "2026-09-24 12:00:00")

    st = db.upsert(changed, 25.1, 121.5, "addr", 20.0, 1.1, card_hash(changed), "2026-09-24 13:00:00")
    check("upsert-changed-detail", st == "changed", st)

    # removed flag reset on upsert
    db.conn.execute("UPDATE listings SET removed=1 WHERE id='1'")
    db.conn.commit()
    st = db.upsert(changed, 25.1, 121.5, "addr", 20.0, 1.1, card_hash(changed), "2026-09-24 14:00:00")
    check("removed-reset", db.get("1")["removed"] == 0)

    # adopt legacy row
    db2path = tmp.name + "2"
    db2 = TrackerDB(db2path)
    n = db2.import_cache({"9": {"lat": 25.0, "lng": 121.5, "addr": "legacy", "build_area": 18.5},
                          "10": {"lat": 25.1, "lng": 121.6, "addr": "raw", "build_area": "見使照"}})
    check("import-2", n == 2, n)
    check("import-null-hash", db2.get("9")["card_hash"] is None)
    check("import-numeric", db2.get("9")["build_area"] == 18.5)
    check("import-raw", db2.get("10")["build_area_raw"] == "見使照", db2.get("10"))
    n2 = db2.import_cache({"9": {"lat": 1, "lng": 1, "addr": "x"}})
    check("import-skip-existing", n2 == 0)
    item9 = dict(base, id="9", section=26)
    h9 = card_hash(item9)
    fs_before = db2.get("9")["first_seen"]
    db2.adopt(item9, 25.0, 121.5, "legacy", 18.5, 1.0, h9, "2026-09-24 15:00:00")
    r9 = db2.get("9")
    check("adopt-hash", r9["card_hash"] == h9)
    check("adopt-firstseen", r9["first_seen"] == fs_before, (r9["first_seen"], fs_before))

    # touch_seen + mark_removed
    db2.touch_seen("9", "2026-09-24 16:00:00", 0.9)
    check("touch-seen", db2.get("9")["last_seen"] == "2026-09-24 16:00:00")
    c = db2.mark_removed_not_seen({"9"}, [26])
    check("mark-removed-count", c >= 0)
    # insert a row in section 26 then flag
    db2.upsert(dict(base, id="99", section=26), 25.0, 121.5, "a", 20.0, 1.0, "h99", "2026-09-24 16:00:00")
    c = db2.mark_removed_not_seen({"9"}, [26])
    check("mark-removed-flags-99", db2.get("99")["removed"] == 1)
    check("empty-sections", db2.mark_removed_not_seen({"9"}, []) == 0)
    check("active-excludes-removed", all(r["id"] != "99" for r in db2.active()))

    db.record_scan("diff", "2026-09-24 10:00:00", "2026-09-24 10:01:00", 5, 1, 2, 0, 3)
    ls = db.last_scan()
    check("scan-log", ls and ls["mode"] == "diff" and ls["matched"] == 3, ls)
    db.clear()
    check("clear", db.count() == 0)
    db2.close()
    os.unlink(db2path)
finally:
    db.close()
    os.unlink(tmp.name)
print("\nQA F3: ALL passed")
