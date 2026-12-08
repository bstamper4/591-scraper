#!/usr/bin/env python3
"""
591 Rent Scraper — apartments within 2.5km of a target address.
Target: 220 New Taipei City, Banqiao District, Haishan Village,
        Section 1, Minsheng Rd, No.3 2F (板橋區民生路一段3號2樓)
Filter: 整層住家 only (kind=1), multi-region scope
  (New Taipei 26,37,38,39,41,43,44 + Taipei 1:6 Wanhua)
Output: CSV sorted nearest-first with distance_km column.

Cloudflare strategy (layered):
  1. Plain requests + real browser headers + session cookies (T591_TOKEN,
     urlJumpIp). 591 list pages are Nuxt SSR so `.item-info` cards are in
     the initial HTML — no JS needed. This currently returns HTTP 200
     with no challenge from most IPs.
  2. Retry with exponential backoff + jitter on 403/503/429 or challenge
     markers ("Just a moment", "cf-chl", "Attention Required"). Session
     is refreshed (new cookies + token) between attempts.
  3. Polite crawling: random 1.5-3.5s delays, paginated firstRow offsets,
     resumable JSON cache so a blocked run can continue without re-fetch.
  4. Optional Playwright fallback (if installed + USE_PLAYWRIGHT=1): real
     Chromium renders the page and bypasses most Cloudflare checks.
     See fetch_list_playwright().

Distance strategy:
  - List cards only give district-street (e.g. 板橋區-文化路二段), NOT
    precise coords. So each listing ID is enriched via the BFF detail API:
      GET https://bff.591.com.tw/v1/house/rent/detail?id=<ID>
      headers: device=pc, deviceid=<T591_TOKEN cookie>
    which returns positionRound.lat / .lng + .address plus infoData['建物面積']
    (value with alias 不含公設 = main building area excluding public facilities).
  - Haversine distance from the active location's center (see LOCATIONS)
    filters <= RADIUS_KM.
  - Centers were geocoded via OSM Nominatim / OSM way nodes; see the
    LOCATIONS table below for each source. Override with --lat/--lng if you
    have exact GPS.

Locations (--location, default TPE):
  A location bundles the search center, the 591 sections to walk, the tracker
    DB file and the CSV outputs. One location = one DB file + its own outputs,
    so a --mode full scan (db.clear()) or removed-flagging can only ever affect
    the active location: the other location's DB, scan history and CSVs are
    never touched. Every output CSV carries a `location` column (right after
    distance_km) with the active 3-letter code, so mixed runs stay attributable.

    code  center                     sections             DB               full CSV              diff CSV base (-o)
    TPE   25.0120,121.4767 Banqiao   26,37,38,39,41,      listings.db      Output/               Output/results_diff.csv
          民生路一段3號2樓            43,44,1:6                              results_2_5km.csv
    HSU   5 stops, one DB+CSVs      5:54,1:10,          listings_hsu.db  Output/               Output/results_diff_hsu.csv
          (ZHU scan, radii vary)     3:34,3:50,3:49                        results_hsu.csv

  Usage:
  python3 scrape_591.py [--location TPE|HSU] [--radius 2.5]
                        [--max-pages 0] [--limit 0] [--delay 2.0]
                        [--sections 26,37,38,39,41,43,44,1:6]
                        [--lat 25.012 --lng 121.4767]
                        [--min-build-area 17] [--max-price 50000] [--bedrooms 2,3]
                        [-o Output/results_2_5km.csv]
  python3 scrape_591.py --location HSU                        # Hsinchu, own DB + CSVs
  python3 scrape_591.py --location HSU --mode diff \
          -o Output/results_diff_hsu.csv                      # dated HSU diff CSV
  Defaults for --sections/--lat/--lng/--db/-o come from the selected location;
  passing any of them explicitly overrides that preset for the run.
  TPE (the default) scans all districts touching the 2.5km circle:
  Banqiao(26), Yonghe(37), Zhonghe(38), Tucheng(39), Shulin(41),
  Sanchong(43), Xinzhuang(44) in region 3 + Wanhua(1:6) in region 1, kind=1,
  all pages. HSU (ZHU scan) walks five districts in one action —
  竹北市 5:54 (unlimited) + Neihu 1:10 (4km) + Xindian 3:34 (2km) +
  Danshui 3:50 (2km) + Bali 3:49 (2.5km) — sharing one DB/CSVs; each
  listing is measured against its nearest stop.
  Bare IDs use the location's default region (3 for TPE, 5 for HSU); use R:S
  syntax for other regions (e.g. 1:6).
  Over-fetch is intentional: haversine distance <= radius keeps only
  inside-circle listings afterwards.
  Keeping only: area rule (list-card area / 建物面積(不含公設): either
  known-under 17 ping or both unknown excludes; one known-good keeps),
  price < 50000 NTD, 2-3 bedrooms.
  Pass --min-build-area 0 / --max-price 0 / --bedrooms '' to disable a filter.

Scan modes (SQLite tracker: listings.db):
  --mode full : clear the DB and rescan everything (fresh baseline).
                CSV holds every matched listing.
  --mode diff : reuse stored details for unchanged listings; only NEW or
                CHANGED listings hit the detail API (much faster re-runs).
                CSV holds only NEW IDs first seen in THIS run (changed/same
                update the DB but are not listed). Listings that vanished
                are flagged removed.
  The legacy JSON cache is auto-imported into the DB once if the DB is empty.

Deps: requests, beautifulsoup4 (both preinstalled here). No pip needed.
"""
from __future__ import annotations
import argparse
import csv
import json
import math
import os
import random
import re
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

try:
    import requests
except ImportError:
    sys.exit("ERROR: 'requests' package required.")
try:
    from bs4 import BeautifulSoup
except ImportError:
    sys.exit("ERROR: 'beautifulsoup4' package required.")
from listing_db import TrackerDB, card_hash, WRITE_CHUNK

# ---------------- config ----------------
RADIUS_KM = 2.5
REGION = 3            # 1=Taipei, 3=New Taipei (default region when section has no prefix)
KIND = 1              # 1=整層住家
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
BFF_DETAIL = "https://bff.591.com.tw/v1/house/rent/detail?id={hid}"
CHALLENGE_MARKERS = ("Just a moment", "cf-chl", "Attention Required",
                     "cf_clearance", "Cloudflare Ray ID",
                     "The page has expired due to inactivity")
CACHE_FILE = "cache_591_details.json"   # legacy pre-DB cache; belongs to TPE

