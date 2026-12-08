#!/usr/bin/env python3
"""
591 listing URL checker — flag listings whose page no longer exists.

Input : a CSV (e.g. URL_check.csv) carrying a `Remove` column (FALSE/True)
        and a source-URL column (`Source URL`, or `Source_URL`/`URL`/`Url`/
        `url`). Output: the same CSV with the same columns in the same order,
        with `Remove=True` set for every listing whose page shows the gone
        marker 很抱歉，您查詢的物件不存在. Rows are never reordered, dropped or
        rewritten — only the Remove / Notes cells may change.

Fetching reuses scrape_591.py's Cloudflare-resistant helpers (make_session /
thread_session / fetch_with_retry) instead of duplicating that logic, so no
new dependency is introduced and there is nothing to keep in sync. Crawling is
serial and polite: one request at a time, `--delay` seconds + jitter between
requests (same sleep shape as scrape_591's detail workers).

Never fatal per row: a failed fetch leaves that row's Remove value untouched
and appends the error string to the `Notes` column (created when missing), so
a flaky network can never silently mark a live listing as gone.

Two real-site details drive the fetching strategy:
  * 591 answers `Content-Type: text/html` with *no* charset, so requests falls
    back to ISO-8859-1 and `Response.text` is mojibake that hides the marker —
    every body is therefore decoded as UTF-8 (`r.content.decode("utf-8")`).
  * A vanished listing is served as **HTTP 404** with the gone marker inside
    <title>, so a 404 is a valid answer, not a failure: it is returned
    immediately instead of burning the 5 backoff retries, and only when that
    404 body lacks the marker do we ask the BFF detail API for a verdict
    (status:0 / msg 物件不存在 => gone, data => live). Cloudflare challenges
    (403/429/503, challenge page) still go through scrape_591's full
    backoff + session-refresh, unchanged.

Usage:
  python3 url_check.py URL_check.csv                # -> Output/url_check_MM_DD_NN.csv
  python3 url_check.py URL_check.csv -o out.csv     # explicit output path
  python3 url_check.py URL_check.csv --delay 2.0    # slower / safer crawling

Default output uses the F7 dated style: Output/url_check_MM_DD_NN.csv, where
NN is one more than the highest existing NN for today (max+1, no gap-fill,
no year).

Exit codes: 0 success, 2 input CSV missing (or bad CLI usage).

Deps: requests (already required by scrape_591.py) + stdlib. No pip needed.
"""
from __future__ import annotations

import argparse
import csv
import os
import random
import re
import sys
import time
from datetime import datetime

# ---------------- config ----------------
GONE_MARKER = "很抱歉，您查詢的物件不存在"   # "sorry, the listing you queried does not exist"
REMOVE_COL = "Remove"
NOTES_COL = "Notes"
SOURCE_URL_COL = "Source URL"
# Accepted spellings of the URL column, in priority order.
URL_COLS = ("Source URL", "Source_URL", "URL", "Url", "url")
# Same set after normalising case / spaces / underscores, used as a fallback
# for headers this module has never seen before ("source-url", "sourceurl"...).
_URL_NORM = ("sourceurl", "url")
_DEFAULT_BASE = "url_check.csv"
_DEFAULT_OUTDIR = "Output"
_JITTER = 1.5            # seconds of extra random pause between requests
_NOTE_MAX = 300          # keep a Notes cell to one readable line
_BFF_GONE_MSG = "物件不存在"   # BFF detail API's "object does not exist" message
_HID_RE = re.compile(r"/(\d{4,})")   # https://rent.591.com.tw/21875335 -> hid


# ---------------- marker / row helpers ----------------
def is_gone(html_text):
    """True iff the page carries the gone-listing marker."""
    if html_text is None:
        return False
    if isinstance(html_text, (bytes, bytearray)):
        html_text = bytes(html_text).decode("utf-8", "replace")
    if not isinstance(html_text, str):
        html_text = str(html_text)
    return GONE_MARKER in html_text


def _norm_key(key):
    return (str(key).lstrip("\ufeff").strip().lower()
            .replace(" ", "").replace("_", ""))


def row_url(row):
    """Source URL of a csv.DictReader row ('' when absent/empty)."""
    if not isinstance(row, dict):
        return ""
    for key in URL_COLS:
        val = row.get(key)
        if val and str(val).strip():
            return str(val).strip()
    for key, val in row.items():          # tolerant fallback, any spelling
        if _norm_key(key) in _URL_NORM and val and str(val).strip():
            return str(val).strip()
    return ""


def _remove_key(row):
    """Header name holding Remove ("Remove", or an equivalent spelling)."""
    if REMOVE_COL in row:
        return REMOVE_COL
    for key in row:
        if _norm_key(key) == "remove":
            return key
    return REMOVE_COL


