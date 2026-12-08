#!/usr/bin/env python3
"""Standalone runner app for the 591 scraper (stdlib only, no installs).

Opens a local dashboard in your browser with:
  - progress bar + % while a run is in progress (parsed live from the scraper)
  - "Diff scan" button: only NEW/CHANGED listings hit the detail API (fast)
  - "Full scan" button (with confirm): clears the tracker DB and starts fresh
  - location selector: TPE (Taipei/Banqiao, default) or HSU (Hsinchu/Zhubei);
    each has its own tracker DB and CSV outputs, exactly as scrape_591.py's
    --location does (see LOCATIONS below, which mirrors the scraper's preset)
  - live log, last-run summary (new/changed/removed/matched), CSV downloads
  - the last run's options are saved in settings.json and restored on load,
    so a reload/new browser/app restart starts from them (not TPE's numbers)
  - a second page at /urlcheck for the URL check: upload a CSV, run
    url_check.py on it as a subprocess, download the result
    (Output/url_check_MM_DD_NN.csv), and a third at /files listing every CSV
    in Output/ with its size and timestamps (the scanner's Results list shows
    only today's). All pages are linked by a top bar; the two runner pages
    read the same /api/status, so each one shows what the single shared
    runner slot (scan or URL check) is doing.

Usage:
  python3 app.py [--port 8765] [--host 127.0.0.1] [--open]
Then open http://127.0.0.1:8765 (scanner), .../urlcheck (URL check)
or .../files (all CSV files). Pass --host 0.0.0.0 to also expose the app to
other machines on your LAN (no authentication is added — trusted networks only).
"""
from __future__ import annotations
import argparse
import csv
import html as htmlmod
import io
import json
import os
import queue
import re
import subprocess
import sys
import threading
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
_HERE_AT_IMPORT = HERE                  # lets tests move HERE and be honoured
SCRAPER = os.path.join(HERE, "scrape_591.py")
URL_CHECK = os.path.join(HERE, "url_check.py")   # run as a SUBPROCESS, never imported
DB = os.path.join(HERE, "listings.db")   # legacy alias: the TPE tracker DB

# ---------------- locations ----------------
# Mirror of scrape_591.py's LOCATIONS (only the keys the runner needs). It is
# duplicated rather than imported on purpose: app.py is stdlib-only, while
# importing the scraper would pull in requests/bs4. Keep the sections/db/
# output names in sync with the scraper's preset table.
DEFAULT_LOCATION = "TPE"
LOCATIONS = {
    "TPE": {
        "label": "TPE - Taipei / Banqiao (板橋 民生路一段)",
        "sections": "26,37,38,39,41,43,44,1:6",
        "db": "listings.db",
        "output": os.path.join("Output", "results_2_5km.csv"),
        # Base path for --mode diff, which dates it to <stem>_MM_DD_XX.csv.
        "diff_output": os.path.join("Output", "results_diff.csv"),
        # Filter presets, mirrored from scrape_591.LOCATIONS (radius 0 = unlimited).
        "radius": "2.5",
        "min_build_area": "17",
        "max_price": "50000",
        "bedrooms": "2,3",
    },
    "HSU": {
        "label": "ZHU - Zhubei + Neihu/Xindian/Danshui/Bali (5 stops, one scan)",
        "sections": "5:54,1:10,3:34,3:50,3:49",
        "db": "listings_hsu.db",
        "output": os.path.join("Output", "results_hsu.csv"),
        "diff_output": os.path.join("Output", "results_diff_hsu.csv"),
        # Whole-Zhubei scope: unlimited radius, lower area bar, unknown
        # areas kept (server-side), wider price/bedroom band.
        "radius": "0",
        "min_build_area": "15",
        "max_price": "40000",
        "bedrooms": "1,2,3",
    },
}
DEFAULTS = {"sections": LOCATIONS[DEFAULT_LOCATION]["sections"], "radius": "2.5",
            "min_build_area": "17", "max_price": "50000", "bedrooms": "2,3",
            "delay": "1.2", "workers": "3", "list_delay": "0.8",
            "trust_cache": "on"}

# ---------------- persisted scanner options ----------------
# The options used by the most recent run, written by /api/run and read back
# when the page is built. It lives next to app.py, not in the browser, so the
# values survive a reload, a new browser, and an app restart.
SETTINGS_FILE = "settings.json"

# ---------------- url check (runs url_check.py as a subprocess) ----------------
URLCHECK_BASE = os.path.join("Output", "url_check.csv")   # -> url_check_MM_DD_NN.csv
URLCHECK_DEFAULT_DELAY = "1.0"
UPLOAD_DIRNAME = ".uploads"                # inside Output/, never listed publicly
MAX_UPLOAD_BYTES = 5 * 1024 * 1024         # ~5 MB cap on an uploaded CSV
MAX_UPLOAD_READ = 32 * 1024 * 1024         # hard cap on what we are willing to buffer
MAX_DELAY_SECONDS = 600.0
LOG_TAIL_LINES = 50                        # kept per url-check run (failure diagnosis)
# Accepted spellings of the source-URL column: url_check.URL_COLS in priority
# order, plus its normalised fallback keys. Duplicated on purpose — app.py is
# stdlib-only and must not import url_check.py (which needs requests/bs4).
URL_COLS = ("Source URL", "Source_URL", "URL", "Url", "url")
_URL_NORM = ("sourceurl", "url")


def new_urlcheck_state():
    """A fresh url-check slot, exposed as `state['urlcheck']` in /api/status."""
    return {"status": "idle", "staged": None, "rows": 0, "csv": "",
            "last": None, "error": "", "log": []}


state = {"status": "idle", "phase": "", "done": 0, "total": 0, "pct": 0.0,
         "log": [], "last": None, "mode": "", "csv": "",
         "location": DEFAULT_LOCATION,          # running run's code, else last run's
         "urlcheck": new_urlcheck_state()}
_state_lock = threading.Lock()
_proc = None


def normalize_location(code):
    """Return a valid location code, or None when the code is unknown.

    Missing/None means "not supplied" -> the default location, so clients
    written before --location existed keep the old TPE behaviour.
    """
    if code is None:
        return DEFAULT_LOCATION
    if isinstance(code, str) and code in LOCATIONS:
        return code
    return None


def location_db(code):
    """Absolute tracker DB path for a location (one DB per location, so a
    --mode full clear only ever wipes that location's rows)."""
    return os.path.join(HERE, LOCATIONS[code]["db"])


def location_output(code, mode):
    """Per-location, per-mode CSV base path, mirroring the scraper: `output`
    for a full scan, `diff_output` for --mode diff (which the scraper then
    dates to <stem>_MM_DD_XX.csv)."""
    loc = LOCATIONS[code]
    return loc["output"] if mode == "full" else loc["diff_output"]


def settings_path():
    """Absolute path of the persisted options file (HERE/settings.json)."""
    return os.path.join(HERE, SETTINGS_FILE)


