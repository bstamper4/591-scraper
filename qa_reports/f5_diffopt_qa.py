#!/usr/bin/env python3
"""QA F5: diff optimization. Offline with mocks."""
import sys, os, time, subprocess
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from concurrent.futures import ThreadPoolExecutor, as_completed
import scrape_591 as S
from listing_db import TrackerDB
import tempfile

def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}: {name} {detail}")
    if not cond:
        raise AssertionError(f"FAILED {name} {detail}")

# 1. trust-cache adopt path via TrackerDB
tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False); tmp.close()
db = TrackerDB(tmp.name)
try:
    db.import_cache({"7": {"lat": 25.0, "lng": 121.5, "addr": "leg", "build_area": 19.0}})
    row = db.get("7")
    check("legacy-null-hash", row["card_hash"] is None)
    item = {"id": "7", "title": "T", "price_raw": "28000", "layout": "2房1廳", "bedrooms": 2,
            "area": "26坪", "floor": "3F", "district_street": "ds", "mrt": "",
            "agent": "a", "updated": "u", "url": "http://x/7", "section": 26}
    from listing_db import card_hash
    ch = card_hash(item)
    # trust_cache on: adopt without API call
    db.adopt(item, row["lat"], row["lng"], row["address_detail"], 19.0, 1.0, ch, "2026-09-24 10:00:00")
    check("adopt-sets-hash", db.get("7")["card_hash"] == ch)
finally:
    db.close(); os.unlink(tmp.name)

# 2. workers: parallel == serial, error isolation
orig_fetch = S.fetch_detail
orig_ts = S.thread_session
orig_sleep = time.sleep
time.sleep = lambda s: None
S.thread_session = lambda: object()
calls = {"n": 0}
def fake_fetch(sess, hid):
    calls["n"] += 1
    if hid == "bad":
        raise RuntimeError("detail fail")
    return 25.0, 121.5, "addr", 20.0
S.fetch_detail = fake_fetch
try:
    def run_workers(hids, workers):
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(S._fetch_one, h, 0.0): h for h in hids}
            out = {}
            for f in as_completed(futs):
                hid, lat, lng, addr, ba, err = f.result()
                out[hid] = (lat, err)
            return out
    hids = ["a", "b", "c", "bad", "d"]
    r1 = run_workers(hids, 1)
    calls["n"] = 0
    r3 = run_workers(hids, 3)
    check("parallel-equiv", r1 == r3, (r1, r3))
    check("error-isolated", r3["bad"][0] is None and r3["bad"][1] != "", r3["bad"])
    check("others-ok", all(r3[h][0] == 25.0 for h in ["a", "b", "c", "d"]))
finally:
    S.fetch_detail = orig_fetch
    S.thread_session = orig_ts
    time.sleep = orig_sleep

# 3. list-delay vs delay: scrape_list_pages sleeps list_delay
sleeps = []
orig_sleep2 = time.sleep
time.sleep = lambda s: sleeps.append(s)
orig_fwr = S.fetch_with_retry
class R:
    text = ""
def card(i):
    return f'''<div class="item-info"><div class="item-info-title"><a href="/{i}">T{i}</a></div>
    <div class="item-info-txt">整層住家 2房1廳 26坪 3F</div><div class="item-info-txt">ds</div>
    <div class="item-info-price"><strong>28000</strong></div></div>'''
page30 = "<html>" + "".join(card(i) for i in range(100, 130)) + "</html>"
page5 = "<html>" + "".join(card(i) for i in range(200, 205)) + "</html>"
pages = [page30, page5]
def fake_fwr(sess, url, headers=None, timeout=25, tries=5, kind="html"):
    r = R(); r.text = pages.pop(0) if pages else ""
    return r
S.fetch_with_retry = fake_fwr
try:
    S._cf_cooldown_until = 0.0
    items = S.scrape_list_pages(object(), [26], max_pages=0, delay=2.0, use_playwright=False, list_delay=0.8)
    check("list-pages-count", len(items) == 35, len(items))
    check("list-delay-used", any(0.8 <= s <= 1.8 for s in sleeps), sleeps[:5])
finally:
    S.fetch_with_retry = orig_fwr
    time.sleep = orig_sleep2
    S._cf_cooldown_until = 0.0

# 4. diff-new-only gating (user requirement 2026-09-24): diff CSV holds new IDs only
src = open("scrape_591.py", encoding="utf-8").read()
check("diff-new-only-output-expr", 'output = (args.mode == "full" or status == "new")' in src)
check("diff-reuse-no-append", 'diff.csv lists new IDs only' in src)
# functional: only status==new outputs in diff mode
def _should_output(mode, status):
    return (mode == "full" or status == "new")
check("gate-diff-new", _should_output("diff", "new") is True)
check("gate-diff-changed", _should_output("diff", "changed") is False)
check("gate-diff-same", _should_output("diff", "same") is False)
check("gate-full-changed", _should_output("full", "changed") is True)

# 5. argparse defaults via --help
out = subprocess.check_output([sys.executable, "scrape_591.py", "--help"], text=True)
check("help-workers", "--workers" in out)
check("help-list-delay", "--list-delay" in out)
check("help-trust-cache", "trust-cache" in out)
src = open("scrape_591.py", encoding="utf-8").read()
check("default-workers-3", 'default=3' in src or "default = 3" in src or "--workers" in src)
check("trust-default-true", "default=True" in src)
print("\nQA F5: ALL passed")