def append_note(row, message):
    """Append `message` to row's Notes cell (creates the column when missing)."""
    text = " ".join(str(message).split())[:_NOTE_MAX]
    if NOTES_COL in row:
        prev = row[NOTES_COL]
    else:
        prev = ""
        row[NOTES_COL] = ""
    prev = "" if prev is None else str(prev)
    row[NOTES_COL] = f"{prev}; {text}" if prev else text


# ---------------- body decoding / HTTP status ----------------
class _Body(str):
    """Fetched page text that remembers the HTTP status it came from.

    A plain str (what a caller-supplied fetcher returns) is passed through
    untouched, so the documented `fetcher(url) -> str` contract is unchanged:
    only the default fetcher builds this, and `check_urls` uses the extra
    attributes to tell "the page answered 404" apart from any other body.
    """

    def __new__(cls, text, status_code=None, gone_hint=None):
        obj = super().__new__(cls, text if isinstance(text, str) else str(text))
        obj.status_code = status_code
        obj.gone_hint = gone_hint    # None = not asked, True/False = BFF verdict
        return obj


def _body_text(resp):
    """Body of a Response / bytes, decoded as UTF-8 (never the guessed charset).

    591 sends `Content-Type: text/html` with no charset, so requests defaults to
    ISO-8859-1 and `resp.text` is mojibake that hides the gone marker. Decoding
    `resp.content` as UTF-8 is what makes the marker findable on real pages.
    """
    if resp is None:
        return ""
    if isinstance(resp, (bytes, bytearray)):
        return bytes(resp).decode("utf-8", "replace")
    try:                       # pin the encoding for anything downstream too
        resp.encoding = "utf-8"
    except Exception:          # noqa: BLE001 — mocks / non-Response objects
        pass
    content = getattr(resp, "content", None)
    if isinstance(content, (bytes, bytearray)):
        return bytes(content).decode("utf-8", "replace")
    text = getattr(resp, "text", None)
    if text is None:
        return str(resp)
    return text if isinstance(text, str) else str(text)


def _as_text(value):
    """A str (incl. _Body) is honoured verbatim; a Response/bytes is decoded."""
    return value if isinstance(value, str) else _body_text(value)


# ---------------- default fetcher (scrape_591 session logic) ----------------
_UNSET = object()
_SCRAPER = _UNSET      # imported lazily: importing this module stays side-effect free
_SCRAPER_ERR = None


def _scraper():
    """Return the imported scrape_591 module, or None if it can't be imported."""
    global _SCRAPER, _SCRAPER_ERR
    if _SCRAPER is _UNSET:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.append(here)
        try:
            import scrape_591
        except Exception as e:  # missing optional dep (e.g. beautifulsoup4)
            _SCRAPER, _SCRAPER_ERR = None, e
        else:
            _SCRAPER = scrape_591
    return _SCRAPER


def _fallback_session():
    """Minimal stand-in used only when scrape_591.py can't be imported."""
    import requests
    scraper = _scraper()
    ua = getattr(scraper, "UA", None) if scraper else None
    ua = ua or ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
    s = requests.Session()
    s.headers.update({
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    })
    s.cookies.set("urlJumpIp", "3", domain=".591.com.tw", path="/")
    return s


def _looks_challenged(scraper, r):
    """True iff scrape_591 itself would treat `r` as a block/challenge."""
    checker = getattr(scraper, "is_challenge", None) if scraper else None
    if checker is None:
        return False
    try:
        return bool(checker(getattr(r, "status_code", 0), _body_text(r)[:8000]))
    except Exception:           # noqa: BLE001 — never fatal for one row
        return False


def _bff_verdict(data):
    """BFF detail-API JSON -> True (gone) / False (live) / None (undecided)."""
    if not isinstance(data, dict):
        return None
    if _BFF_GONE_MSG in str(data.get("msg") or ""):
        return True
    if str(data.get("status")) == "0":
        return True
    if data.get("data"):
        return False
    return None