# ---------------- locations ----------------
# A search profile = center + 591 sections + tracker DB + CSV outputs.
# --location picks the preset; every value below is overridable per run.
#
# One location = one DB file, so --mode full (TrackerDB.clear()) and
# mark_removed_not_seen() can only ever touch the active location's rows:
# the other location keeps its listings, its scan history and its CSVs.
#
# TPE  板橋 民生路一段3號2樓 (New Taipei, the original single search).
#      center: OSM Nominatim "民生路一段, 板橋區" -> 海山里 25.0119935,
#      121.4767177, rounded 25.0120,121.4767.
#      sections: every district touching the 2.5km circle — 3:26 Banqiao,
#      3:37 Yonghe, 3:38 Zhonghe, 3:39 Tucheng, 3:41 Shulin, 3:43 Sanchong,
#      3:44 Xinzhuang, 1:6 Wanhua. Over-fetch is intentional: the haversine
#      radius filter afterwards keeps only <=2.5km, so extra districts cost
#      list-pages only, not false positives.
#
# HSU  新竹高鐵站 高鐵七路6號 (竹北市, Hsinchu County).
#      center: OSM way 321663134 (高鐵新竹站), tagged
#      addr:full=新竹縣竹北市高鐵七路6號 / addr:housenumber=6 /
#      addr:street=高鐵七路; node centroid 24.8083695,121.0402543, rounded
#      to 24.8084,121.0403. Cross-checked against the BFF detail API: cards
#      around it sit 0.15-0.51km out (e.g. 光明六路東二段 0.15km).
#      sections: 591 region 5 (新竹縣, nav link on rent.591.com.tw/list) and
#      section 54 (竹北市), read off the sectionid on 591's own list payload
#      for region 5 (cards with sectionid=54 all carry a 竹北市 address).
#      Sibling ids seen in the same payload: 55 湖口 56 新豐 57 新埔 58 關西
#      59 芎林 60 寶山 61 竹東 62 五峰 (region 4 = 新竹市: 371 東區, 372 北區).
#      A 2.5km circle around 高鐵七路 does spill past the 竹北 border onto the
#      犁頭山/下員山/下山/九甲埔 edges, but only rural pockets: every neighbouring
#      town centre is 3.8km+ out (新埔 3.8, 竹東 9.5, 芎林 5.4, 新竹市東區 6.7),
#      so 竹北市 (5:54) is the only section with rental inventory in the circle.
#      If a future location needs more, add the ids here — the radius filter
#      drops whatever lands outside anyway.
DEFAULT_LOCATION = "TPE"
LOCATIONS = {
    "TPE": {
        "label": "220新北市板橋區民生路一段3號2樓(海山里, OSM approx)",
        "lat": 25.0120,
        "lng": 121.4767,
        "region": 3,
        "sections": "26,37,38,39,41,43,44,1:6",
        "db": "listings.db",
        "output": os.path.join("Output", "results_2_5km.csv"),
        # Base path for --mode diff, which dates it to <stem>_MM_DD_XX.csv.
        # Not a -o default (that would change today's diff naming); pass it
        # explicitly, exactly as the runner app does for TPE.
        "diff_output": os.path.join("Output", "results_diff.csv"),
        # Per-location filter defaults (each overridable per run — see
        # LOCATION_KEYS): radius km (0 = unlimited), min build area ping,
        # max price NTD exclusive (0 = no limit), bedrooms, and whether
        # listings with BOTH areas unknown are kept or dropped.
        "radius": RADIUS_KM,
        "min_build_area": 17.0,
        "max_price": 50000,
        "bedrooms": "2,3",
        "unknown_area": "include",
    },
    "HSU": {
        "label": "新竹縣竹北市高鐵七路6號(高鐵新竹站, OSM way 321663134)",
        "lat": 24.8084,
        "lng": 121.0403,
        "region": 5,
        "sections": "5:54,1:10,3:34,3:50,3:49",
        "db": "listings_hsu.db",
        "output": os.path.join("Output", "results_hsu.csv"),
        "diff_output": os.path.join("Output", "results_diff_hsu.csv"),
        # Whole-Zhubei scope: no radius limit, lower area bar, unknown
        # areas kept, wider price/bedroom band than TPE.
        "radius": 0,
        "min_build_area": 15.0,
        "max_price": 40000,
        "bedrooms": "1,2,3",
        "unknown_area": "include",
        # Fixed multi-stop geometry (ZHU scan): one DB and one scan
        # action over five centers; only the per-stop radius differs, every
        # other filter is shared. Presence of "stops" locks the --lat/--lng/
        # --radius overrides (ignored with a log note). Sections stay one
        # union string so --sections keeps working as a scope override.
        # Section ids read off 591's own data (region 5:54 Zhubei, 1:10
        # Neihu, 3:34 Xindian, 3:50 Danshui, 3:49 Bali).
        "stops": [
            {"name": "Zhubei", "lat": 24.8084, "lng": 121.0403, "radius": 0},
            {"name": "Neihu", "lat": 25.104207, "lng": 121.608363, "radius": 4.0},
            {"name": "Xindian", "lat": 24.953367, "lng": 121.537758, "radius": 2.0},
            {"name": "Danshui", "lat": 25.155188, "lng": 121.459694, "radius": 2.0},
            {"name": "Bali", "lat": 25.151818, "lng": 121.414046, "radius": 2.5},
        ],
    },
}

# Legacy module constants: the TPE presets, kept so existing importers and
# help text keep working without a --location argument.
_TPE_DEFAULTS = LOCATIONS[DEFAULT_LOCATION]
CENTER_LAT = _TPE_DEFAULTS["lat"]
CENTER_LNG = _TPE_DEFAULTS["lng"]
CENTER_LABEL = _TPE_DEFAULTS["label"]
DEFAULT_SECTIONS_STR = _TPE_DEFAULTS["sections"]
DEFAULT_SCOPE = [(3, 26), (3, 37), (3, 38), (3, 39), (3, 41), (3, 43), (3, 44), (1, 6)]
DEFAULT_SECTIONS = [26, 39, 38]  # legacy plain-section default (region 3)

# keys of a location preset that --location supplies (and CLI flags override)
LOCATION_KEYS = ("lat", "lng", "sections", "db", "output",
                 "radius", "min_build_area", "max_price", "bedrooms",
                 "unknown_area")


def location_defaults(code=None, overrides=None):
    """Resolve a location code into effective settings for one run.

    code       : location code, default DEFAULT_LOCATION.
    overrides  : optional {key: value} of explicitly-passed CLI values; a
                 None value means "flag not given" and keeps the preset.
    Returns {"code", "label", "region", "lat", "lng", "sections", "db",
    "output", "radius", "min_build_area", "max_price", "bedrooms",
    "unknown_area", "stops"} with the overrides applied. A preset with
    "stops" (multi-stop HSU) locks the --lat/--lng/--radius overrides —
    the fixed stop geometry wins and explicit flags are ignored.
    Raises KeyError on unknown code.
    """
    code = code or DEFAULT_LOCATION
    loc = LOCATIONS[code]
    multi = "stops" in loc
    out = {"code": code, "label": loc["label"], "region": int(loc["region"]),
           "lat": float(loc["lat"]), "lng": float(loc["lng"]),
           "sections": loc["sections"], "db": loc["db"], "output": loc["output"],
           "radius": float(loc["radius"]), "min_build_area": float(loc["min_build_area"]),
           "max_price": int(loc["max_price"]), "bedrooms": loc["bedrooms"],
           "unknown_area": loc["unknown_area"],
           "stops": [dict(s) for s in loc["stops"]] if multi else None}
    for key, val in (overrides or {}).items():
        if key not in LOCATION_KEYS or val is None:
            continue          # flag not given -> keep the location preset
        if multi and key in ("lat", "lng", "radius"):
            continue          # fixed multi-stop geometry; flag ignored
        if key in ("lat", "lng", "radius", "min_build_area"):
            out[key] = float(val)
        elif key == "max_price":
            out[key] = int(val)
        else:
            out[key] = val
    return out


