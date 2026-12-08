#!/usr/bin/env python3
"""QA F2: filters + CSV. Offline."""
import sys, os, csv, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from types import SimpleNamespace
import scrape_591 as S

def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}: {name} {detail}")
    if not cond:
        raise AssertionError(f"FAILED {name} {detail}")

check("bed-3", S.parse_bedrooms("3房2廳") == 3)
check("bed-2", S.parse_bedrooms("2房1廳") == 2)
check("bed-empty", S.parse_bedrooms("") is None)
check("bed-none", S.parse_bedrooms(None) is None)
check("bed-studio", S.parse_bedrooms("套房") is None)

check("area-numeric", S.parse_build_area("16.50坪") == 16.5)
check("area-int", S.parse_build_area("26坪") == 26.0)
check("area-raw", S.parse_build_area("見使照") == "見使照")
check("area-empty", S.parse_build_area("") == "")

check("hav-zero", S.haversine_km(25.012, 121.4767, 25.012, 121.4767) == 0.0)
d1 = S.haversine_km(25.012, 121.4767, 25.022, 121.4767)
check("hav-1km", 0.9 < d1 < 1.4, f"{d1}")
d2 = S.haversine_km(25.022, 121.4767, 25.012, 121.4767)
check("hav-sym", abs(d1 - d2) < 1e-9)

def mkargs(radius=2.5, max_price=50000, min_build_area=17.0):
    return SimpleNamespace(radius=radius, max_price=max_price, min_build_area=min_build_area)

def mkitem(price="28000", bedrooms=2, area="26坪"):
    return {"price_raw": price, "bedrooms": bedrooms, "area": area}

check("pass-ok", S.passes_filters(mkitem(), 20.0, 1.0, mkargs(), {2, 3}) is True)
check("fail-dist", S.passes_filters(mkitem(), 20.0, 3.0, mkargs(), {2, 3}) is False)
check("fail-dist-none", S.passes_filters(mkitem(), 20.0, None, mkargs(), {2, 3}) is False)
check("fail-price-high", S.passes_filters(mkitem("60000"), 20.0, 1.0, mkargs(), {2, 3}) is False)
check("fail-price-eq", S.passes_filters(mkitem("50000"), 20.0, 1.0, mkargs(), {2, 3}) is False)
check("fail-price-missing", S.passes_filters(mkitem(""), 20.0, 1.0, mkargs(), {2, 3}) is False)
check("fail-bed", S.passes_filters(mkitem(bedrooms=1), 20.0, 1.0, mkargs(), {2, 3}) is False)
check("fail-area-small", S.passes_filters(mkitem(), 15.0, 1.0, mkargs(), {2, 3}) is False)
check("keep-build-unknown-card-good", S.passes_filters(mkitem(), "見使照", 1.0, mkargs(), {2, 3}) is True)
check("drop-both-unknown", S.passes_filters(mkitem(area=""), "見使照", 1.0, mkargs(), {2, 3}) is False)
check("fail-card-area-small", S.passes_filters(mkitem(area="15坪"), 20.0, 1.0, mkargs(), {2, 3}) is False)
check("fail-card-area-boundary", S.passes_filters(mkitem(area="17坪"), 20.0, 1.0, mkargs(), {2, 3}) is False)
check("pass-card-area-unknown", S.passes_filters(mkitem(area=""), 20.0, 1.0, mkargs(), {2, 3}) is True)
check("nolimit-price", S.passes_filters(mkitem("90000"), 20.0, 1.0, mkargs(max_price=0), {2, 3}) is True)
check("nolimit-bed", S.passes_filters(mkitem(bedrooms=1), 20.0, 1.0, mkargs(), set()) is True)
check("nolimit-area", S.passes_filters(mkitem(), "見使照", 1.0, mkargs(min_build_area=0), {2, 3}) is True)

# CSV contract: nearest-first, round 3, header, utf-8-sig
rows = [(2.34567, {"title": "B", "price_raw": "30000", "layout": "3房2廳", "bedrooms": 3,
                   "area": "30坪", "floor": "5F", "district_street": "ds", "mrt": "",
                   "agent": "a", "updated": "u", "url": "http://x/2", "id": "2"},
         25.0, 121.5, "addrB", 22.0),
        (0.51234, {"title": "A", "price_raw": "28000", "layout": "2房1廳", "bedrooms": 2,
                   "area": "26坪", "floor": "3F", "district_street": "ds", "mrt": "",
                   "agent": "a", "updated": "u", "url": "http://x/1", "id": "1"},
         25.01, 121.47, "addrA", 20.0)]
rows.sort(key=lambda r: r[0])
check("csv-sort", rows[0][1]["id"] == "1")
with tempfile.NamedTemporaryFile(suffix=".csv", delete=False, mode="w", encoding="utf-8-sig", newline="") as f:
    path = f.name
    cols = ["distance_km", "title", "price_ntd", "layout", "bedrooms", "area",
            "build_area_excl_public_ping", "floor", "address_detail", "district_street",
            "mrt", "agent", "updated", "url", "lat", "lng", "id"]
    w = csv.DictWriter(f, fieldnames=cols)
    w.writeheader()
    for d, it, lat, lng, addr, build in rows:
        w.writerow({"distance_km": round(d, 3), "title": it["title"], "price_ntd": it["price_raw"],
                    "layout": it["layout"], "bedrooms": it["bedrooms"], "area": it["area"],
                    "build_area_excl_public_ping": build, "floor": it["floor"],
                    "address_detail": addr, "district_street": it["district_street"],
                    "mrt": it["mrt"], "agent": it["agent"], "updated": it["updated"],
                    "url": it["url"], "lat": lat, "lng": lng, "id": it["id"]})
with open(path, encoding="utf-8-sig") as f:
    r = list(csv.DictReader(f))
check("csv-rows", len(r) == 2)
check("csv-header", r[0].keys() and "distance_km" in r[0] and "build_area_excl_public_ping" in r[0])
check("csv-round", r[0]["distance_km"] == str(round(0.51234, 3)), r[0]["distance_km"])
os.unlink(path)
print("\nQA F2: ALL passed")