def load_settings(path=None):
    """Persisted scanner options, merged over the named location's presets.

    Always returns a complete dict: "location" plus every DEFAULTS key, all
    strings (trust_cache is "on"/"off"). A missing, unreadable, or malformed
    file is not an error: the location preset / factory defaults are used
    instead, so the runner starts exactly as it did before settings.json.
    """
    path = path or settings_path()
    data = {}
    try:
        with open(path, encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        data = {}

    location = normalize_location(data.get("location")) or DEFAULT_LOCATION
    loc = LOCATIONS[location]
    settings = {"location": location}
    for key, dflt in DEFAULTS.items():
        # A location's own preset is the natural default for the location the
        # file names; delay/workers/etc. are not per-location and use DEFAULTS.
        settings[key] = str(loc.get(key, dflt))
    raw = data.get("trust_cache")
    if "trust_cache" in data:
        settings["trust_cache"] = (
            "on" if raw is True or str(raw).strip().lower() in ("on", "true", "1")
            else "off")
    for key in DEFAULTS:
        if key == "trust_cache" or data.get(key) is None:
            continue
        settings[key] = str(data[key])
    return settings


def save_settings(opts, location):
    """Atomically persist the options this run is about to use.

    Returns True when settings.json was written. Never raises: failing to save
    must not stop a scan. `location` must already be normalised.
    """
    payload = {"location": location}
    payload.update({k: str(opts.get(k, DEFAULTS[k])) for k in DEFAULTS})
    path = settings_path()
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def log(msg):
    with _state_lock:
        state["log"].append(msg)
        del state["log"][:-800]


SCAN_LOG_DIRNAME = "logs"   # per-scan stdout logs live here, next to Output/
SCAN_LOG_KEEP = 50          # newest files kept; older scan_*.log pruned on start
SCAN_LOG_PREFIX = "scan_"


def scan_log_path(mode, location, now=None):
    """Path for this run's durable log: logs/scan_<mode>_<location>_<stamp>.log.

    Never raises: directory creation failure yields None and the scan runs
    with the in-memory log only. Same-second reruns get _02, _03, … suffixes.
    """
    try:
        directory = os.path.join(HERE, SCAN_LOG_DIRNAME)
        os.makedirs(directory, exist_ok=True)
    except OSError:
        return None
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    base = os.path.join(directory, f"{SCAN_LOG_PREFIX}{mode}_{location}_{stamp}")
    path = base + ".log"
    for n in range(2, 100):
        if not os.path.exists(path):
            return path
        path = f"{base}_{n:02d}.log"
    return path


def prune_scan_logs(keep=SCAN_LOG_KEEP):
    """Drop oldest scan_*.log files beyond `keep`. Never raises, and only
    touches our own prefix — QA/dev logs sharing the directory are safe."""
    try:
        names = sorted(f for f in os.listdir(os.path.join(HERE, SCAN_LOG_DIRNAME))
                       if f.startswith(SCAN_LOG_PREFIX) and f.endswith(".log"))
    except OSError:
        return
    for name in names[:max(0, len(names) - keep)]:
        try:
            os.remove(os.path.join(HERE, SCAN_LOG_DIRNAME, name))
        except OSError:
            continue


def set_progress(done, total, phase):
    with _state_lock:
        state["done"], state["total"], state["phase"] = done, total, phase
        state["pct"] = round(100.0 * done / total, 1) if total else 0.0


def run_scan(mode, opts, started=None):
    """Worker thread: launch scraper subprocess, stream its output.

    opts may omit "location" (older callers/tests) -> the default location.
    `started`, when given, is a threading.Event set once the subprocess has
    been spawned (or the attempt failed), so /api/run can answer only after
    the run really exists.
    """
    global _proc
    location = normalize_location(opts.get("location")) or DEFAULT_LOCATION
    out_csv = location_output(location, mode)
    cmd = [sys.executable, "-u", SCRAPER, "--location", location,
           "--mode", mode, "--db", location_db(location),
           "--sections", opts["sections"], "--radius", opts["radius"],
           "--min-build-area", opts["min_build_area"], "--max-price", opts["max_price"],
           "--bedrooms", opts["bedrooms"], "--delay", opts["delay"],
           "--workers", opts["workers"], "--list-delay", opts["list_delay"],
           "-o", os.path.join(HERE, out_csv)]
    if opts.get("trust_cache") != "on":
        cmd.append("--no-trust-cache")
    with _state_lock:
        state.update(status="running", phase="starting", done=0, total=0,
                     pct=0.0, mode=mode, csv=out_csv, location=location)
    # Durable per-run log: the same lines as the live log, verbatim, so a
    # crashed or stopped scan still leaves a file behind. A logging failure
    # must never break the scan itself.
    log_path = scan_log_path(mode, location)
    prune_scan_logs()
    try:
        log_fh = open(log_path, "a", encoding="utf-8") if log_path else None
    except OSError:
        log_fh = None

    def tee(msg):
        log(msg)
        if log_fh is not None:
            try:
                log_fh.write(msg + "\n")
            except (OSError, ValueError):
                pass

    tee("$ " + " ".join(cmd))
    try:
        _proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, bufsize=1, cwd=HERE)
        if started is not None:
            started.set()          # the run exists; /api/run may answer 200
        result = {}
        for line in _proc.stdout:
            line = line.rstrip("\n")
            tee(line)
            m = re.match(r"PROGRESS (\d+) (\d+) (\S+)", line)
            if m:
                set_progress(int(m.group(1)), int(m.group(2)), m.group(3))
            m2 = re.match(r"RESULT matched=(\d+) new=(\d+) changed=(\d+) same=(\d+) "
                          r"(?:adopted=(\d+) )?removed=(\d+)(?: dup=(\d+))? csv=(.+)", line)
            if m2:
                result = {"matched": int(m2.group(1)), "new": int(m2.group(2)),
                          "changed": int(m2.group(3)), "same": int(m2.group(4)),
                          "adopted": int(m2.group(5) or 0),
                          "removed": int(m2.group(6)), "dup": int(m2.group(7) or 0),
                          "csv": os.path.basename(m2.group(8)),
                          "mode": mode, "location": location}
        _proc.wait()
        rc = _proc.returncode
    except Exception as e:  # noqa: BLE001
        tee(f"[app-err] {e!r}")
        rc = 1
        result = {}
    finally:
        _proc = None
        if started is not None:
            started.set()          # also unblock the caller when spawning failed
    with _state_lock:
        state["status"] = "idle"
        state["phase"] = "done" if rc == 0 else f"failed (rc={rc})"
        if rc == 0:
            state["pct"] = 100.0
        if result:
            state["last"] = result
    tee(f"[app] scan finished rc={rc}")
    if log_fh is not None:
        try:
            log_fh.close()
        except (OSError, ValueError):
            pass


# ---------------- url check: upload / run / download ----------------
# url_check.py is driven as a CHILD PROCESS, exactly like run_scan drives the
# scraper: importing it would pull requests/bs4 into a stdlib-only app.py.
# Everything below is therefore duplicated from url_check.py on purpose (its URL
# column spellings, the F7 dated-output rule) — keep the two in sync.