def parse_scope(spec, default_region=REGION):
    """Parse --sections into [(region, section)] pairs.

    Accepts '26,38,1:6' where bare IDs use default_region (3).
    Backward compatible: '26,39,38' -> [(3,26),(3,39),(3,38)].
    """
    scope = []
    for tok in (spec or "").split(","):
        tok = tok.strip()
        if not tok:
            continue
        if ":" in tok:
            rg, sc = tok.split(":", 1)
            scope.append((int(rg.strip()), int(sc.strip())))
        else:
            scope.append((default_region, int(tok)))
    # dedupe, preserve order
    seen, out = set(), []
    for p in scope:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def scope_str(scope, active_region=REGION):
    """Render [(region, section)] pairs back into a --sections string.

    A bare section id ("26,37,1:6") only means anything next to the active
    region, so the region prefix is dropped for the active location's own
    region only: TPE (region 3) -> "26,37,...,1:6", HSU (region 5) -> "54".
    Every other region keeps its explicit prefix, so mixed scopes such as
    [(3,26),(1,6)] stay unambiguous ("26,1:6").

    active_region defaults to REGION (=3), the pre-locations behaviour, so
    existing single-arg callers (and importers) are unchanged.
    """
    return ",".join(f"{rg}:{sc}" if rg != active_region else str(sc)
                    for rg, sc in scope)


# ---------------- geo ----------------
def haversine_km(lat1, lon1, lat2, lon2):
    R = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))

def nearest_stop(lat, lng, stops):
    """(dist_km, stop) of the nearest stop. Stops is never empty."""
    best = None
    for s in stops:
        d = haversine_km(s["lat"], s["lng"], lat, lng)
        if best is None or d < best[0]:
            best = (d, s)
    return best


def stop_allows(dist, stop):
    """True when a listing at `dist` km from `stop` is in scope.

    A stop radius <= 0 means unlimited (the whole-scope Zhubei stop)."""
    return stop["radius"] <= 0 or dist <= stop["radius"]

def geocode_nominatim(query):
    """Helper: geocode via OSM Nominatim (no key). Returns (lat,lng,display)."""
    url = ("https://nominatim.openstreetmap.org/search?q="
           + urllib.request.quote(query) + "&format=json&limit=1")
    req = urllib.request.Request(url, headers={"User-Agent": "Codetest-591/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode())
    if not data:
        return None
    return float(data[0]["lat"]), float(data[0]["lon"]), data[0]["display_name"]

# ---------------- session / fetch ----------------
def make_session(region=REGION):
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    })
    # urlJumpIp pins the region cookie (avoids IP-based redirect)
    s.cookies.set("urlJumpIp", str(region), domain=".591.com.tw", path="/")
    return s

def is_challenge(status, text):
    if status in (403, 429, 503):
        return True
    return any(m in text for m in CHALLENGE_MARKERS)


# Global Cloudflare/rate-limit cooldown shared by ALL threads (list phase +
# detail workers). When any request gets challenged, every thread pauses
# instead of hammering the block together (thundering herd).
_cf_lock = threading.Lock()
_cf_cooldown_until = 0.0


def _cf_wait_if_cooling():
    with _cf_lock:
        wait = _cf_cooldown_until - time.monotonic()
    if wait > 0:
        print(f"  [cooldown] Cloudflare/rate-limit active, sleeping {wait:.0f}s",
              flush=True)
        time.sleep(wait)


def _cf_report_block(attempt):
    global _cf_cooldown_until
    extra = min(15 * (2 ** (attempt - 1)), 180)  # 15s, 30s, 60s, 120s, 180s…
    with _cf_lock:
        _cf_cooldown_until = max(_cf_cooldown_until, time.monotonic() + extra)


def fetch_with_retry(session, url, headers=None, timeout=25, tries=5, kind="html"):
    """GET with exponential backoff; refreshes 591 session on challenge."""
    last_err = None
    for attempt in range(1, tries + 1):
        _cf_wait_if_cooling()  # respect global cooldown set by any thread
        try:
            r = session.get(url, headers=headers, timeout=timeout)
            body = r.text if kind == "html" else r.text
            if r.status_code == 200 and not is_challenge(r.status_code, body[:8000]):
                return r
            last_err = f"HTTP {r.status_code} (challenge/blocked?)"
            _cf_report_block(attempt)  # pause ALL threads, escalating
            # refresh session cookies + token
            try:
                session.get("https://rent.591.com.tw/list?region=3&kind=1",
                            headers={"User-Agent": UA}, timeout=15)
            except Exception:
                pass
        except Exception as e:  # network error
            last_err = repr(e)
        wait = (2 ** attempt) + random.uniform(0, 1.5)
        print(f"  [retry {attempt}/{tries}] {url[:80]} -> {last_err}; sleep {wait:.1f}s",
              flush=True)
        time.sleep(wait)
    raise RuntimeError(f"FAILED after {tries} tries: {url} ({last_err}). "
                       "If Cloudflare is now challenging, set USE_PLAYWRIGHT=1 "
                       "with playwright installed, or wait and resume (cache kept).")

# ---------------- parallel detail fetching ----------------
_thread_local = threading.local()


def thread_session():
    """One primed requests Session per worker thread (Sessions aren't thread-safe)."""
    s = getattr(_thread_local, "session", None)
    if s is None:
        s = make_session()
        try:
            s.get(f"https://rent.591.com.tw/list?region={REGION}&kind={KIND}",
                  headers={"User-Agent": UA}, timeout=20)
        except Exception:
            pass
        _thread_local.session = s
    return s


def _fetch_one(hid, delay):
    """Worker: fetch one listing's details. Returns (hid, lat, lng, addr, build, err)."""
    try:
        lat, lng, addr, build_area = fetch_detail(thread_session(), hid)
        err = ""
    except Exception as e:  # noqa: BLE001
        lat, lng, addr, build_area, err = None, None, "", "", repr(e)
    time.sleep(delay + random.uniform(0, 1.5))  # per-worker politeness
    return hid, lat, lng, addr, build_area, err


def fetch_list_playwright(url):
    """Optional fallback: real Chromium via Playwright (needs: pip install playwright)."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        pg = b.new_page(user_agent=UA, locale="zh-TW")
        pg.goto(url, wait_until="load", timeout=45000)
        pg.wait_for_timeout(2500)
        html = pg.content()
        b.close()
    return html

# ---------------- parsing ----------------
def parse_list_html(html):
    """Extract basic fields from SSR list HTML (.item-info cards)."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for card in soup.select(".item-info"):
        try:
            a = card.select_one(".item-info-title a")
            title = a.get_text(strip=True) if a else ""
            href = a.get("href", "") if a else ""
            hid_m = re.search(r"/(\d+)", href)
            hid = hid_m.group(1) if hid_m else ""
            txts = [t.get_text(" ", strip=True) for t in card.select(".item-info-txt")]
            # txts[0]: type/layout/area/floor, txts[1]: district-street,
            # txts[2]: MRT, txts[3]: agent/update/views
            kind, layout, area, floor = "", "", "", ""
            if txts:
                parts = [p.strip() for p in txts[0].split() if p.strip()]
                # e.g. ['整層住家','2房1廳','26坪','3F/4F'] (layout may be '2房0廳' etc.)
                if len(parts) >= 1:
                    kind = parts[0]
                if len(parts) >= 2:
                    layout = parts[1]
                if len(parts) >= 3:
                    area = parts[2]
                if len(parts) >= 4:
                    floor = parts[3]
            addr = txts[1] if len(txts) > 1 else ""
            mrt = txts[2] if len(txts) > 2 else ""
            agent, updated = "", ""
            if len(txts) > 3:
                full = txts[3]
                # e.g. "仲介江小姐 19分鐘內更新 昨日8人瀏覽"
                # -> agent="仲介江小姐", updated="19分鐘內更新"
                um = re.search(r"(\S*更新)", full)
                if um:
                    updated = um.group(1).strip()
                    agent = full[:um.start()].strip()
                else:
                    agent = full.strip()
            price = ""
            pe = card.select_one(".item-info-price strong")
            if pe:
                price = pe.get_text(strip=True).replace(",", "")
            out.append(dict(id=hid, title=title, url=href or f"https://rent.591.com.tw/{hid}",
                            kind=kind, layout=layout, area=area, floor=floor,
                            district_street=addr, mrt=mrt, agent=agent,
                            updated=updated, price_raw=price))
        except Exception as e:
            print(f"  [parse-warn] {e}", flush=True)
    return out

