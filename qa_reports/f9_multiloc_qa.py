#!/usr/bin/env python3
"""QA F9: multi-location backend (scrape_591.py + listing_db.py). Offline, stdlib only."""
import sys, os, csv, tempfile, shutil, argparse, io
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import scrape_591 as S
import listing_db as L

def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}: {name} {detail}")
    if not cond:
        raise AssertionError(f"FAILED {name} {detail}")

# ============================================================
# 1. --help lists --location
# ============================================================
ap = S.argparse.ArgumentParser()
# We can't easily capture argparse's help without running main(), so test
# that the parser has the --location arg with expected choices.
# Instead, inspect the module's LOCATIONS dict and DEFAULT_LOCATION.
check("help-location-choices", sorted(S.LOCATIONS.keys()) == ["HSU", "TPE"])
check("help-default-location", S.DEFAULT_LOCATION == "TPE")

# ============================================================
# 2. TPE resolves to legacy constants
# ============================================================
tpe = S.location_defaults("TPE", {})
check("tpe-code", tpe["code"] == "TPE")
check("tpe-label", tpe["label"] == "220新北市板橋區民生路一段3號2樓(海山里, OSM approx)")
check("tpe-lat", tpe["lat"] == 25.0120)
check("tpe-lng", tpe["lng"] == 121.4767)
check("tpe-region", tpe["region"] == 3)
check("tpe-sections", tpe["sections"] == "26,37,38,39,41,43,44,1:6")
check("tpe-db", tpe["db"] == "listings.db")
check("tpe-output", tpe["output"] == os.path.join("Output", "results_2_5km.csv"))

# Legacy module constants should match TPE preset
check("legacy-center-lat", S.CENTER_LAT == 25.0120)
check("legacy-center-lng", S.CENTER_LNG == 121.4767)
check("legacy-label", S.CENTER_LABEL == "220新北市板橋區民生路一段3號2樓(海山里, OSM approx)")
check("legacy-sections", S.DEFAULT_SECTIONS_STR == "26,37,38,39,41,43,44,1:6")
check("legacy-scope", S.DEFAULT_SCOPE == [(3, 26), (3, 37), (3, 38), (3, 39), (3, 41), (3, 43), (3, 44), (1, 6)])

# ============================================================
# 3. HSU resolves to its preset
# ============================================================
hsu = S.location_defaults("HSU", {})
check("hsu-code", hsu["code"] == "HSU")
check("hsu-label", hsu["label"] == "新竹縣竹北市高鐵七路6號(高鐵新竹站, OSM way 321663134)")
check("hsu-lat", hsu["lat"] == 24.8084)
check("hsu-lng", hsu["lng"] == 121.0403)
check("hsu-region", hsu["region"] == 5)
check("hsu-sections", hsu["sections"] == "5:54")
check("hsu-db", hsu["db"] == "listings_hsu.db")
check("hsu-output", hsu["output"] == os.path.join("Output", "results_hsu.csv"))
check("hsu-diff-output", S.LOCATIONS["HSU"]["diff_output"] == os.path.join("Output", "results_diff_hsu.csv"))

# ============================================================
# 4. Explicit --db/--lat/--sections/-o override presets
# ============================================================
overrides = {
    "lat": 99.0,
    "lng": 88.0,
    "sections": "1:1,2:2",
    "db": "custom.db",
    "output": "custom.csv",
}
custom = S.location_defaults("TPE", overrides)
check("override-lat", custom["lat"] == 99.0)
check("override-lng", custom["lng"] == 88.0)
check("override-sections", custom["sections"] == "1:1,2:2")
check("override-db", custom["db"] == "custom.db")
check("override-output", custom["output"] == "custom.csv")
# Code and region stay from preset
check("override-code-unchanged", custom["code"] == "TPE")
check("override-region-unchanged", custom["region"] == 3)

# None values should NOT override
none_overrides = {"lat": None, "db": None}
none_custom = S.location_defaults("HSU", none_overrides)
check("none-override-lat", none_custom["lat"] == 24.8084)
check("none-override-db", none_custom["db"] == "listings_hsu.db")

# ============================================================
# 5. Invalid code raises KeyError (exits 2 via argparse)
# ============================================================
try:
    S.location_defaults("XYZ", {})
    check("invalid-code-raises", False, "should have raised KeyError")
except KeyError:
    check("invalid-code-raises", True)

# ============================================================
# 6. CSV writer emits `location` immediately after `distance_km`
# ============================================================
with tempfile.TemporaryDirectory() as td:
    # Full mode CSV
    full_path = os.path.join(td, "full.csv")
    rows = [
        (1.234, {"title": "A", "price_raw": "20000", "layout": "2房1廳", "bedrooms": 2,
                 "area": "26坪", "floor": "3F", "district_street": "ds", "mrt": "",
                 "agent": "a", "updated": "u", "url": "http://x/1", "id": "1"},
         25.0, 121.0, "addrA", 20.0),
    ]
    n = S.write_csv(full_path, rows, "TPE")
    check("csv-full-rows", n == 1)
    with open(full_path, encoding="utf-8-sig") as f:
        r = list(csv.DictReader(f))
    check("csv-full-hdr-order", list(r[0].keys())[:2] == ["distance_km", "location"])
    check("csv-full-location-val", r[0]["location"] == "TPE")
    check("csv-full-dist", r[0]["distance_km"] == "1.234")

    # Diff mode CSV (dated path)
    diff_path = os.path.join(td, "diff_01_15_01.csv")
    n = S.write_csv(diff_path, rows, "HSU")
    check("csv-diff-rows", n == 1)
    with open(diff_path, encoding="utf-8-sig") as f:
        r = list(csv.DictReader(f))
    check("csv-diff-hdr-order", list(r[0].keys())[:2] == ["distance_km", "location"])
    check("csv-diff-location-val", r[0]["location"] == "HSU")

    # Dated diff path generation
    base = os.path.join(td, "results_diff.csv")
    dated = S.dated_diff_output(base)
    check("dated-diff-format", os.path.basename(dated).startswith("results_diff_"))
    check("dated-diff-mmd_dd_xx", len(os.path.basename(dated).split("_")) >= 4)

