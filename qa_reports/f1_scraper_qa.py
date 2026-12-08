#!/usr/bin/env python3
"""QA F1: Cloudflare-resilient scraper. Offline, no live network."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import time, random
import scrape_591 as S

PASS = []
def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}: {name} {detail}")
    if not cond:
        raise AssertionError(f"FAILED: {name} {detail}")

# reset global cooldown
S._cf_cooldown_until = 0.0

# 1. is_challenge matrix
check("challenge-403", S.is_challenge(403, "ok") is True)
check("challenge-429", S.is_challenge(429, "ok") is True)
check("challenge-503", S.is_challenge(503, "ok") is True)
check("clean-200", S.is_challenge(200, "<html>normal list</html>") is False)
for m in ["Just a moment", "cf-chl", "Attention Required", "cf_clearance", "Cloudflare Ray ID"]:
    check(f"marker-{m[:10]}", S.is_challenge(200, f"xx {m} yy") is True)
check("expired-marker", S.is_challenge(200, "The page has expired due to inactivity") is True)

# 2. fetch_with_retry with FakeSession
class FakeResp:
    def __init__(self, status=200, text="ok"):
        self.status_code = status
        self.text = text

class FakeSession:
    def __init__(self, script):
        self.script = list(script)  # each: ("resp", status, text) or ("exc", msg)
        self.calls = []
    def get(self, url, headers=None, timeout=None):
        self.calls.append(url)
        item = self.script.pop(0) if self.script else ("resp", 200, "ok")
        if item[0] == "exc":
            raise ConnectionError(item[1])
        return FakeResp(item[1], item[2])

# silence sleeps
orig_sleep = time.sleep
orig_uniform = random.uniform
time.sleep = lambda s: None
random.uniform = lambda a, b: 0.0
try:
    S._cf_cooldown_until = 0.0
    s = FakeSession([("resp", 403, "Just a moment"), ("resp", 200, "clean page")])
    r = S.fetch_with_retry(s, "http://x/list", tries=3)
    check("retry-challenge-then-200", r.status_code == 200 and len(s.calls) >= 2, f"calls={len(s.calls)}")

    S._cf_cooldown_until = 0.0
    s = FakeSession([("exc", "boom"), ("resp", 200, "clean")])
    r = S.fetch_with_retry(s, "http://x/list2", tries=3)
    check("retry-exc-then-200", r.status_code == 200)

    S._cf_cooldown_until = 0.0
    s = FakeSession([("resp", 403, "Just a moment")] * 5)
    try:
        S.fetch_with_retry(s, "http://x/bad", tries=2)
        check("always-403-raises", False, "should have raised")
    except RuntimeError as e:
        check("always-403-raises", "FAILED after 2 tries" in str(e))
finally:
    time.sleep = orig_sleep
    random.uniform = orig_uniform
    S._cf_cooldown_until = 0.0

# 3. parse_list_html
HTML = """
<div class="item-info">
 <div class="item-info-title"><a href="https://rent.591.com.tw/12345">Nice flat</a></div>
 <div class="item-info-txt">整層住家 2房1廳 26坪 3F/4F</div>
 <div class="item-info-txt">板橋區-文化路二段</div>
 <div class="item-info-txt">近捷運海山站</div>
 <div class="item-info-txt">仲介江小姐 19分鐘內更新 昨日8人瀏覽</div>
 <div class="item-info-price"><strong>28,000</strong></div>
</div>
<div class="item-info">
 <div class="item-info-title"><a>No href</a></div>
 <div class="item-info-txt">整層住家 3房2廳 30坪 5F/7F</div>
 <div class="item-info-txt">土城區-中央路</div>
 <div class="item-info-txt"></div>
 <div class="item-info-txt">屋主 昨日更新</div>
</div>
"""
items = S.parse_list_html(HTML)
check("parse-count", len(items) == 2, f"got {len(items)}")
a = items[0]
check("parse-id", a["id"] == "12345", a["id"])
check("parse-kind", a["kind"] == "整層住家", a["kind"])
check("parse-layout", a["layout"] == "2房1廳", a["layout"])
check("parse-area", a["area"] == "26坪", a["area"])
check("parse-price", a["price_raw"] == "28000", a["price_raw"])
check("parse-agent", "江小姐" in a["agent"], a["agent"])
check("parse-updated", "更新" in a["updated"], a["updated"])
b = items[1]
check("parse-missing-href", b["id"] == "", repr(b["id"]))
check("parse-missing-price", b["price_raw"] == "", repr(b["price_raw"]))

# 4. make_session
sess = S.make_session(region=3)
check("session-ua", "Chrome" in sess.headers.get("User-Agent", ""))
check("session-cookie", sess.cookies.get_dict().get("urlJumpIp") == "3", sess.cookies.get_dict())

print(f"\nQA F1: ALL {len(PASS)} checks passed")