def make_fetcher(delay=1.0, tries=5, timeout=25):
    """Build the default `fetcher(url) -> str`.

    Primes one 591 session (cookies + T591_TOKEN) and reuses scrape_591's
    fetch_with_retry (backoff + session refresh on 403/429/503/challenge),
    sleeping `delay` + jitter after every request to stay polite.

    One probe GET settles the common cases so a dead listing is not punished
    with 5 backoff retries: a 2xx/3xx page and — crucially — an HTTP 404 (how
    591 serves 很抱歉，您查詢的物件不存在) are returned on the spot, body and all.
    Anything else (403/429/503, a challenge page served as 200, 5xx, a network
    error) is handed to fetch_with_retry, so Cloudflare backoff, cooldown and
    session refresh are exactly as before.
    """
    state = {}

    def _session():
        if "session" not in state:
            scraper = _scraper()
            getter = getattr(scraper, "thread_session", None) if scraper else None
            try:
                state["session"] = getter() if getter else _fallback_session()
            except Exception as e:  # priming must never be fatal
                print(f"[url-check-warn] session init failed: {e!r}", flush=True)
                state["session"] = _fallback_session()
        return state["session"]

    def _get(url):
        """Probe GET; falls back to scrape_591's retrying fetch when unsure."""
        scraper = _scraper()
        fwr = getattr(scraper, "fetch_with_retry", None) if scraper else None
        if fwr is None:        # no scrape_591: one plain GET, no retry path
            return _session().get(url, timeout=timeout)
        cooling = getattr(scraper, "_cf_wait_if_cooling", None)
        if cooling is not None:            # respect a cooldown a scraper set
            try:
                cooling()
            except Exception:              # noqa: BLE001
                pass
        try:
            r = _session().get(url, timeout=timeout)
        except Exception:                   # network error -> retry path
            r = None
        code = getattr(r, "status_code", None)
        if isinstance(code, int) and (code == 404 or 200 <= code < 400):
            challenged = code != 404 and _looks_challenged(scraper, r)
            if not challenged:    # 404 = the gone-page answer, 2xx/3xx = the page
                return r
        return fwr(_session(), url, timeout=timeout, tries=tries, kind="html")

    def _bff_gone(url):
        """Ask the BFF detail API whether `url`'s listing still exists.

        True = gone, False = live, None = undecided. Reuses the same primed
        session and scrape_591's fetch_with_retry, and only ever runs for a 404
        whose body did not carry the gone marker.
        """
        m = _HID_RE.search(url or "")
        if not m:
            return None
        scraper = _scraper()
        tmpl = getattr(scraper, "BFF_DETAIL", None) if scraper else None
        fwr = getattr(scraper, "fetch_with_retry", None) if scraper else None
        if not tmpl or fwr is None:
            return None
        try:
            token = _session().cookies.get_dict().get("T591_TOKEN", "")
        except Exception:                   # noqa: BLE001
            token = ""
        headers = {"User-Agent": getattr(scraper, "UA", "") or "",
                   "Accept": "application/json",
                   "Accept-Language": "zh-TW,zh;q=0.9",
                   "Referer": url,
                   "X-Requested-With": "XMLHttpRequest",
                   "device": "pc", "deviceid": token}
        try:
            r = fwr(_session(), tmpl.format(hid=m.group(1)), headers=headers,
                    kind="json", tries=min(3, tries), timeout=timeout)
            data = r.json()
        except Exception as e:               # noqa: BLE001 — verdict optional
            print(f"  [bff-warn] {url[:80]} -> {e!r}", flush=True)
            return None
        return _bff_verdict(data)

    def fetcher(url):
        try:
            r = _get(url)
            body = _body_text(r)
            status = getattr(r, "status_code", None)
            hint = None
            if status == 404 and not is_gone(body):
                # 591's 404 normally carries the marker; when it doesn't, the
                # BFF detail API is the only definitive answer.
                hint = _bff_gone(url)
            return _Body(body, status, hint)
        finally:
            time.sleep(max(0.0, float(delay)) + random.uniform(0, _JITTER))

    return fetcher


# ---------------- core ----------------
def check_urls(rows, fetcher=None, delay=0.0):
    """Set Remove=True on rows whose page shows the gone marker.

    rows        : list of csv.DictReader row dicts (updated in place).
    fetcher     : optional callable(url) -> html; defaults to the 591 session
                  fetcher, which sleeps `delay` + jitter between requests.
                  A custom fetcher is used as-is (no sleep of our own).
    delay       : politeness delay handed to the default fetcher.

    Returns (rows, stats) with stats = {"total", "gone", "kept", "errors"}:
      total  = every row in (rows)          gone = page showed the marker
      kept   = total - gone (unchanged)     errors = rows whose fetch failed
    A failed fetch leaves the Remove value as-is and appends the error string
    to the row's Notes cell, so it is counted in both kept and errors. The same
    applies to an HTTP 404 whose body lacks the marker and gets no verdict from
    the BFF detail API: the row is left alone and noted as an error.
    """
    rows = list(rows or [])
    fetch = fetcher if fetcher is not None else make_fetcher(delay=delay)
    stats = {"total": len(rows), "gone": 0, "kept": 0, "errors": 0}
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            continue
        url = row_url(row)
        if not url:                      # nothing to check: leave the row alone
            continue
        try:
            html = fetch(url)
            html = _as_text(html)     # str honoured; a Response is decoded UTF-8
            gone = is_gone(html) or bool(getattr(html, "gone_hint", False))
            status = getattr(html, "status_code", None)
        except Exception as e:           # noqa: BLE001 — never fatal for one row
            stats["errors"] += 1
            append_note(row, f"{type(e).__name__}: {e}" if str(e) else type(e).__name__)
            print(f"  [err] {i}/{stats['total']} {url} -> {e!r}", flush=True)
            continue
        if gone:
            stats["gone"] += 1
            row[_remove_key(row)] = "True"
            print(f"  [gone] {url}", flush=True)
        elif status == 404 and getattr(html, "gone_hint", None) is None:
            # 404 with no marker and no BFF verdict: genuinely undecided
            # (gone_hint False = the BFF confirmed the listing is still live).
            stats["errors"] += 1
            append_note(row, "HTTP 404 without gone marker; listing state unknown")
            print(f"  [404?] {i}/{stats['total']} {url}", flush=True)
    stats["kept"] = stats["total"] - stats["gone"]
    return rows, stats