def parse_bedrooms(layout):
    """Parse bedroom count from layout: '3房2廳' -> 3; ''/unknown -> None."""
    if not layout:
        return None
    m = re.search(r"(\d+)\s*房", layout)
    return int(m.group(1)) if m else None

def parse_build_area(value_raw):
    """Parse 建物面積 value: '16.50坪' -> 16.5; '見使照'/'' -> raw string as-is."""
    if not value_raw:
        return ""
    m = re.search(r"([\d.]+)", value_raw)
    if m:
        try:
            return round(float(m.group(1)), 2)
        except ValueError:
            pass
    return value_raw.strip()

def fetch_detail(session, hid):
    """BFF detail API -> (lat, lng, full_address, build_area_excl_public).

    build_area is infoData['建物面積'] (alias '不含公設', i.e. main building
    area excluding shared/public facilities), e.g. '16.50坪'. Listings without
    a registered area show '見使照'. Returns (None,None,addr?,build?) on failure.
    """
    token = session.cookies.get_dict().get("T591_TOKEN", "")
    h = {"User-Agent": UA, "Accept": "application/json",
         "Accept-Language": "zh-TW,zh;q=0.9",
         "Referer": f"https://rent.591.com.tw/{hid}",
         "X-Requested-With": "XMLHttpRequest",
         "device": "pc", "deviceid": token}
    r = fetch_with_retry(session, BFF_DETAIL.format(hid=hid), headers=h,
                         kind="json", tries=3)
    try:
        d = r.json()["data"]
    except Exception:
        return None, None, "", ""
    pr = d.get("positionRound", {}) or {}
    addr = pr.get("address", "") or ""
    try:
        lat = float(pr.get("lat")) if pr.get("lat") else None
        lng = float(pr.get("lng")) if pr.get("lng") else None
    except (TypeError, ValueError):
        lat, lng = None, None
    build_raw = ""
    try:
        for item in ((d.get("infoData", {}) or {}).get("data", []) or []):
            if item.get("key") == "buildArea":
                build_raw = (item.get("value", "") or "").strip()
                break
    except (AttributeError, TypeError):
        pass
    return lat, lng, addr, parse_build_area(build_raw)

# ---------------- main ----------------
def scrape_list_pages(session, sections, max_pages=0, delay=2.0, use_playwright=False,
                      list_delay=None):
    """Scrape all list pages for given scope. Returns list of basic dicts (deduped).

    sections accepts [(region, section)] pairs (new) or legacy [section]
    ints (assumed REGION=3). Each pair is fetched with its own region URL
    + urlJumpIp cookie so Taipei (1:6 Wanhua) works alongside New Taipei.
    """
    if list_delay is None:
        list_delay = delay
    # normalize legacy [26, 38] -> [(3, 26), (3, 38)]
    scope = []
    for s in (sections or []):
        if isinstance(s, (list, tuple)):
            scope.append((int(s[0]), int(s[1])))
        else:
            scope.append((REGION, int(s)))
    all_items, seen = [], set()
    for rg, sec in scope:
        try:
            session.cookies.set("urlJumpIp", str(rg), domain=".591.com.tw", path="/")
        except Exception:
            pass
        page = 0
        while True:
            if max_pages and page >= max_pages:
                break
            first_row = page * 30
            url = (f"https://rent.591.com.tw/list?region={rg}"
                   f"&section={sec}&kind={KIND}&firstRow={first_row}")
            print(f"[list] region={rg} section={sec} page={page+1} firstRow={first_row}", flush=True)
            if use_playwright:
                html = fetch_list_playwright(url)
            else:
                r = fetch_with_retry(session, url)
                html = r.text
            items = parse_list_html(html)
            print(f"  -> {len(items)} cards", flush=True)
            if not items:
                break
            new = 0
            for it in items:
                if it["id"] and it["id"] not in seen:
                    seen.add(it["id"])
                    it["section"] = sec
                    it["region"] = rg
                    all_items.append(it)
                    new += 1
            # last page if fewer than 30 cards
            if len(items) < 30:
                break
            page += 1
            time.sleep(list_delay + random.uniform(0, 1.0))
    return all_items

def progress(done, total, phase):
    """Machine-readable progress for the runner app (also human-readable)."""
    print(f"PROGRESS {done} {total} {phase}", flush=True)


def format_scan_line(started, finished, mode, listed, new, changed,
                     removed, matched, csv):
    """One fixed-width-ish line for the append-only scan log."""
    return (f"{started} -> {finished} | mode={mode} | listed={listed} "
            f"new={new} changed={changed} removed={removed} matched={matched} "
            f"| csv={csv}")


SCAN_LOG_HEADER = "# started -> finished | mode | listed new changed removed matched | csv"


def backfill_scan_log(db, log_path):
    """Create the scan log from prior rows in the scans table (once).

    Called BEFORE record_scan so the current run is not duplicated; the
    current run is appended separately afterwards. Pre-log scans have no
    recorded CSV name, shown as '-'. Safe to call when the file exists
    (no-op)."""
    if os.path.exists(log_path):
        return 0
    try:
        old = db.conn.execute(
            "SELECT started, finished, mode, listed, new, changed, removed,"
            " matched FROM scans ORDER BY scan_id").fetchall()
    except Exception:
        old = []
    with open(log_path, "w", encoding="utf-8") as f:
        f.write(SCAN_LOG_HEADER + "\n")
        for s in old:
            f.write(format_scan_line(s[0], s[1], s[2], s[3], s[4], s[5], s[6],
                                     s[7], "-") + "\n")
    return len(old)


def append_scan_log(log_path, started, finished, mode, listed, new, changed,
                    removed, matched, csv):
    """Append one run to the static scan log (created with header if missing)."""
    if not os.path.exists(log_path):
        with open(log_path, "w", encoding="utf-8") as f:
            f.write(SCAN_LOG_HEADER + "\n")
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(format_scan_line(started, finished, mode, listed, new,
                                 changed, removed, matched, csv) + "\n")


def include_unknown_area(args):
    """Location policy: keep listings with BOTH areas unlisted (HSU).

    Callers without the setting (older tests) get the legacy exclude
    behaviour, so TPE history is unchanged.
    """
    return getattr(args, "unknown_area", "exclude") == "include"