def url_check_script():
    """Absolute path of url_check.py.

    The module constant wins when it was overridden (a test pointing it at a
    temp tree); otherwise the path is re-derived from HERE so a test that only
    relocates HERE still gets a temp-tree path.
    """
    if URL_CHECK != os.path.join(_HERE_AT_IMPORT, "url_check.py"):
        return URL_CHECK
    return os.path.join(HERE, "url_check.py")


def output_dir():
    return os.path.join(HERE, "Output")


def upload_dir():
    """Staging dir for uploaded CSVs: <HERE>/Output/.uploads/.

    A dot-name inside Output: /api/status lists Output's *.csv entries
    non-recursively and skips dot-entries, and /csv/<name> only ever serves
    Output's top level, so a staged input can never appear as a public file.
    """
    return os.path.join(output_dir(), UPLOAD_DIRNAME)


def list_output_csvs(today_only=False):
    """Names of Output/*.csv (top level only, dot-entries skipped).

    With today_only=True only files whose creation timestamp falls on
    today's local date are returned, so the Results list on the scanner
    page shows just this run-day's output.

    "Created" is st_birthtime where the platform exposes it (macOS) and
    st_ctime everywhere else. Ascending sorted order, and never raises: a
    directory we cannot list gives []; an entry that vanishes or becomes
    unstattable between listing and stat is skipped rather than fatal.
    """
    directory = output_dir()
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    # One "today" for the whole call, so a scan straddling midnight cannot
    # split its own Results list across two days.
    today = datetime.now().date() if today_only else None
    out = []
    for name in names:
        if not name.endswith(".csv") or name.startswith("."):
            continue
        if today is not None:
            try:
                st = os.stat(os.path.join(directory, name))
                stamp = _created_stamp(st)
                if datetime.fromtimestamp(stamp).date() != today:
                    continue
            except (OSError, ValueError, OverflowError):
                continue       # vanished, unreadable, or bogus timestamp
        out.append(name)
    return out


def _created_stamp(st):
    """The creation stamp list_output_csvs judges "today" by.

    st_birthtime where the platform exposes it (macOS), st_ctime everywhere
    else — one rule, shared so both agree on what a "today" file is.
    """
    return getattr(st, "st_birthtime", st.st_ctime)


def _stamp_text(epoch):
    """`epoch` seconds as local 'YYYY-MM-DD HH:MM:SS' ("" if unbilable)."""
    try:
        return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, ValueError, OverflowError):
        return ""


def output_file_entries():
    """Metadata for EVERY Output/*.csv, newest modification first.

    The name set comes from list_output_csvs() (top level only, dot-entries
    skipped) and "today" is judged with the very same creation stamp, so the
    /files page and the scanner page's Results list can never disagree about
    which files are today's. Never raises: an entry that vanishes or turns
    unstattable between the listing and the stat is skipped, so /api/files
    reports what it could read instead of failing the whole response.
    """
    directory = output_dir()
    today = datetime.now().date()
    rows = []
    for name in list_output_csvs():
        try:
            st = os.stat(os.path.join(directory, name))
            created = _created_stamp(st)
            is_today = datetime.fromtimestamp(created).date() == today
        except (OSError, ValueError, OverflowError):
            continue                    # vanished, unreadable, or bogus timestamp
        rows.append((st.st_mtime, {
            "name": name,
            "size": int(st.st_size),
            "modified": _stamp_text(st.st_mtime),
            "created": _stamp_text(created),
            "today": is_today,
        }))
    rows.sort(key=lambda row: row[0], reverse=True)   # newest first, ties keep name order
    return [entry for _mtime, entry in rows]


def dated_urlcheck_output(base=None, now=None):
    """Dated result path <Output>/url_check_MM_DD_NN.csv (max+1, no gap-fill).

    Same rule as scrape_591.dated_diff_output (F7) / url_check.dated_output:
    MM_DD is the zero-padded local date, NN is one more than the highest NN
    already present for today, and no year appears. Written locally so the app
    never has to import the scraper or the checker.
    """
    base_path = base or os.path.join(HERE, URLCHECK_BASE)
    today = now or datetime.now()
    directory = os.path.dirname(base_path) or "."
    os.makedirs(directory, exist_ok=True)
    stem = os.path.splitext(os.path.basename(base_path))[0] or "url_check"
    prefix = f"{stem}_{today:%m_%d}_"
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