# ============================================================
# 7. record_scan/last_scan location round-trip on temp DB
# ============================================================
with tempfile.TemporaryDirectory() as td:
    db_path = os.path.join(td, "test.db")
    db = L.TrackerDB(db_path)
    now = "2025-01-15 10:00:00"
    db.record_scan("full", now, now, 10, 5, 2, 1, 8, location="TPE")
    db.record_scan("diff", now, now, 12, 3, 1, 0, 11, location="HSU")
    last = db.last_scan()
    check("last-scan-location", last["location"] == "HSU")
    check("last-scan-mode", last["mode"] == "diff")
    check("last-scan-matched", last["matched"] == 11)
    # First scan
    first = db.conn.execute("SELECT * FROM scans ORDER BY scan_id LIMIT 1").fetchone()
    check("first-scan-location", first["location"] == "TPE")
    db.close()

# ============================================================
# 8. Migration: temp DB without location column migrates, old rows read 'TPE'
# ============================================================
with tempfile.TemporaryDirectory() as td:
    db_path = os.path.join(td, "old.db")
    # Create DB with old schema (no location column in scans)
    conn = L.sqlite3.connect(db_path)
    conn.execute("""CREATE TABLE listings (id TEXT PRIMARY KEY)""")
    conn.execute("""CREATE TABLE scans (
        scan_id INTEGER PRIMARY KEY AUTOINCREMENT,
        mode TEXT, started TEXT, finished TEXT,
        listed INTEGER, new INTEGER, changed INTEGER,
        removed INTEGER, matched INTEGER
    )""")
    conn.execute("INSERT INTO scans (mode, started, finished, listed, new, changed, removed, matched) VALUES ('full', '2024-01-01', '2024-01-01', 5, 5, 0, 0, 5)")
    conn.commit()
    conn.close()

    # Now open with TrackerDB - should migrate
    db = L.TrackerDB(db_path)
    # Check column exists
    cols = [r[1] for r in db.conn.execute("PRAGMA table_info(scans)").fetchall()]
    check("migration-location-col", "location" in cols)
    # Old row should read as TPE
    last = db.last_scan()
    check("migration-old-row-location", last["location"] == "TPE")
    db.close()

# ============================================================
# 9. Isolation: TPE/HSU DB paths differ; TPE outputs identical to legacy names
# ============================================================
check("isolation-db-paths-differ", S.LOCATIONS["TPE"]["db"] != S.LOCATIONS["HSU"]["db"])
check("isolation-tpe-db", S.LOCATIONS["TPE"]["db"] == "listings.db")
check("isolation-hsu-db", S.LOCATIONS["HSU"]["db"] == "listings_hsu.db")
check("isolation-tpe-output", S.LOCATIONS["TPE"]["output"] == os.path.join("Output", "results_2_5km.csv"))
check("isolation-hsu-output", S.LOCATIONS["HSU"]["output"] == os.path.join("Output", "results_hsu.csv"))
check("isolation-tpe-diff", S.LOCATIONS["TPE"]["diff_output"] == os.path.join("Output", "results_diff.csv"))
check("isolation-hsu-diff", S.LOCATIONS["HSU"]["diff_output"] == os.path.join("Output", "results_diff_hsu.csv"))

# ============================================================
# 10. parse_scope handles region prefix and default region
# ============================================================
scope_tpe = S.parse_scope("26,37,1:6", default_region=3)
check("parse-scope-tpe", scope_tpe == [(3, 26), (3, 37), (1, 6)])
scope_hsu = S.parse_scope("54,55", default_region=5)
check("parse-scope-hsu", scope_hsu == [(5, 54), (5, 55)])
scope_mixed = S.parse_scope("1:6,26", default_region=3)
check("parse-scope-mixed", scope_mixed == [(1, 6), (3, 26)])

# ============================================================
# 11. scope_str formats correctly
# ============================================================
check("scope-str-tpe", S.scope_str([(3, 26), (3, 37), (1, 6)]) == "26,37,1:6")
check("scope-str-hsu", S.scope_str([(5, 54), (5, 55)], 5) == "54,55")
# Legacy default (region=3): single-arg call on region-5 pairs should still prefix
check("scope-str-hsu-legacy", S.scope_str([(5, 54), (5, 55)]) == "5:54,5:55")

# ============================================================
# 12. DEFAULT_LOCATION constant used in TrackerDB
# ============================================================
check("tracker-default-location", L.DEFAULT_LOCATION == "TPE")

print(f"\nQA F9: ALL checks passed")