def area_ok(item, build_area, min_ping, include_unknown=False):
    """Both-areas rule for --min-build-area.

    - Either area known at/below min -> False (exclude).
    - Both unknown -> include_unknown (exclude by default; locations such
      as HSU keep unlisted areas).
    - At least one known above min (other unknown or also above) -> True.
    - min_ping <= 0 disables the filter -> True.
    """
    if min_ping <= 0:
        return True
    build_ping = build_area if isinstance(build_area, (int, float)) else None
    card_ping = parse_build_area(item.get("area") or "")
    if not isinstance(card_ping, (int, float)):
        card_ping = None
    if ((build_ping is not None and not (build_ping > min_ping))
            or (card_ping is not None and not (card_ping > min_ping))):
        return False
    if build_ping is None and card_ping is None:
        return include_unknown
    return True


def passes_filters(item, build_area, dist, args, allowed_beds):
    """All user filters: radius, price, bedrooms, min area.

    Radius 0 means unlimited (whole-scope locations such as HSU). The
    unknown-area policy comes from the active location (`unknown_area`
    include/exclude); callers without it (older tests) get the legacy
    exclude behaviour.

    Area rule: exclude when either the list-card area or the BFF build area
    (infoData['建物面積'], excl. public facilities) is known at/below the
    minimum. Both-unknown keeps or drops per the location policy. Keep when
    at least one is known above the minimum."""
    if dist is None or (args.radius > 0 and dist > args.radius):
        return False
    if args.max_price > 0:
        try:
            p = int(item.get("price_raw") or "")
        except (ValueError, TypeError):
            return False
        if p >= args.max_price:
            return False
    if allowed_beds and (item.get("bedrooms") not in allowed_beds):
        return False
    if args.min_build_area > 0:
        if not area_ok(item, build_area, args.min_build_area,
                       include_unknown_area(args)):
            return False
    return True


def dated_diff_output(base_output, now=None):
    """Return a dated diff CSV path: <stem>_MM_DD_XX.csv (no year).

    MM_DD is the zero-padded local date; XX starts at 01 and is one more
    than the highest existing XX for today in the output directory
    (max+1, never gap-fills). Directory of base_output is preserved and
    only the basename is rewritten (_MM_DD_XX inserted before .csv).
    """
    today = now or datetime.now()
    mm_dd = f"{today:%m_%d}"
    directory = os.path.dirname(base_output) or "."
    if directory and directory != ".":
        os.makedirs(directory, exist_ok=True)
    basename = os.path.basename(base_output)
    if basename.lower().endswith(".csv"):
        stem = basename[:-4]
    else:
        stem = basename
    if not stem:
        stem = "results_diff"
    prefix = f"{stem}_{mm_dd}_"
    best = 0
    try:
        names = os.listdir(directory)
    except OSError:
        names = []
    pat = re.compile(r"^" + re.escape(prefix) + r"(\d{2,})\.csv$")
    for name in names:
        m = pat.match(name)
        if m:
            try:
                n = int(m.group(1))
            except ValueError:
                continue
            if n > best:
                best = n
    dated = f"{prefix}{best + 1:02d}.csv"
    if os.path.dirname(base_output):
        return os.path.join(os.path.dirname(base_output), dated)
    return dated


# ---------------- CSV output ----------------
# `location` sits immediately after `distance_km` so a reader can tell which
# search center a row came from without knowing which file it came from.
CSV_COLUMNS = ["distance_km", "location", "title", "price_ntd", "layout",
               "bedrooms", "area", "build_area_excl_public_ping", "floor",
               "address_detail", "district_street", "mrt", "agent", "updated",
               "url", "lat", "lng", "id"]
NO_GEO_DIST = 9999        # sentinel distance for a listing whose coords failed


def csv_row(d, it, lat, lng, addr, build_area, location):
    """Build one CSV record from a matched row (d, item, lat, lng, addr, area).

    `location` is the active 3-letter code and is written on every row,
    including the no-geo sentinel rows whose distance_km is left empty.
    """
    try:
        price = int(it["price_raw"]) if it["price_raw"] else ""
    except ValueError:
        price = it["price_raw"]
    return {
        "distance_km": round(d, 3) if d != NO_GEO_DIST else "",
        "location": location,
        "title": it["title"], "price_ntd": price,
        "layout": it["layout"], "bedrooms": it.get("bedrooms") or "",
        "area": it["area"],
        "build_area_excl_public_ping": build_area, "floor": it["floor"],
        "address_detail": addr, "district_street": it["district_street"],
        "mrt": it["mrt"], "agent": it["agent"], "updated": it["updated"],
        "url": it["url"], "lat": lat or "", "lng": lng or "", "id": it["id"],
    }


