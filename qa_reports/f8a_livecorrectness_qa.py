#!/usr/bin/env python3
"""QA F8a: url_check live-page correctness — 404-as-valid, UTF-8 decode, BFF fallback.

Offline only: mocked fetcher / Response objects. NEVER hits the live site.
Covers the FEATURE_INDEX f8a claimed behavior.
"""
import sys, os, csv, tempfile, shutil
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import url_check as UC

PASS, FAIL = [], []
def check(name, cond, detail=""):
    s = "PASS" if cond else "FAIL"
    print(f"{s}: {name} {detail}")
    if cond:
        PASS.append(name)
    else:
        FAIL.append(name)
        raise AssertionError(f"FAILED {name} {detail}")

MARKER = UC.GONE_MARKER
assert MARKER == "很抱歉，您查詢的物件不存在", MARKER

# ---- 1. UTF-8 decode matters ----
raw_utf8 = ("<html><title>" + MARKER + "</title></html>").encode("utf-8")
# what requests does with Content-Type:text/html and no charset: ISO-8859-1
mojibake = raw_utf8.decode("iso-8859-1")
check("utf8-marker-present", MARKER in raw_utf8.decode("utf-8"))
check("mojibake-hides-marker", MARKER not in mojibake,
      "ISO-8859-1 mis-decode must hide the marker")
check("is_gone-utf8-true", UC.is_gone(raw_utf8.decode("utf-8")) is True)
check("is_gone-mojibake-false", UC.is_gone(mojibake) is False,
      "proves the decode fix matters")

class FakeResp:
    def __init__(self, content_bytes):
        self.content = content_bytes
        # requests with no charset falls back to ISO-8859-1 for .text
        self.text = content_bytes.decode("iso-8859-1")
        self.status_code = 404
        self.encoding = "ISO-8859-1"
        self.headers = {"Content-Type": "text/html"}

fr = FakeResp(raw_utf8)
check("fakeresp-text-hides-marker", MARKER not in fr.text)
decoded = UC._body_text(fr)
check("body_text-decodes-utf8", MARKER in decoded, decoded[:60])
check("body_text-pins-encoding", getattr(fr, "encoding", "") == "utf-8", getattr(fr, "encoding", ""))
check("body_text-bytes", MARKER in UC._body_text(raw_utf8))
check("body_text-bytearray", MARKER in UC._body_text(bytearray(raw_utf8)))
check("body_text-none", UC._body_text(None) == "")

# _as_text honours str verbatim (incl _Body), decodes Response
b = UC._Body("plain " + MARKER, 404, None)
check("as_text-str-verbatim", UC._as_text(b) is b)
check("as_text-response-decoded", MARKER in UC._as_text(FakeResp(raw_utf8)))

# ---- 2. 404 with marker => gone, no 5 retry sleeps ----
# Build a fetcher-level probe test: mock session + fetch_with_retry, count calls.
from unittest.mock import patch, MagicMock
import time as _time

def make_fake_scraper(session_obj, fwr_mock, cooling_mock=None, challenged=False):
    sc = MagicMock()
    sc.fetch_with_retry = fwr_mock
    sc._cf_wait_if_cooling = cooling_mock or MagicMock()
    sc.is_challenge = (lambda code, text: challenged)
    sc.BFF_DETAIL = "https://bff.591.com.tw/v1/house/rent/detail?id={hid}"
    sc.UA = "UA"
    sc.thread_session = (lambda: session_obj)
    return sc

# 404 carrying the marker: probe GET returns it directly, fwr must NOT run,
# and no retry sleeps may happen.
resp404_marker = MagicMock()
resp404_marker.status_code = 404
resp404_marker.content = raw_utf8
resp404_marker.text = raw_utf8.decode("iso-8859-1")
sess = MagicMock()
sess.get.return_value = resp404_marker
sess.cookies.get_dict.return_value = {}
fwr = MagicMock(side_effect=AssertionError("fetch_with_retry must not run for 404+marker"))
cool = MagicMock()
with patch.object(UC, "_scraper", return_value=make_fake_scraper(sess, fwr, cool, challenged=False)):
    with patch.object(UC.time, "sleep", side_effect=AssertionError("no retry sleep allowed")) as slp_probe, \
         patch.object(UC.random, "uniform", return_value=0):
        # final fetcher sleep also uses time.sleep — allow exactly 1 politeness sleep.
        # So instead patch narrowly: let fetcher sleep pass, but forbid fwr path.
        pass