def normalize_delay(value):
    """Delay in seconds as the string handed to `url_check.py --delay`.

    Returns "" for anything unusable, so callers can answer 400. A missing
    delay means the default (URLCHECK_DEFAULT_DELAY); a supplied one is passed
    through verbatim (just stripped) so the user sees their own value echoed.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return URLCHECK_DEFAULT_DELAY
    text = str(value).strip()
    try:
        seconds = float(text)
    except (TypeError, ValueError):
        return ""
    if seconds != seconds or not (0.0 <= seconds <= MAX_DELAY_SECONDS):
        return ""                                  # NaN or out of range
    return text


def _uc_unlocked():
    """`state['urlcheck']`, created on demand; caller must hold _state_lock."""
    return state.setdefault("urlcheck", new_urlcheck_state())


def urlcheck_state():
    """Snapshot of the url-check state (see /api/status)."""
    with _state_lock:
        return dict(_uc_unlocked())


def busy_reason():
    """Why the single runner slot is taken ('' when it is free).

    A scan and a URL check share that slot — one child process at a time, as
    the runner has always behaved. The scan's own flag stays
    `state['status'] == 'running'` (set by run_scan, and settable by hand by
    older clients/tests), so the F4/F10 contract is unchanged.
    """
    with _state_lock:
        if state.get("status") == "running":
            return "a scan is already running"
        uc = state.get("urlcheck")
        if isinstance(uc, dict) and uc.get("status") == "running":
            return "a URL check is already running"
    return ""


def _norm_header(key):
    return (str(key).lstrip("\ufeff").strip().lower()
            .replace(" ", "").replace("_", ""))


def csv_url_column(header):
    """Name of the source-URL column in `header`, or None when it has none.

    Mirrors url_check.row_url's lookup: the documented spellings in priority
    order, then a normalised fallback (sourceurl / url).
    """
    names = [str(h).lstrip("\ufeff") for h in header]
    for cand in URL_COLS:
        if cand in names:
            return cand
    for name in names:
        if _norm_header(name) in _URL_NORM:
            return name
    return None


def inspect_csv(text):
    """(data-row count, url column) for a decoded CSV.

    Blank lines are not rows; the header itself never counts. An empty file
    yields (0, None), which callers reject as "no URL column".
    """
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration:
        return 0, None
    rows = 0
    for row in reader:
        if any(str(cell).strip() for cell in row):
            rows += 1
    return rows, csv_url_column(header)


def decode_csv(data):
    """Decode uploaded bytes as CSV text, or None when it is not text.

    utf-8 (BOM tolerated) first, then the legacy Big5 flavours url_check's
    own CSVs may carry; a NUL byte anywhere means binary, not a CSV.
    """
    if b"\x00" in data[:8192]:
        return None
    for enc in ("utf-8-sig", "utf-8", "cp950", "big5", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


def safe_upload_name(filename, now=None):
    """Traversal-proof, timestamped basename for a staged upload.

    The client's filename contributes its stem only, re-encoded to
    [A-Za-z0-9._-] and never used as a path, so "../../etc/passwd",
    "..\\..\\x.csv" and absolute names all collapse to one safe name inside
    Output/.uploads/.
    """
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S_%f")
    name = os.path.basename(str(filename or "").replace("\\", "/")).strip()
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).lstrip(".")
    if len(name) > 60:
        name = name[-60:]                  # keep the tail (stem + extension)
    if not name:
        name = "upload.csv"
    if not name.lower().endswith(".csv"):
        name += ".csv"
    return f"upload_{stamp}_{name}"


def stage_upload(filename, data):
    """Write `data` into Output/.uploads/ under a safe name; return the path."""
    os.makedirs(upload_dir(), exist_ok=True)
    path = os.path.join(upload_dir(), safe_upload_name(filename))
    with open(path, "wb") as f:
        f.write(data)
    return path


def parse_multipart(body, boundary):
    """Minimal multipart/form-data parser -> (fields, files).

    fields: {name: str}; files: {name: {filename, content_type, data}}.
    Hand-rolled because cgi.FieldStorage was removed in Python 3.13 and this
    app is stdlib-only; tolerant of CRLF-less hand-built bodies.
    """
    fields, files = {}, {}
    if not boundary:
        return fields, files
    delim = b"--" + boundary.encode("utf-8", "replace")
    for chunk in body.split(delim)[1:]:
        if chunk.startswith(b"--"):
            break                                   # closing delimiter
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        elif chunk.startswith(b"\n"):
            chunk = chunk[1:]
        if chunk.endswith(b"\r\n"):
            chunk = chunk[:-2]                       # only the part terminator
        elif chunk.endswith(b"\n"):
            chunk = chunk[:-1]
        head, sep, data = chunk.partition(b"\r\n\r\n")
        if not sep:
            head, sep, data = chunk.partition(b"\n\n")
        if not sep:
            continue                                # preamble / malformed part
        name = filename = None
        ctype = ""
        for line in re.split(r"\r?\n", head.decode("utf-8", "replace")):
            key, _, val = line.partition(":")
            key, val = key.strip().lower(), val.strip()
            if key == "content-disposition":
                for token in val.split(";")[1:]:
                    k, _, v = token.partition("=")
                    k, v = k.strip().lower(), v.strip().strip('"')
                    if k == "name":
                        name = v
                    elif k == "filename":
                        filename = v
            elif key == "content-type":
                ctype = val
        if not name:
            continue
        if filename is None:
            fields[name] = data.decode("utf-8", "replace")
        else:
            files[name] = {"filename": filename, "content_type": ctype, "data": data}
    return fields, files


def run_urlcheck(staged=None, out_csv=None, delay=None):
    """Worker thread: run url_check.py on the staged CSV, stream its output.

    On rc 0 the `checked=N gone=G errors=E` summary becomes
    state['urlcheck']['last']; a failure leaves the state 'failed' together
    with a log tail, and never invents numbers. The three arguments are filled
    in from state when omitted, so a caller (or a test) can just say
    run_urlcheck().
    """
    global _proc
    with _state_lock:
        uc = _uc_unlocked()
        staged = staged or uc.get("staged")
        out_csv = out_csv or dated_urlcheck_output()
        delay = normalize_delay(delay) or URLCHECK_DEFAULT_DELAY
        uc["status"] = "running"
    if not staged:
        with _state_lock:
            _uc_unlocked().update(status="failed",
                                  error="no CSV uploaded yet — nothing to check")
        log("[app-err] url check has no staged CSV")
        return
    cmd = [sys.executable, "-u", url_check_script(), staged, "-o", out_csv,
           "--delay", str(delay)]
    log("$ " + " ".join(cmd))
    result = {}
    tail = []
    try:
        _proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, bufsize=1, cwd=HERE)
        for line in _proc.stdout:
            line = line.rstrip("\n")
            log(line)                             # live log, same as a scan
            tail.append(line)
            del tail[:-LOG_TAIL_LINES]
            m = re.search(r"checked=(\d+)\s+gone=(\d+)\s+errors=(\d+)", line)
            if m:
                result = {"checked": int(m.group(1)), "gone": int(m.group(2)),
                          "errors": int(m.group(3)), "csv": os.path.basename(out_csv)}
        _proc.wait()
        rc = _proc.returncode
    except Exception as e:  # noqa: BLE001
        log(f"[app-err] {e!r}")
        tail.append(f"[app-err] {e!r}")
        rc = 1
    finally:
        _proc = None
    with _state_lock:
        uc = _uc_unlocked()
        uc["status"] = "done" if rc == 0 else "failed"
        uc["log"] = list(tail)
        if rc == 0:
            uc["error"] = ""
            uc["csv"] = os.path.basename(out_csv)
            uc["last"] = result or {"checked": uc.get("rows", 0), "gone": 0,
                                    "errors": 0, "csv": os.path.basename(out_csv)}
        else:
            uc["error"] = f"url_check.py failed (rc={rc}) — see the log tail"
    log(f"[app] url check finished rc={rc}")


# ---------------- pages ----------------
# Three pages over the runner: `/` runs the scanner, `/urlcheck` runs the URL
# checker, `/files` lists every CSV ever written to Output/. The two runner
# pages poll the SAME /api/status, so either one shows whatever the single
# shared runner slot is doing (a scan and a URL check both hold it); the file
# list polls /api/files instead. Same CSS as before, still stdlib-only, still
# no build step.

_CSS = """
body{font-family:system-ui,sans-serif;max-width:900px;margin:2em auto;padding:0 1em;color:#222}
h1{font-size:1.4em}.row{display:flex;gap:.6em;flex-wrap:wrap;margin:.6em 0}
label{font-size:.85em;display:flex;flex-direction:column;gap:.2em}
input{padding:.4em;font-size:1em;width:9em}
select{padding:.4em;font-size:1em;max-width:22em}
button{padding:.6em 1.2em;font-size:1em;cursor:pointer}
.nav{display:flex;gap:1.2em;margin:0 0 1.2em;padding-bottom:.5em;border-bottom:1px solid #ddd}
.nav a{text-decoration:none;color:#2a7de1;font-size:.95em}
.nav a.on{font-weight:bold;color:#222}
.small{font-size:.8em}
.resHead{display:flex;align-items:baseline;gap:.6em}
.today{color:#2a8f4e;font-weight:bold;font-size:.8em;margin-left:.4em}
#allFiles{border-collapse:collapse;width:100%;font-size:.9em}
#allFiles th,#allFiles td{border-bottom:1px solid #ddd;padding:.35em .5em;text-align:left}
#allFiles th{font-size:.95em}
/* sortable headers (see FILES_SORT in FILES_JS): pointer + hover, and the
   active one is tinted/bolded via its own aria-sort attribute */
#allFiles th[data-sort]{cursor:pointer;user-select:none;-webkit-user-select:none}
#allFiles th[data-sort]:hover{color:#2a7de1;background:#f4f8fd}
#allFiles th[aria-sort]{color:#2a7de1;font-weight:bold}
#allFiles th[data-sort]:focus{outline:2px solid #2a7de1;outline-offset:-2px}
#diffBtn{background:#2a7de1;color:#fff;border:0}#fullBtn{background:#c33;color:#fff;border:0}
#stopBtn{background:#666;color:#fff;border:0}
#ucUploadBtn{background:#2a8f4e;color:#fff;border:0}
#ucRunBtn{background:#8a5a00;color:#fff;border:0}
#ucStatus,#ucResult,#ucNotice,#scanState{font-size:.9em;margin:.4em 0}
#barWrap{background:#eee;border-radius:6px;overflow:hidden;margin:.6em 0}
#bar{height:22px;width:0%;background:#2a7de1;text-align:center;color:#fff;font-size:.8em;line-height:22px}
#log{background:#111;color:#ddd;padding:1em;height:300px;overflow-y:scroll;white-space:pre-wrap;font-size:.8em}
#ucLog{background:#111;color:#ddd;padding:1em;height:160px;overflow-y:scroll;white-space:pre-wrap;font-size:.8em}
#summary{margin:.6em 0;font-weight:bold}
.note{font-size:.85em;color:#555}
"""

NAV_ITEMS = (("/", "Scanner"), ("/urlcheck", "URL check"), ("/files", "All files"))


def nav_html(active):
    """Top bar linking the pages; the current one (given by path) is .on."""
    return ('<nav class="nav">' + "".join(
        '<a href="%s"%s>%s</a>' % (href, ' class="on"' if href == active else "", text)
        for href, text in NAV_ITEMS) + "</nav>")


def page_html(active, body, script):
    """Assemble one page: shared head/CSS/nav, its own body and script.

    `active` is the page's own path: it titles the page and marks the nav entry.
    """
    title = dict(NAV_ITEMS).get(active, active)
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
            '<title>591 Scraper Runner — %s</title>\n<style>%s</style></head><body>\n'
            '<h1>591 Rent Scraper — runner</h1>\n%s\n%s\n<script>%s</script></body></html>\n'
            % (htmlmod.escape(title), _CSS, nav_html(active), body, script))


# ---- page 1: the scanner (`/`) ----
SCANNER_BODY = """<div class="row">
<label>Location<select id="location" onchange="setLocation(this.value)">
__LOCATION_OPTIONS__
</select></label>
<label>Sections<input id="sections" value="__SECTIONS__"></label>
<label>Radius km<input id="radius" value="__RADIUS__"></label>
<label>Min build ping<input id="min_build_area" value="__MIN_BUILD_AREA__"></label>
<label>Max price NTD<input id="max_price" value="__MAX_PRICE__"></label>
<label>Bedrooms<input id="bedrooms" value="__BEDROOMS__"></label>
<label>Delay s<input id="delay" value="__DELAY__"></label>
<label>Workers<input id="workers" value="__WORKERS__"></label>
<label>List delay s<input id="list_delay" value="__LIST_DELAY__"></label>
<label>Trust cache<input id="trust_cache" type="checkbox"__TRUST_CHECKED__ style="width:auto"></label>
</div>
<div class="row">
<button id="diffBtn" onclick="start('diff')">Diff scan (new/changed only)</button>
<button id="fullBtn" onclick="startFull()">Full scan (clears DB!)</button>
<button id="stopBtn" onclick="stop()">Stop</button>
</div>
<div id="barWrap"><div id="bar">0%</div></div>
<div id="phase">idle</div>
<div id="summary"></div>
<div id="ucNotice"></div>
<h3>Live log</h3><div id="log"></div>
<div class="resHead"><h3>Results</h3> <a class="small" href="/files">All Files</a></div><div id="files"></div>
"""

SCANNER_JS = r"""const LOCS=__LOCATION_PRESETS__;   // {code:{label,sections,radius,...}} from app.py
function setLocation(code){
  // Switching location swaps in that location's sections + filter presets.
  // (A manually-edited field is overwritten only when the selector changes.)
  if(LOCS[code]){
    document.getElementById('sections').value=LOCS[code].sections;
    document.getElementById('radius').value=LOCS[code].radius;
    document.getElementById('min_build_area').value=LOCS[code].min_build_area;
    document.getElementById('max_price').value=LOCS[code].max_price;
    document.getElementById('bedrooms').value=LOCS[code].bedrooms;
  }
}
async function start(mode){
  const o={location:val('location'),sections:val('sections'),radius:val('radius'),
           min_build_area:val('min_build_area'),
           max_price:val('max_price'),bedrooms:val('bedrooms'),delay:val('delay'),
           workers:val('workers'),list_delay:val('list_delay'),
           trust_cache:document.getElementById('trust_cache').checked?'on':'off'};
  const r=await fetch('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({mode,...o})});
  if(!r.ok) alert('Could not start: '+await r.text());
}
function startFull(){
  const code=val('location');
  if(confirm('Full scan CLEARS the tracker DB for '+code+
             ' and rescans everything. Continue?')) start('full');
}
async function stop(){await fetch('/api/stop',{method:'POST'});}
function val(id){return document.getElementById(id).value;}
function renderUrlcheck(uc){
  // The URL check shares the one runner slot with the scanner, so say what it
  // is doing here and hold the two scan buttons while it holds the slot (the
  // server would answer 409 anyway).
  if(!uc) uc={};
  const n=document.getElementById('ucNotice');
  const busy=uc.status==='running';
  document.getElementById('diffBtn').disabled=busy;
  document.getElementById('fullBtn').disabled=busy;
  if(busy) n.textContent='a URL check is running — scans are blocked until it finishes (see the URL check page)';
  else if(uc.status==='failed') n.textContent='the last URL check failed: '+(uc.error||'rc!=0')+' (see the URL check page)';
  else if(uc.last&&uc.last.csv) n.textContent='last URL check: checked='+uc.last.checked+
    ' gone='+uc.last.gone+' errors='+uc.last.errors+' → '+uc.last.csv;
  else n.textContent='';
}
async function poll(){
  const s=await (await fetch('/api/status')).json();
  document.getElementById('bar').style.width=s.pct+'%';
  document.getElementById('bar').textContent=s.pct+'%';
  document.getElementById('phase').textContent=s.status+' — '+s.phase+
    (s.total?` (${s.done}/${s.total})`:'')+' · location: '+(s.location||'TPE');
  const lg=document.getElementById('log');
  lg.textContent=s.log.join('\n'); lg.scrollTop=lg.scrollHeight;
  if(s.last){const L=s.last;
    document.getElementById('summary').textContent=
    `Last ${L.mode} scan [${L.location||s.location||'TPE'}]: matched=${L.matched} new=${L.new} changed=${L.changed} adopted=${L.adopted||0} removed=${L.removed} dup=${L.dup||0} → ${L.csv}`;}
  renderUrlcheck(s.urlcheck);
  document.getElementById('files').innerHTML=s.files.map(f=>
    `<div><a href="/csv/${f}">${f}</a></div>`).join('');
}
setInterval(poll,1000); poll();
"""

# ---- page 2: the URL check (`/urlcheck`) ----
URLCHECK_BODY = """<div id="scanState">scanner: idle</div>
<div class="row">
<label>CSV to check<input type="file" id="ucFile" accept=".csv,text/csv" style="width:20em"></label>
<label>Delay s<input id="ucDelay" value="__URLCHECK_DELAY__" style="width:5em"></label>
<button id="ucUploadBtn" onclick="ucUpload()">Upload CSV</button>
<button id="ucRunBtn" onclick="ucRun()" disabled>Run URL check</button>
</div>
<div id="ucStatus">no CSV uploaded yet</div>
<div id="ucResult"></div>
<p class="note">The URL check reads whichever CSV you upload, so there is
nothing to configure here beyond the delay. A scan and a URL check share one
runner slot: whichever is running blocks the other until it finishes.</p>
<h3>Live log</h3><div id="log"></div>
<h3>URL check log tail</h3><div id="ucLog"></div>
"""

URLCHECK_JS = r"""let UC_STAGED='';            // mirrors state.urlcheck.staged after a page reload
let SCAN_BUSY=false, UC_BUSY=false;   // the one runner slot, shared with the scanner
function ucStatus(text){document.getElementById('ucStatus').textContent=text;}
function busyReason(){
  if(UC_BUSY) return 'a URL check is already running';
  if(SCAN_BUSY) return 'a scan is already running';
  return '';
}
async function ucUpload(){
  const inp=document.getElementById('ucFile');
  const f=inp.files&&inp.files[0];
  if(!f){ucStatus('pick a .csv file first');return;}
  ucStatus('uploading '+f.name+' …');
  const fd=new FormData(); fd.append('file',f,f.name);
  const r=await fetch('/api/urlcheck/upload',{method:'POST',body:fd});
  const t=await r.text();
  if(!r.ok){ucStatus('upload failed: '+t);return;}
  const j=JSON.parse(t);
  UC_STAGED=j.staged||'';
  const busy=busyReason();
  document.getElementById('ucRunBtn').disabled=!!busy||!UC_STAGED;   // run only after a good upload
  ucStatus('staged '+UC_STAGED+' — '+j.rows+' rows'+
           (busy?', but the runner is busy right now':', ready to run'));
}
async function ucRun(){
  if(!UC_STAGED){ucStatus('upload a CSV first');return;}   // upload before run
  const busy=busyReason();
  if(busy){ucStatus('could not start: '+busy);return;}
  const r=await fetch('/api/urlcheck/run',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({delay:document.getElementById('ucDelay').value})});
  const t=await r.text();
  ucStatus(r.ok?'URL check started':('could not start: '+t));
}
function renderUrlcheck(uc){
  if(!uc) uc={};
  if(UC_STAGED!==(uc.staged||'')) UC_STAGED=uc.staged||'';   // server is authoritative
  UC_BUSY=uc.status==='running';
  document.getElementById('ucRunBtn').disabled=!!busyReason()||!UC_STAGED;
  if(UC_BUSY) ucStatus('URL check running …');
  else if(SCAN_BUSY) ucStatus('a scan is in progress — the runner is busy, try again when it finishes');
  else if(uc.status==='failed') ucStatus('URL check failed: '+(uc.error||'rc!=0'));
  else if(UC_STAGED) ucStatus('staged '+UC_STAGED.split('/').pop()+' — '+(uc.rows||0)+' rows, ready to run');
  else ucStatus('no CSV uploaded yet');
  const L=uc.last;
  document.getElementById('ucResult').innerHTML=(L&&L.csv)
    ? 'last: checked='+L.checked+' gone='+L.gone+' errors='+L.errors+
      ' &rarr; <a href="/csv/'+encodeURIComponent(L.csv)+'">'+L.csv+'</a>'
    : '';
  const tl=document.getElementById('ucLog');
  tl.textContent=(uc.log||[]).join('\n'); tl.scrollTop=tl.scrollHeight;
}
async function poll(){
  const s=await (await fetch('/api/status')).json();   // same status the scanner page reads
  SCAN_BUSY=s.status==='running';
  document.getElementById('scanState').textContent='scanner: '+s.status+' — '+s.phase+
    (s.total?` (${s.done}/${s.total})`:'');
  const lg=document.getElementById('log');
  lg.textContent=s.log.join('\n'); lg.scrollTop=lg.scrollHeight;
  renderUrlcheck(s.urlcheck);
}
setInterval(poll,1000); poll();
"""

def build_scanner_page(settings=None):
    """The scanner page with the selector/inputs seeded from `settings`.

    Settings saved by the last run are used by default, so a reload / new
    browser / restarted app opens with the values that run actually used.
    Everything is HTML-escaped: the values originate in a text input and
    round-trip through settings.json, so they must never be able to break out
    of an attribute.
    """
    settings = settings or load_settings()
    page = page_html("/", SCANNER_BODY, SCANNER_JS)
    page = (page
            .replace("__LOCATION_OPTIONS__", "\n".join(
                '<option value="%s"%s>%s</option>' % (
                    htmlmod.escape(code),
                    " selected" if code == settings["location"] else "",
                    htmlmod.escape(loc["label"]))
                for code, loc in sorted(LOCATIONS.items())))
            .replace("__LOCATION_PRESETS__", json.dumps(
                {c: {"label": l["label"], "sections": l["sections"],
                     "radius": l.get("radius", DEFAULTS["radius"]),
                     "min_build_area": l.get("min_build_area", DEFAULTS["min_build_area"]),
                     "max_price": l.get("max_price", DEFAULTS["max_price"]),
                     "bedrooms": l.get("bedrooms", DEFAULTS["bedrooms"])}
                 for c, l in LOCATIONS.items()})))
    for key, token in (("sections", "__SECTIONS__"), ("radius", "__RADIUS__"),
                       ("min_build_area", "__MIN_BUILD_AREA__"),
                       ("max_price", "__MAX_PRICE__"), ("bedrooms", "__BEDROOMS__"),
                       ("delay", "__DELAY__"), ("workers", "__WORKERS__"),
                       ("list_delay", "__LIST_DELAY__")):
        page = page.replace(token, htmlmod.escape(settings[key], quote=True))
    return page.replace("__TRUST_CHECKED__",
                        " checked" if settings["trust_cache"] == "on" else "")


SETTINGS = load_settings()
state["location"] = SETTINGS["location"]      # status line matches the form
PAGE = build_scanner_page(SETTINGS)

# The URL-check page needs none of that: it has no location selector, only the
# delay default.
URLCHECK_PAGE = (page_html("/urlcheck", URLCHECK_BODY, URLCHECK_JS)
                 .replace("__URLCHECK_DELAY__", htmlmod.escape(URLCHECK_DEFAULT_DELAY, quote=True)))

# ---- page 3: every CSV ever written (`/files`) ----
# A read-only listing over /api/files. It never inlines a filename into markup:
# every cell is built with createElement/textContent, because the names come
# off the filesystem and a name containing < or " must not be able to break the
# page (or inject markup into it). The four headers are click-to-sort controls
# (data-sort + tabindex so they are keyboard reachable); the sort itself is
# client-side over the payload /api/files already returned, so the server needs
# no query params and the 5s re-poll never fights the user's chosen order.
FILES_BODY = """<div id="filesSummary">loading …</div>
<table id="allFiles">
<thead><tr><th data-sort="name" tabindex="0" title="click to sort">File</th><th data-sort="size" tabindex="0" title="click to sort">Size</th><th data-sort="modified" tabindex="0" title="click to sort" aria-sort="descending">Modified</th><th data-sort="created" tabindex="0" title="click to sort">Created</th></tr></thead>
<tbody id="filesBody"></tbody>
</table>
<p class="note">Every CSV in Output/ &mdash; newest first until you sort it. Click a
column header to sort by it, click it again to flip direction. The scanner
page's Results list shows only today's files; this page keeps them all, and
every name downloads through /csv/&lt;name&gt;.</p>
"""

FILES_JS = r"""// Sort state is script-level, not per-poll: the 5s re-fetch rebuilds the rows
// but must NOT reset the column the user picked. The default (modified,
// descending) is exactly the order the server already sends, so the first
// render looks the same as it did before the headers became clickable.
const FILES_SORT={key:'modified',dir:-1};        // dir: -1 descending, 1 ascending
const FILES_COLS={name:'File',size:'Size',modified:'Modified',created:'Created'};
const FILES_UP='▲', FILES_DOWN='▼';   // in the header text: up = ascending
let FILES_LAST={files:[],count:0,today_count:0};   // last /api/files payload

function fmtSize(bytes){
  if(typeof bytes!=='number'||isNaN(bytes)||bytes<0) return '';
  const u=['B','KB','MB','GB']; let v=bytes, i=0;
  while(v>=1024&&i<u.length-1){v/=1024;i++;}
  return (i?v.toFixed(1):String(v))+' '+u[i];
}
function sortVal(f,key){
  // Guarded on purpose: a partial payload (missing or undefined field) must
  // never throw inside sort() and kill the whole render loop.
  if(!f) return key==='size'?0:'';
  const v=f[key];
  if(key==='size') return (typeof v==='number'&&isFinite(v))?v:0;   // raw bytes
  return v==null?'':String(v);            // name / modified / created
}
function cmpName(a,b){
  // Plain string compare, case-insensitive first so A.csv and b.csv order
  // predictably, then case-sensitive as the tiebreak.
  const la=a.toLowerCase(), lb=b.toLowerCase();
  if(la<lb) return -1;
  if(la>lb) return 1;
  if(a<b) return -1;
  if(a>b) return 1;
  return 0;
}
function cmpFiles(a,b){
  const k=FILES_SORT.key;
  const x=sortVal(a,k), y=sortVal(b,k);
  let c;
  if(k==='size') c=(x<y?-1:x>y?1:0);                 // numeric on raw bytes, so
                                                     // 10 B sorts before 9 B
  else if(k==='name') c=cmpName(x,y);
  else c=(x<y?-1:x>y?1:0);   // fixed-width zero-padded stamps: string compare
                             // IS chronological, so no new Date() parsing
  if(c) return c*FILES_SORT.dir;
  return cmpName(sortVal(a,'name'),sortVal(b,'name'));   // stable: ties on name
}
function sortBy(key){
  if(FILES_SORT.key===key) FILES_SORT.dir=-FILES_SORT.dir;   // same col -> flip
  else {FILES_SORT.key=key; FILES_SORT.dir=1;}              // new col -> asc
  render();
}
function renderHeads(){
  // Marker + aria-sort live on the th itself, written with textContent (the
  // header labels are literals, but the rule stays "never innerHTML here").
  for(const th of document.querySelectorAll('#allFiles th')){
    const k=th.getAttribute('data-sort');
    if(!k) continue;
    const on=k===FILES_SORT.key;
    th.textContent=(FILES_COLS[k]||k)+(on?' '+(FILES_SORT.dir>0?FILES_UP:FILES_DOWN):'');
    if(on) th.setAttribute('aria-sort',FILES_SORT.dir>0?'ascending':'descending');
    else th.removeAttribute('aria-sort');
  }
}
function render(){
  const files=(FILES_LAST.files||[]).slice().sort(cmpFiles);   // copy: don't
                                         // reorder the payload in place
  renderHeads();
  const body=document.getElementById('filesBody');
  body.textContent='';
  for(const f of files){
    const tr=document.createElement('tr');
    const name=cell(tr, '');
    const a=document.createElement('a');
    a.href='/csv/'+encodeURIComponent(f.name||'');
    a.textContent=f.name||'';
    name.appendChild(a);
    if(f.today){const tag=document.createElement('span');   // "today" marker
      tag.className='today'; tag.textContent='today'; name.appendChild(tag);}
    cell(tr, fmtSize(f.size));
    cell(tr, f.modified);
    cell(tr, f.created);
    body.appendChild(tr);
  }
  document.getElementById('filesSummary').textContent=
    (FILES_LAST.count||files.length)+' CSV files · '+(FILES_LAST.today_count||0)+
    ' from today — sorted by '+(FILES_COLS[FILES_SORT.key]||FILES_SORT.key)+
    ' ('+(FILES_SORT.dir>0?'ascending':'descending')+').';
}
function cell(tr, text, cls){
  // textContent, never innerHTML: the name comes from the filesystem
  const td=document.createElement('td');
  td.textContent=(text==null?'':String(text));
  if(cls) td.className=cls;
  tr.appendChild(td);
  return td;
}
function initSort(){
  for(const th of document.querySelectorAll('#allFiles th[data-sort]')){
    th.addEventListener('click',()=>sortBy(th.getAttribute('data-sort')));
    th.addEventListener('keydown',(e)=>{                    // Enter/Space too
      if(e.key==='Enter'||e.key===' '||e.key==='Spacebar'){
        e.preventDefault(); sortBy(th.getAttribute('data-sort'));
      }
    });
  }
  renderHeads();
}
async function poll(){
  let d;
  try{d=await (await fetch('/api/files')).json();}
  catch(e){document.getElementById('filesSummary').textContent='could not load the file list — retrying'; return;}
  FILES_LAST={files:(d&&d.files)||[], count:d&&d.count||0,
              today_count:d&&d.today_count||0};
  render();
}
initSort(); setInterval(poll,5000); poll();
"""

FILES_PAGE = page_html("/files", FILES_BODY, FILES_JS)


class Handler(BaseHTTPRequestHandler):
    PAGES = {"/": "PAGE", "/urlcheck": "URLCHECK_PAGE",
             "/files": "FILES_PAGE"}   # path -> module attr

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, attr):
        """Bytes of one of the page templates.

        A class attribute of that name wins over the module global, which is
        how the tests patch the served HTML (see qa_reports/f10_apptoggle_qa.py,
        which rebuilds Handler with its own PAGE).
        """
        return (getattr(self, attr, None) or globals()[attr]).encode()

    def do_GET(self):
        if self.path in self.PAGES:
            body = self._html(self.PAGES[self.path])
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/status":
            with _state_lock:
                snap = dict(state, log=list(state.get("log") or [])[-200:])
                uc = dict(state.get("urlcheck") or {})
            for key, dflt in (("status", "idle"), ("staged", None), ("rows", 0),
                              ("csv", ""), ("last", None), ("error", ""), ("log", [])):
                uc.setdefault(key, dflt)      # shape is stable even for old states
            snap["urlcheck"] = uc
            snap["files"] = list_output_csvs(today_only=True)
            self._json(snap)
        elif self.path == "/api/files":
            # Every Output/*.csv (newest first), not just today's — the /files
            # page. `today` uses the same stamp as /api/status's files list.
            files = output_file_entries()
            self._json({"files": files, "count": len(files),
                        "today_count": sum(1 for f in files if f["today"])})
        elif self.path.startswith("/csv/"):
            name = os.path.basename(urllib.parse.unquote(self.path[5:]))
            path = os.path.join(output_dir(), name)
            if not name.endswith(".csv") or not os.path.isfile(path):
                self.send_response(404)
                self.end_headers()
                return
            with open(path, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f"attachment; filename={name}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        global _proc
        if self.path == "/api/run":
            length = int(self.headers.get("Content-Length", 0))
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                self._json({"error": "bad json"}, 400)
                return
            reason = busy_reason()          # a scan or a URL check holds the slot
            if reason:
                # one runner at a time, whatever the location of the live run
                self._json({"error": reason}, 409)
                return
            location = normalize_location(data.get("location", DEFAULT_LOCATION))
            if location is None:
                self._json({"error": "location must be one of %s"
                                     % ", ".join(sorted(LOCATIONS))}, 400)
                return
            mode = data.get("mode", "diff")
            if mode not in ("full", "diff"):
                self._json({"error": "mode must be full or diff"}, 400)
                return
            # Values the page posted win; anything omitted falls back to the
            # last persisted settings, then to the factory defaults.
            saved = load_settings()
            opts = {k: str(data.get(k, saved[k])) for k in DEFAULTS}
            opts["location"] = location
            started = threading.Event()
            threading.Thread(target=run_scan, args=(mode, opts, started),
                             daemon=True).start()
            started.wait(5)      # answer 200 only once the process is spawned
            # Written after the worker is launched (the settings are the ones
            # the run uses) but still before the 200 goes out.
            if not save_settings(opts, location):
                log("[app] could not write settings.json")
            self._json({"ok": True, "mode": mode, "location": location})
        elif self.path == "/api/urlcheck/upload":
            self.urlcheck_upload()
        elif self.path == "/api/urlcheck/run":
            self.urlcheck_run()
        elif self.path == "/api/stop":
            if _proc is not None:
                _proc.terminate()
                log("[app] stop requested")
            self._json({"ok": True})
        else:
            self.send_response(404)
            self.end_headers()

    # ---- url check: upload + run ----
    def urlcheck_upload(self):
        """POST multipart/form-data (field `file`) -> stage the CSV.

        Only .csv uploads whose header carries a source-URL column are
        accepted; the body is written to Output/.uploads/ under a timestamped
        basename built from scratch, never from the client's path.
        """
        ctype = self.headers.get("Content-Type", "") or ""
        m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', ctype, re.I)
        if "multipart/form-data" not in ctype.lower() or not m:
            self._json({"error": "expected multipart/form-data with a `file` part"}, 400)
            return
        boundary = (m.group(1) or m.group(2) or "").strip()
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._json({"error": "empty upload"}, 400)
            return
        if length > MAX_UPLOAD_READ:
            # absurdly large: answer without buffering it (the body is dropped)
            self._json({"error": f"file too large (max {MAX_UPLOAD_BYTES} bytes)"}, 413)
            return
        data = self.rfile.read(length)          # read first: a 413 needs a clean reply
        if len(data) > MAX_UPLOAD_BYTES:
            self._json({"error": f"file too large (max {MAX_UPLOAD_BYTES} bytes)"}, 413)
            return
        _fields, files = parse_multipart(data, boundary)
        part = files.get("file")
        if part is None:
            self._json({"error": "no `file` part in the upload"}, 400)
            return
        filename = part["filename"]
        if not str(filename or "").lower().endswith(".csv"):
            self._json({"error": "only .csv files are accepted"}, 400)
            return
        text = decode_csv(part["data"])
        if text is None:
            self._json({"error": "that is not a CSV (binary content)"}, 400)
            return
        rows, url_col = inspect_csv(text)
        if url_col is None:
            self._json({"error": "no URL column in the header — expected one of: %s"
                                 % ", ".join(URL_COLS)}, 400)
            return
        path = stage_upload(filename, part["data"])
        with _state_lock:
            uc = _uc_unlocked()
            uc["staged"], uc["rows"] = path, rows
        self._json({"ok": True, "staged": os.path.basename(path), "rows": rows,
                    "url_column": url_col})

    def urlcheck_run(self):
        """POST {delay?} -> run url_check.py over the staged CSV."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._json({"error": "bad json"}, 400)
            return
        if not isinstance(data, dict):
            self._json({"error": "bad json"}, 400)
            return
        reason = busy_reason()           # a scan or another URL check holds the slot
        if reason:
            self._json({"error": reason}, 409)
            return
        delay = normalize_delay(data.get("delay"))
        if not delay:
            self._json({"error": "delay must be a number of seconds "
                                 f"(0-{MAX_DELAY_SECONDS:g}, default {URLCHECK_DEFAULT_DELAY})"}, 400)
            return
        with _state_lock:
            uc = _uc_unlocked()
            staged = uc.get("staged")
            if not staged or not os.path.isfile(staged):
                staged = None
            if staged is None:
                payload = {"error": "no CSV uploaded yet — POST /api/urlcheck/upload first"}
            else:
                out_csv = dated_urlcheck_output()    # before the claim: may raise
                uc["status"] = "running"             # take the shared runner slot
                uc["error"], uc["log"] = "", []
                uc["csv"] = os.path.basename(out_csv)
                payload = None
        if payload is not None:
            self._json(payload, 400)
            return
        try:
            threading.Thread(target=run_urlcheck, args=(staged, out_csv, delay),
                             daemon=True).start()
        except Exception as e:  # noqa: BLE001 — never leave the slot claimed
            with _state_lock:
                _uc_unlocked().update(status="failed", error=f"could not start: {e!r}")
            self._json({"error": f"could not start the URL check: {e!r}"}, 500)
            return
        self._json({"ok": True, "staged": os.path.basename(staged),
                    "output": os.path.basename(out_csv), "delay": delay})

    def log_message(self, *a):
        pass  # keep console clean


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address (use 0.0.0.0 to allow LAN access)")
    ap.add_argument("--open", action="store_true", help="open dashboard in browser")
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}"
    # Browser URL: 0.0.0.0 is a bind-any address, not something a browser can open.
    browse_url = url if args.host != "0.0.0.0" else f"http://127.0.0.1:{args.port}"
    print(f"591 runner app: {url}  (Ctrl+C to stop)")
    if args.host == "0.0.0.0":
        print(f"  reachable on your LAN via http://<this-machine-IP>:{args.port}")
        print("  (no authentication — anyone on the network can reach it)")
    if args.open:
        try:
            import webbrowser
            webbrowser.open(browse_url)
        except Exception as e:  # noqa: BLE001
            print(f"(could not auto-open browser: {e})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