def write_csv(path, rows, location):
    """Write matched rows (sorted nearest-first by the caller) to `path`.

    Same contract as before: utf-8-sig, header always written, parent dir
    created, `location` stamped on every row after distance_km. Returns the
    number of data rows written.
    """
    out_dir = os.path.dirname(path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        w.writeheader()
        for d, it, lat, lng, addr, build_area in rows:
            w.writerow(csv_row(d, it, lat, lng, addr, build_area, location))
    return len(rows)


DUP_PROXIMITY_KM = 0.50  # same unit re-posted lands within this (observed re-pins: 271-504m)
DUP_MARKER = "(*DUPLICATE*)"  # prefixed to the title of flagged rows (once)


def _norm_dup_price(value):
    try:
        return int(str(value or "").strip())
    except (ValueError, TypeError):
        return None


def dup_base_key(it, addr):
    """Non-geo duplicate identity: (floor, layout, price, street address).

    Returns None when any part is missing (empty floor/layout, missing
    price, empty address) so incomplete rows are never merged — this
    excludes the legacy null-card rows. Shared by the CSV candidates and
    the DB-side pool below so both sides normalize identically.
    """
    floor = (it.get("floor") or "").strip()
    layout = (it.get("layout") or "").strip().replace(" ", "")
    if not floor or not layout:
        return None
    price = _norm_dup_price(it.get("price_raw"))
    if price is None:
        return None
    street = (addr or "").strip()
    if not street:
        return None
    return (floor, layout, price, street)


def db_dup_pool(db):
    """Active DB rows bucketed by base key: {key: [(id, lat, lng)]}.

    Only `removed=0` rows pool: a genuinely relisted unit (old row flagged
    removed) still surfaces once. Incomplete rows (missing geo/fields) are
    skipped and can neither suppress nor be suppressed.
    """
    pool = {}
    for r in db.conn.execute(
            "SELECT id, floor, layout, price_raw, address_detail, lat, lng"
            " FROM listings WHERE removed=0"):
        floor = (r["floor"] or "").strip()
        layout = (r["layout"] or "").strip().replace(" ", "")
        price = _norm_dup_price(r["price_raw"])
        street = (r["address_detail"] or "").strip()
        if not floor or not layout or price is None or not street:
            continue
        if r["lat"] is None or r["lng"] is None:
            continue
        pool.setdefault((floor, layout, price, street), []).append(
            (r["id"], r["lat"], r["lng"]))
    return pool


def filter_duplicates(rows, db):
    """Flag duplicates against the whole tracker DB, keeping every row.

    A candidate is a duplicate when the DB holds ANOTHER id with the same
    base key (floor, layout, price, street) within DUP_PROXIMITY_KM. Exact
    coords are NOT required: 591's `positionRound` is an agent-placed/rounded
    pin, so the same unit re-posted (new 591 id) can land hundreds of meters
    away. This covers re-posts of units stored from prior scans AND
    co-occurring rows from this run (already upserted before this step, so
    one pass handles both). The candidate's own row is skipped by id.

    Flagged rows are kept in place (distance order untouched) with
    DUP_MARKER prefixed to a COPY of their title — the DB was already
    written, so stored titles never see the marker and it can't double-apply.

    Runs AFTER the DB upserts, so the DB stays complete (dupes keep
    last_seen fresh for future diff scans); only the CSV titles change.
    Returns (rows_with_flags, flagged_count, group_count).
    """
    pool = db_dup_pool(db)
    out = []
    flagged = 0
    dup_keys = set()
    for r in rows:
        d, it, lat, lng, addr, build_area = r
        key = dup_base_key(it, addr)
        dupe = False
        if key is not None and lat is not None and lng is not None:
            my_id = it.get("id")
            for oid, olat, olng in pool.get(key, ()):
                if oid == my_id:
                    continue
                if haversine_km(lat, lng, olat, olng) <= DUP_PROXIMITY_KM:
                    dupe = True
                    break
        if dupe:
            flagged += 1
            dup_keys.add(key)
            title = it.get("title") or ""
            if not title.startswith(DUP_MARKER):
                title = f"{DUP_MARKER} {title}" if title else DUP_MARKER
            it = dict(it, title=title)
        out.append((d, it, lat, lng, addr, build_area))
    return out, flagged, len(dup_keys)


def main():
    ap = argparse.ArgumentParser(description="591 scraper: 整層住家 within radius of target")
    ap.add_argument("--location", choices=sorted(LOCATIONS), default=DEFAULT_LOCATION,
                    help="search profile; supplies the defaults for "
                         "--sections/--lat/--lng/--db/-o/--radius/--min-build-area/--max-price/--bedrooms/--unknown-area (each still overrides "
                         "it per run) and stamps the CSV `location` column. "
                         "TPE = Banqiao 民生路一段 (default: sections "
                         + DEFAULT_SECTIONS_STR + ", center 25.012,121.4767, "
                         "db listings.db, Output/results_2_5km.csv) | "
                         "HSU = ZHU multi-stop (Zhubei 5:54 unlimited + Neihu 1:10 4km + "
                         "Xindian 3:34 2km + Danshui 3:50 2km + Bali 3:49 2.5km, one DB, "
                         "db listings_hsu.db, Output/results_hsu.csv)")
    ap.add_argument("--sections", default=None,
                    help=("comma-separated 591 sections; bare IDs use the "
                          "location's region (3 for TPE, 5 for HSU), use R:S "
                          "for other regions. Default from --location: "
                          + " / ".join(f"{c}={l['sections']}"
                                       for c, l in sorted(LOCATIONS.items()))))
    ap.add_argument("--radius", type=float, default=None,
                     help="km from the location center (default from --location: "
                          + " / ".join(f"{c}={l['radius']}" for c, l in sorted(LOCATIONS.items()))
                          + "; 0=no limit)")
    ap.add_argument("--lat", type=float, default=None,
                    help="center latitude (default from --location: "
                         + " / ".join(f"{c}={l['lat']}" for c, l in sorted(LOCATIONS.items())) + ")")
    ap.add_argument("--lng", type=float, default=None,
                    help="center longitude (default from --location: "
                         + " / ".join(f"{c}={l['lng']}" for c, l in sorted(LOCATIONS.items())) + ")")
    ap.add_argument("--max-pages", type=int, default=0, help="per-section page cap (0=all)")
    ap.add_argument("--limit", type=int, default=0, help="cap detail-enrichment count (0=all, for testing)")
    ap.add_argument("--delay", type=float, default=2.0, help="base delay seconds")
    ap.add_argument("-o", "--output", default=None,
                    help="output CSV path (default from --location: "
                         + " / ".join(f"{c}={l['output']}" for c, l in sorted(LOCATIONS.items())) + ")")
    ap.add_argument("--keep-no-geo", action="store_true",
                    help="also keep listings whose coords failed (distance empty)")
    ap.add_argument("--geocode", default="", help="optional: re-geocode this address via OSM and use it as center")
    ap.add_argument("--min-build-area", type=float, default=None,
                     help="min area in ping over list-card area + 建物面積(不含公設): "
                          "either known-under excludes, both-unknown follows "
                          "the location policy (default from --location: "
                          + " / ".join(f"{c}={l['min_build_area']}/{l['unknown_area']}"
                                        for c, l in sorted(LOCATIONS.items()))
                          + "; 0=no limit)")
    ap.add_argument("--max-price", type=int, default=None,
                     help="max monthly rent NTD (exclusive; default from --location: "
                          + " / ".join(f"{c}={l['max_price']}" for c, l in sorted(LOCATIONS.items()))
                          + "; 0=no limit)")
    ap.add_argument("--bedrooms", default=None,
                     help="allowed bedroom counts, comma-separated; ''=all "
                          "(default from --location: "
                          + " / ".join(f"{c}={l['bedrooms']}" for c, l in sorted(LOCATIONS.items())) + ")")
    ap.add_argument("--unknown-area", choices=["include", "exclude"], default=None,
                     help="keep listings with BOTH areas unlisted (default from --location: "
                          + " / ".join(f"{c}={l['unknown_area']}" for c, l in sorted(LOCATIONS.items())) + ")")
    ap.add_argument("--db", default=None,
                    help="SQLite tracker DB path (default from --location: "
                         + " / ".join(f"{c}={l['db']}" for c, l in sorted(LOCATIONS.items()))
                         + "; one DB per location keeps --mode full clears apart)")
    ap.add_argument("--scan-log", default="scan_log.txt",
                    help="static append-only scan log: date/time, mode, results; "
                         "one line appended per run (default scan_log.txt)")
    ap.add_argument("--mode", choices=["full", "diff"], default="full",
                    help="full: clear this location's DB and rescan everything, "
                         "CSV=all matched; diff: only fetch details for new/changed, "
                         "CSV=new IDs from this run only (default full)")
    ap.add_argument("--workers", type=int, default=3,
                    help="parallel detail-fetch workers; 1=serial polite, 3-4 recommended (default 3)")
    ap.add_argument("--list-delay", type=float, default=0.8,
                    help="delay between cheap list-page fetches in seconds (default 0.8)")
    ap.add_argument("--trust-cache", action=argparse.BooleanOptionalAction, default=True,
                    help="adopt legacy-cached coords without re-verifying (default on); "
                         "use --no-trust-cache to force one verification pass")
    args = ap.parse_args()
    # Raw geo/radius flags, snapshotted before --location fills them in, so
    # multi-stop locations can report when explicit flags are ignored.
    cli_geo = {"lat": args.lat, "lng": args.lng, "radius": args.radius,
               "geocode": args.geocode}

    # --location supplies the defaults; an explicitly-passed flag wins.
    loc = location_defaults(args.location,
                            {"lat": args.lat, "lng": args.lng,
                             "sections": args.sections, "db": args.db,
                             "output": args.output, "radius": args.radius,
                             "min_build_area": args.min_build_area,
                             "max_price": args.max_price,
                             "bedrooms": args.bedrooms,
                             "unknown_area": args.unknown_area})
    args.lat, args.lng = loc["lat"], loc["lng"]
    args.sections, args.db, args.output = loc["sections"], loc["db"], loc["output"]
    args.radius, args.min_build_area = loc["radius"], loc["min_build_area"]
    args.max_price, args.bedrooms = loc["max_price"], loc["bedrooms"]
    args.unknown_area = loc["unknown_area"]

    if args.mode == "diff":
        args.output = dated_diff_output(args.output)

    clat, clng = args.lat, args.lng
    if args.geocode:
        print(f"[geo] geocoding {args.geocode} ...")
        g = geocode_nominatim(args.geocode)
        if g:
            clat, clng = g[0], g[1]
            print(f"[geo] -> {clat},{clng} {g[2][:80]}")
        else:
            print("[geo] no result, using defaults")

    # bare section IDs fall back to the location's own region (3 TPE, 5 HSU)
    scope = parse_scope(args.sections, default_region=loc["region"])
    if loc.get("stops"):
        # Fixed multi-stop geometry: per-stop radii rule; the top-level
        # --lat/--lng/--radius/--geocode are ignored for this location.
        stops = [dict(s) for s in loc["stops"]]
        if (cli_geo["radius"] is not None or cli_geo["lat"] is not None
                or cli_geo["geocode"]):
            print("[loc] multi-stop HSU: fixed stop geometry wins; "
                  "--radius/--lat/--lng/--geocode ignored", flush=True)
    else:
        stops = [{"name": loc["code"], "lat": clat, "lng": clng,
                  "radius": args.radius}]
    print(f"Location: {loc['code']} ({loc['label']})")
    if len(stops) > 1:
        print("Stops: " + " / ".join(
            f"{s['name']} {s['lat']},{s['lng']} "
            f"r={'unlimited' if s['radius'] <= 0 else str(s['radius']) + 'km'}"
            for s in stops))
    else:
        print(f"Center: {clat},{clng} ({loc['label']})  radius={args.radius}km")
    # scope is printed in the active location's own notation: bare ids for its
    # region, explicit "R:S" for every other region in the scope.
    print(f"Scope: kind={KIND}(整層住家) scope={scope_str(scope, loc['region'])} regions={[r for r, _ in scope]}")
    print(f"Tracker: db={args.db} output={args.output}")

    use_pw = os.environ.get("USE_PLAYWRIGHT", "") == "1"
    session = make_session(scope[0][0] if scope else REGION)
    # prime cookies + T591_TOKEN
    try:
        fetch_with_retry(session, f"https://rent.591.com.tw/list?region={scope[0][0] if scope else REGION}&kind={KIND}")
        print(f"[init] cookies: {sorted(session.cookies.get_dict().keys())}")
    except Exception as e:
        print(f"[init-warn] {e}")

    items = scrape_list_pages(session, scope, args.max_pages, args.delay, use_pw,
                              args.list_delay)
    print(f"[list] total unique: {len(items)}")
    if args.limit:
        items = items[:args.limit]
        print(f"[list] limited to {len(items)} for testing")

    # ---- tracker DB ----
    now = datetime.now()
    now_s = f"{now:%Y-%m-%d %H:%M:%S}"
    scan_started = now_s
    db = TrackerDB(args.db)
    if args.mode == "full":
        db.clear()
        print(f"[db] cleared: fresh full scan ({args.db}, {loc['code']} only)", flush=True)
    if (db.count() == 0 and os.path.exists(CACHE_FILE)
            and loc["code"] == DEFAULT_LOCATION):
        # The legacy JSON cache holds pre-location Banqiao (TPE) coords only.
        # Importing it into another location's DB would mix centers in, so it
        # is imported for its own location only.
        try:
            n_imp = db.import_cache(json.load(open(CACHE_FILE, encoding="utf-8")))
            if n_imp:
                print(f"[db] imported {n_imp} legacy cache entries", flush=True)
        except Exception as e:
            print(f"[db-import-warn] {e}", flush=True)
    print(f"[db] {args.db}: {db.count()} tracked listings", flush=True)
    if args.mode == "diff" and db.count() == 0:
        print("[db] empty DB: diff scan will treat everything as new", flush=True)

    # all ids seen on list pages (for removed-detection), before cheap filters
    all_seen_ids = {it["id"] for it in items if it.get("id")}

    rows, no_geo, n_area = [], 0, 0
    n_new = n_changed = n_same = n_fetched = 0
    # ---- cheap filters on list-card data (saves slow detail API calls) ----
    allowed_beds = set()
    if args.bedrooms.strip():
        allowed_beds = {int(x) for x in args.bedrooms.split(",") if x.strip()}
    kept, n_price, n_bed, n_area_card = [], 0, 0, 0
    for it in items:
        it["bedrooms"] = parse_bedrooms(it.get("layout", ""))
        if args.max_price > 0:
            try:
                p = int(it.get("price_raw") or "")
            except (ValueError, TypeError):
                p = None
            if p is None or p >= args.max_price:
                n_price += 1
                continue
        if allowed_beds and (it["bedrooms"] is None or it["bedrooms"] not in allowed_beds):
            n_bed += 1
            continue
        if args.min_build_area > 0:
            # cheap pre-filter on list-card area (total ping): known-under can
            # never pass the final both-areas rule, so skip the detail call.
            area_ping = parse_build_area(it.get("area") or "")
            if isinstance(area_ping, (int, float)) and not (area_ping > args.min_build_area):
                n_area_card += 1
                n_area += 1
                continue
        kept.append(it)
    print(f"[filter] price<{args.max_price}: dropped {n_price}; "
          f"bedrooms{sorted(allowed_beds) or 'any'}: dropped {n_bed}; "
          f"card-area<={args.min_build_area}: dropped {n_area_card}; "
          f"kept {len(kept)}/{len(items)} for detail fetch")
    items = kept
    n_adopted = 0

    # ---- phase 1 (no I/O): reuse unchanged rows, adopt trusted cache rows ----
    pending = []  # items needing a detail API call
    # DB writes are deferred, not skipped: one commit per row costs an
    # fsync (~28ms here) and a 3.2k-row diff scan does ~3.2k of them.
    # The rows are collected and written with the chunked bulk methods
    # (one commit per WRITE_CHUNK rows) once the loop ends — every
    # counter, the CSV row collection and passes_filters() below behave
    # exactly as before, only the commit moved.
    touch_rows = []   # (hid, dist) for unchanged rows
    adopt_entries = []  # legacy cache rows to adopt
    for it in items:
        hid = it["id"]
        ch = card_hash(it)
        it["_chash"] = ch
        row = db.get(hid)
        if row is None:
            pending.append(it)
            continue
        if (args.mode == "diff" and row.get("card_hash") == ch
                and row.get("lat") is not None and row.get("lng") is not None):
            lat, lng = row["lat"], row["lng"]
            addr = row["address_detail"] or ""
            build_area = (row["build_area"] if row["build_area"] is not None
                          else (row["build_area_raw"] or ""))
            d, _stop = nearest_stop(lat, lng, stops)
            touch_rows.append((hid, d))
            n_same += 1
            # diff mode: diff.csv lists new IDs only, so reused rows update
            # last_seen but never enter the output.
            if args.mode == "full" and stop_allows(d, _stop) and passes_filters(it, build_area, d, args, allowed_beds):
                rows.append((d, it, lat, lng, addr, build_area))
            elif (args.min_build_area > 0 and isinstance(build_area, (int, float))
                    and (args.radius <= 0 or d <= args.radius)):
                n_area += 1
        elif (args.mode == "diff" and args.trust_cache and row.get("card_hash") is None
                and row.get("lat") is not None and row.get("lng") is not None):
            # legacy cache row: fresh cards + cached coords, zero API calls
            lat, lng = row["lat"], row["lng"]
            addr = row["address_detail"] or ""
            build_area = (row["build_area"] if row["build_area"] is not None
                          else (row["build_area_raw"] or ""))
            d, _stop = nearest_stop(lat, lng, stops)
            adopt_entries.append((it, lat, lng, addr, build_area, d, ch, now_s))
            n_adopted += 1
            # diff mode: adopted legacy rows are baselined here, not new arrivals.
            if args.mode == "full" and stop_allows(d, _stop) and passes_filters(it, build_area, d, args, allowed_beds):
                rows.append((d, it, lat, lng, addr, build_area))
            elif (args.min_build_area > 0 and isinstance(build_area, (int, float))
                    and (args.radius <= 0 or d <= args.radius)):
                n_area += 1
        else:
            pending.append(it)
    if touch_rows:
        db.touch_seen_many(touch_rows, now_s, chunk=WRITE_CHUNK)
    if adopt_entries:
        db.adopt_many(adopt_entries, chunk=WRITE_CHUNK)
    done_n = len(items) - len(pending)
    progress(done_n, len(items), "detail")
    if args.mode == "diff":
        print(f"[diff] reuse: {n_same} unchanged + {n_adopted} trusted-cache, "
              f"{len(pending)} need detail fetch (workers={args.workers})", flush=True)

    # ---- phase 2: parallel detail fetch for new/changed listings ----
    # Buffer up to WRITE_CHUNK fetched listings, then write them with one
    # upsert_many commit and run the per-row post-write logic on the
    # statuses it returns. Only the commit moved: n_new/n_changed/n_same,
    # no_geo, the diff-CSV gate, the NO_GEO_DIST rows, the radius and
    # area_ok checks are the same code on the same values, and rows are
    # still appended in fetch-completion order.
    detail_buf = []  # (it, chash, lat, lng, addr, build_area) awaiting the write

    def _flush_details():
        """Upsert one buffered chunk (a single commit), then apply the
        per-row logic to each status. Distance is computed here, before
        the radius test, exactly as the per-row path did."""
        nonlocal n_new, n_changed, n_same, n_fetched, no_geo, n_area
        if not detail_buf:
            return
        buf = list(detail_buf)
        detail_buf[:] = []          # same list object, now empty for the next chunk
        ds = [(nearest_stop(lat, lng, stops)
               if lat is not None and lng is not None else (None, None))
              for (_it, _ch, lat, lng, _addr, _ba) in buf]
        statuses = db.upsert_many(
            [(it, lat, lng, addr, build_area, dd[0], ch, now_s)
             for (it, ch, lat, lng, addr, build_area), dd in zip(buf, ds)],
            chunk=WRITE_CHUNK)
        for ((it, _ch, lat, lng, addr, build_area), (d, _stop)), status in zip(zip(buf, ds), statuses):
            n_fetched += 1
            if status == "new":
                n_new += 1
            elif status == "changed":
                n_changed += 1
            else:
                n_same += 1
            # diff.csv = new IDs from THIS run only (user requirement).
            # Changed/same rows still update the DB, they just don't enter the CSV.
            output = (args.mode == "full" or status == "new")
            if lat is None or lng is None:
                no_geo += 1
                if args.keep_no_geo and output:
                    rows.append((NO_GEO_DIST, it, None, None, addr, build_area))
                continue
            # Per-stop radii via the stop gate, plus the location's
            # unknown-area policy; price/bedrooms were already enforced
            # cheaply above, so only radius/build-area can newly fail here.
            # Radius misses stay uncounted.
            if (_stop is not None and stop_allows(d, _stop) and output
                    and passes_filters(it, build_area, d, args, allowed_beds)):
                rows.append((d, it, lat, lng, addr, build_area))
            elif (_stop is not None and stop_allows(d, _stop)
                    and args.min_build_area > 0
                    and not area_ok(it, build_area, args.min_build_area,
                                    include_unknown_area(args))):
                n_area += 1

    def _handle_fetched(it, ch, lat, lng, addr, build_area, err):
        hid = it["id"]
        if err:
            print(f"  [detail-err] {hid} {err}", flush=True)
        # A failed fetch is still written (lat/lng None, empty addr/area)
        # — pre-existing behavior, deliberately preserved here.
        detail_buf.append((it, ch, lat, lng, addr, build_area))
        if len(detail_buf) >= WRITE_CHUNK:
            _flush_details()

    if pending:
        print(f"[detail] fetching {len(pending)} listings with {args.workers} workers…",
              flush=True)
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            futs = {ex.submit(_fetch_one, it["id"], args.delay): it for it in pending}
            for f in as_completed(futs):
                it = futs[f]
                hid, lat, lng, addr, build_area, err = f.result()
                _handle_fetched(it, it["_chash"], lat, lng, addr, build_area, err)
                done_n += 1
                progress(done_n, len(items), "detail")
                if done_n % 25 == 0 or done_n == len(items):
                    print(f"[detail] {done_n}/{len(items)}", flush=True)
    _flush_details()   # last partial chunk, before the reads below
    if args.limit or args.max_pages:
        # partial/test scan: cannot tell what truly vanished, so don't flag removed
        n_removed = 0
        print("[diff] partial scan (--limit/--max-pages): removed-detection skipped", flush=True)
    else:
        n_removed = db.mark_removed_not_seen(all_seen_ids, scope)
    finished_s = f"{datetime.now():%Y-%m-%d %H:%M:%S}"

    rows.sort(key=lambda r: r[0])
    radius_txt = ("per-stop" if len(stops) > 1 else f"{args.radius}km")
    print(f"[done] within {radius_txt}: {len(rows)} / {len(items)} "
          f"(no-geo: {no_geo}, area<={args.min_build_area}: {n_area})")
    print(f"[diff] new={n_new} changed={n_changed} unchanged={n_same} "
          f"adopted={n_adopted} detail-calls={n_fetched} removed={n_removed}", flush=True)

    # Duplicates check (diff scans only — full scans wipe the DB clean).
    # Runs AFTER the DB upserts above so dupes stay logged (fresh last_seen,
    # excluded from future diff "new"). Matches are flagged with
    # (*DUPLICATE*) at the front of the title instead of removed; distance
    # order is untouched.
    n_dup = 0
    if args.mode == "diff" and rows:
        rows, n_dup, n_dup_groups = filter_duplicates(rows, db)
        print(f"[dup] duplicates flagged={n_dup} groups={n_dup_groups}", flush=True)

    write_csv(args.output, rows, loc["code"])
    print(f"[saved] {args.output} ({len(rows)} rows) at {datetime.now():%Y-%m-%d %H:%M}")
    n_backfilled = backfill_scan_log(db, args.scan_log)
    if n_backfilled:
        print(f"[scan-log] backfilled {n_backfilled} prior scans into {args.scan_log}",
              flush=True)
    db.record_scan(args.mode, scan_started, finished_s, len(all_seen_ids),
                   n_new, n_changed, n_removed, len(rows), location=loc["code"])
    append_scan_log(args.scan_log, scan_started, finished_s, args.mode,
                    len(all_seen_ids), n_new, n_changed, n_removed, len(rows),
                    os.path.basename(args.output))
    print(f"[scan-log] appended to {args.scan_log}", flush=True)
    print(f"RESULT matched={len(rows)} new={n_new} changed={n_changed} "
          f"same={n_same} adopted={n_adopted} removed={n_removed} dup={n_dup} csv={args.output}",
          flush=True)
    db.close()

if __name__ == "__main__":
    main()