# Redo allowing the single politeness sleep:
sess2 = MagicMock()
sess2.get.return_value = resp404_marker
sess2.cookies.get_dict.return_value = {}
fwr2 = MagicMock(side_effect=AssertionError("fwr must not run"))
cool2 = MagicMock()
with patch.object(UC, "_scraper", return_value=make_fake_scraper(sess2, fwr2, cool2)):
    with patch.object(UC.time, "sleep") as slp:
        with patch.object(UC.random, "uniform", return_value=0):
            f = UC.make_fetcher(delay=0.0, tries=5)
            out = f("https://rent.591.com.tw/21875335")
            check("404-marker-gone", UC.is_gone(out) is True)
            check("404-marker-status", getattr(out, "status_code", None) == 404)
            check("404-marker-no-fwr", fwr2.call_count == 0, f"fwr called {fwr2.call_count}x")
            check("404-marker-single-get", sess2.get.call_count == 1, f"gets={sess2.get.call_count}")
            check("404-marker-no-bff-hint", getattr(out, "gone_hint", None) is None,
                  f"hint={getattr(out,'gone_hint',None)}")
            # only the politeness sleep, no backoff sleeps (fwr never ran so no backoff)
            check("404-marker-cooling-respected", cool2.call_count >= 1)

# check_urls level: 404+marker => gone=True via _Body
rows = [{"Source URL": "https://rent.591.com.tw/21875335", "Remove": "FALSE", "X": "1"}]
def fetch_404_marker(url):
    return UC._Body(("<title>"+MARKER+"</title>"), 404, None)
r2, st = UC.check_urls([dict(r) for r in rows], fetcher=fetch_404_marker)
check("checkurls-404-marker-gone", st["gone"] == 1 and r2[0]["Remove"] == "True", st)
check("checkurls-404-marker-no-error", st["errors"] == 0, st)

# ---- 3. 404 WITHOUT marker => consults BFF ----
check("bff-gone-msg", UC._bff_verdict({"status": 1, "msg": "物件不存在喔"}) is True)
check("bff-gone-status0", UC._bff_verdict({"status": 0, "msg": "ok"}) is True)
check("bff-gone-status0-str", UC._bff_verdict({"status": "0"}) is True)
check("bff-live-data", UC._bff_verdict({"status": 1, "msg": "ok", "data": {"id": 1}}) is False)
check("bff-undecided-empty", UC._bff_verdict({"status": 1, "msg": "ok"}) is None)
check("bff-undecided-nondict", UC._bff_verdict(None) is None)

# fetcher-level BFF wiring: 404 no marker + BFF gone => gone_hint True; BFF live => False
def run_fetcher_with_bff(bff_json):
    no_marker_body = "<html><title>something else</title></html>".encode("utf-8")
    r404 = MagicMock()
    r404.status_code = 404
    r404.content = no_marker_body
    r404.text = "something else"
    sess = MagicMock()
    sess.get.return_value = r404
    sess.cookies.get_dict.return_value = {"T591_TOKEN": "tok"}
    rbff = MagicMock()
    rbff.json.return_value = bff_json
    def fake_fwr(session, url, headers=None, kind="html", tries=5, timeout=25):
        if "bff.591.com.tw" in url:
            return rbff
        raise AssertionError("list-page fwr must not run for 404 probe, url=" + url)
    sc = make_fake_scraper(sess, fake_fwr)
    with patch.object(UC, "_scraper", return_value=sc):
        with patch.object(UC.time, "sleep"):
            with patch.object(UC.random, "uniform", return_value=0):
                f = UC.make_fetcher(delay=0.0)
                return f("https://rent.591.com.tw/22074447")

o_gone = run_fetcher_with_bff({"status": 0, "msg": "物件不存在"})
check("bff-fetch-gone-hint", getattr(o_gone, "gone_hint", None) is True, getattr(o_gone, "gone_hint", None))
o_live = run_fetcher_with_bff({"status": 1, "msg": "ok", "data": {"id": 22074447}})
check("bff-fetch-live-hint", getattr(o_live, "gone_hint", None) is False, getattr(o_live, "gone_hint", None))
o_none = run_fetcher_with_bff({"status": 1, "msg": "ok"})
check("bff-fetch-undecided-hint", getattr(o_none, "gone_hint", None) is None)

# check_urls with those hints
rr, ss = UC.check_urls([{"Source URL": "https://rent.591.com.tw/1", "Remove": "FALSE"}],
                       fetcher=lambda u: UC._Body("no marker", 404, True))
check("checkurls-bff-gone", ss["gone"] == 1 and rr[0]["Remove"] == "True", ss)
rr, ss = UC.check_urls([{"Source URL": "https://rent.591.com.tw/1", "Remove": "FALSE"}],
                       fetcher=lambda u: UC._Body("no marker", 404, False))
check("checkurls-bff-live-kept", ss["gone"] == 0 and ss["errors"] == 0 and rr[0]["Remove"] == "FALSE", ss)

# ---- 4. 404 no marker, no BFF verdict => untouched + error + Notes ----
rr, ss = UC.check_urls([{"Source URL": "https://rent.591.com.tw/9", "Remove": "FALSE", "Notes": "keep me"}],
                       fetcher=lambda u: UC._Body("no marker here", 404, None))