def _sniff_csv(path):
    """(has_utf8_bom, line terminator) of an existing CSV file."""
    with open(path, "rb") as f:
        head = f.read(65536)
    return head.startswith(b"\xef\xbb\xbf"), ("\r\n" if b"\r\n" in head else "\n")


def run(input_csv, output_csv, delay=1.0, fetcher=None):
    """Check every row of `input_csv`, write `output_csv`, return stats.

    Input is read as utf-8-sig (tolerates a BOM); the output mirrors the
    input's BOM/line-terminator flavour and repeats its fieldnames in the
    original order, adding a `Notes` column only when the input lacked one.
    All cells are written back verbatim except the changed Remove / Notes.
    """
    has_bom, nl = _sniff_csv(input_csv)
    with open(input_csv, "r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f, restval="", restkey=None)
        fieldnames = [name for name in (reader.fieldnames or [])]
        rows = [dict(row) for row in reader]

    rows, stats = check_urls(rows, fetcher=fetcher, delay=delay)

    out_fields = list(fieldnames)
    if NOTES_COL not in out_fields:
        out_fields.append(NOTES_COL)
    out_dir = os.path.dirname(output_csv)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    encoding = "utf-8-sig" if has_bom else "utf-8"
    with open(output_csv, "w", newline="", encoding=encoding) as f:
        writer = csv.DictWriter(f, fieldnames=out_fields, extrasaction="ignore",
                                lineterminator=nl)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    print(f"[saved] {output_csv} ({len(rows)} rows) at {datetime.now():%Y-%m-%d %H:%M}",
          flush=True)
    return stats


def dated_output(base=_DEFAULT_BASE, outdir=_DEFAULT_OUTDIR, now=None):
    """Dated output path <outdir>/<stem>_MM_DD_NN.csv (max+1, no gap-fill, no year).

    Reuses scrape_591.dated_diff_output (F7) when importable; the local
    fallback below repeats the exact same pattern so the checker keeps
    working if scrape_591's optional deps are missing.
    """
    base_path = base if os.path.dirname(base) else os.path.join(outdir, base)
    scraper = _scraper()
    helper = getattr(scraper, "dated_diff_output", None) if scraper else None
    if helper is not None:
        return helper(base_path, now=now)
    today = now or datetime.now()
    mm_dd = f"{today:%m_%d}"
    directory = os.path.dirname(base_path) or "."
    os.makedirs(directory, exist_ok=True)
    prefix = f"{os.path.splitext(os.path.basename(base_path))[0]}_{mm_dd}_"
    pat = re.compile(r"^" + re.escape(prefix) + r"(\d{2,})\.csv$")
    best = 0
    try:
        names = os.listdir(directory)
    except OSError:
        names = []
    for name in names:
        m = pat.match(name)
        if m:
            best = max(best, int(m.group(1)))
    return os.path.join(directory, f"{prefix}{best + 1:02d}.csv")


# ---------------- CLI ----------------
def main(argv=None):
    ap = argparse.ArgumentParser(
        description="591 listing URL checker: set Remove=True for listings that vanished")
    ap.add_argument("input", metavar="INPUT.csv",
                    help="CSV to check, e.g. URL_check.csv")
    ap.add_argument("-o", "--output", default=None,
                    help="output CSV (default Output/url_check_MM_DD_NN.csv)")
    ap.add_argument("--delay", type=float, default=1.0,
                    help="seconds between requests, plus jitter (default 1.0)")
    args = ap.parse_args(argv)

    if not os.path.isfile(args.input):
        print(f"ERROR: input CSV not found: {args.input}", file=sys.stderr, flush=True)
        return 2
    output = args.output or dated_output()
    try:
        stats = run(args.input, output, delay=args.delay)
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr, flush=True)
        return 2
    print(f"checked={stats['total']} gone={stats['gone']} errors={stats['errors']} "
          f"-> {output}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