check("undecided-untouched", rr[0]["Remove"] == "FALSE", rr[0])
check("undecided-error-count", ss["errors"] == 1 and ss["gone"] == 0, ss)
check("undecided-notes-appended", "keep me" in rr[0]["Notes"] and "404" in rr[0]["Notes"], rr[0]["Notes"])
check("undecided-kept-count", ss["kept"] == 1, ss)

# ---- 5. Non-404 challenges still use backoff + shared cooldown ----
# 403 must delegate to fetch_with_retry and respect _cf_wait_if_cooling
r403 = MagicMock()
r403.status_code = 403
r403.content = b"blocked"
r403.text = "blocked"
sess3 = MagicMock()
sess3.get.return_value = r403
sess3.cookies.get_dict.return_value = {}
ok_resp = MagicMock()
ok_resp.status_code = 200
ok_resp.content = "normal page".encode("utf-8")
ok_resp.text = "normal page"
fwr3 = MagicMock(return_value=ok_resp)
cool3 = MagicMock()
sc3 = make_fake_scraper(sess3, fwr3, cool3, challenged=True)
with patch.object(UC, "_scraper", return_value=sc3):
    with patch.object(UC.time, "sleep"):
        with patch.object(UC.random, "uniform", return_value=0):
            f = UC.make_fetcher(delay=0.0, tries=5)
            out = f("https://rent.591.com.tw/123")
            check("challenge-uses-fwr", fwr3.call_count == 1, fwr3.call_count)
            check("challenge-cooling-called", cool3.call_count >= 1)
            check("challenge-body", str(out) == "normal page")
# _looks_challenged delegates to scraper.is_challenge on first 8k of UTF-8 body
sc_c = MagicMock()
sc_c.is_challenge = lambda code, text: (code == 403)
rr403 = MagicMock()
rr403.status_code = 403
rr403.content = b"x"
rr403.text = "x"
check("looks-challenged-true", UC._looks_challenged(sc_c, rr403) is True)
check("looks-challenged-false", UC._looks_challenged(sc_c, MagicMock(status_code=200, content=b"x", text="x")) is False)
check("looks-challenged-no-scraper", UC._looks_challenged(None, rr403) is False)
# shared cooldown helper exists on the real scraper module
import scrape_591 as S
check("shared-cooldown-exists", callable(getattr(S, "_cf_wait_if_cooling", None)))
check("fwr-exists", callable(getattr(S, "fetch_with_retry", None)))

# ---- 6. Row/column order + verbatim preservation; Notes appended not overwritten ----
tmpd = tempfile.mkdtemp(prefix="f8a_")
try:
    inp = os.path.join(tmpd, "in.csv")
    outp = os.path.join(tmpd, "out.csv")
    fields = ["Title", "Source URL", "Remove", "Price", "Notes"]
    in_rows = [
        {"Title": "A  bidding  spaces ", "Source URL": "http://gone", "Remove": "FALSE", "Price": "10000", "Notes": "orig"},
        {"Title": "B", "Source URL": "http://kept", "Remove": "FALSE", "Price": "20000", "Notes": ""},
        {"Title": "C", "Source URL": "http://err", "Remove": "True", "Price": "30000", "Notes": "n1"},
        {"Title": "D", "Source URL": "", "Remove": "FALSE", "Price": "40000", "Notes": ""},
    ]
    with open(inp, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(in_rows)
    def fetch(u):
        if u == "http://gone":
            return "x " + MARKER + " y"
        if u == "http://kept":
            return "normal"
        raise RuntimeError("boom-fail")
    stats = UC.run(inp, outp, delay=0.0, fetcher=fetch)
    with open(outp, "r", newline="", encoding="utf-8-sig") as fh:
        rd = csv.DictReader(fh)
        check("order-fields-preserved", list(rd.fieldnames) == fields, rd.fieldnames)
        got = list(rd)
    check("order-row-count", len(got) == 4)
    check("order-titles", [r["Title"] for r in got] == [r["Title"] for r in in_rows])
    check("verbatim-price", got[1]["Price"] == "20000" and got[3]["Price"] == "40000")
    check("verbatim-spaces", got[0]["Title"] == "A  bidding  spaces ")
    check("gone-marked", got[0]["Remove"] == "True")
    check("gone-notes-untouched", got[0]["Notes"] == "orig", repr(got[0]["Notes"]))
    check("kept-untouched", got[1]["Remove"] == "FALSE" and got[1]["Notes"] == "")
    check("error-appended-not-overwritten",
          got[2]["Notes"].startswith("n1; ") and "boom-fail" in got[2]["Notes"], got[2]["Notes"])
    check("error-remove-untouched", got[2]["Remove"] == "True")
    check("missing-url-untouched", got[3]["Remove"] == "FALSE")
    check("stats-shape", stats == {"total": 4, "gone": 1, "kept": 3, "errors": 1}, stats)
finally:
    shutil.rmtree(tmpd, ignore_errors=True)

print(f"\n=== QA F8a: {len(PASS)} passed, {len(FAIL)} failed ===")
if FAIL:
    sys.exit(1)
print("ALL TESTS PASSED")
