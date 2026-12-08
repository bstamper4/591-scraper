#!/usr/bin/env python3
"""QA F12: URL check own page /urlcheck (nav both ways, shared busy lock). Offline, temp tree."""
import sys, os, json, time, threading, tempfile, shutil
import urllib.request, urllib.error
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import subprocess
from http.server import ThreadingHTTPServer
import app as A

PASS=[]
def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}: {name} {detail}")
    if not cond:
        raise AssertionError(f"FAILED {name} {detail}")
    PASS.append(name)

tmp_base = tempfile.mkdtemp(prefix="f12_qa_")
tmp_here = os.path.join(tmp_base, "app")
tmp_out = os.path.join(tmp_here, "Output")
os.makedirs(tmp_out, exist_ok=True)
orig_HERE = A.HERE
A.HERE = tmp_here
import threading as _th
A.state = {"status": "idle", "phase": "", "done": 0, "total": 0, "pct": 0.0,
           "log": [], "last": None, "mode": "", "csv": "",
           "location": A.DEFAULT_LOCATION, "urlcheck": A.new_urlcheck_state()}
A._state_lock = _th.Lock()
A._proc = None
orig_popen = subprocess.Popen

srv = ThreadingHTTPServer(("127.0.0.1", 0), A.Handler)
port = srv.server_address[1]
t = threading.Thread(target=srv.serve_forever, daemon=True)
t.start()
time.sleep(0.2)
base = f"http://127.0.0.1:{port}"

def get(p):
    try:
        with urllib.request.urlopen(base+p) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()

def post_json(p, obj):
    data = json.dumps(obj).encode()
    req = urllib.request.Request(base+p, data=data, headers={"Content-Type":"application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()

# ---- 1. both pages HTML with shared nav both ways, active marked ----
s, h, root = get("/")
check("root-200-html", s == 200 and b"text/html" in h.get("Content-Type","").encode(), (s, h.get("Content-Type")))
s, h, uc = get("/urlcheck")
check("urlcheck-200-html", s == 200 and b"text/html" in h.get("Content-Type","").encode(), s)
for name, body in [("root", root), ("urlcheck", uc)]:
    check(f"{name}-nav-scanner", b'href="/"' in body and b"Scanner" in body, body[:500])
    check(f"{name}-nav-urlcheck", b'href="/urlcheck"' in body and b"URL check" in body, body[:800])
check("root-nav-active", b'href="/" class="on"' in root or b"class=\"on\"" in root and root.index(b'"/"') < root.index(b'"/urlcheck"'), root[:1000])
check("urlcheck-nav-active", b'href="/urlcheck" class="on"' in uc, uc[:1000])
# nav_html unit: active marks exactly one
check("nav-unit-root", A.nav_html("/").count('class="on"') == 1 and 'href="/urlcheck"' in A.nav_html("/"))
check("nav-unit-uc", A.nav_html("/urlcheck").count('class="on"') == 1 and 'href="/"' in A.nav_html("/urlcheck"))

# ---- 2. page separation ----
# / has location selector + scan buttons, no file picker / urlcheck controls
check("root-has-location", b'id="location"' in root)
check("root-has-diff", b'id="diffBtn"' in root and b"Diff scan" in root)
check("root-has-full", b'id="fullBtn"' in root)
check("root-no-filepicker", b'id="ucFile"' not in root and b'type="file"' not in root, "root must not have file picker")
check("root-no-ucrun", b'id="ucRunBtn"' not in root and b'id="ucUploadBtn"' not in root)
# /urlcheck has file picker + run, no location/scanner controls
check("uc-has-filepicker", b'id="ucFile"' in uc and b'type="file"' in uc)
check("uc-has-ucrun", b'id="ucRunBtn"' in uc and b'id="ucUploadBtn"' in uc)
check("uc-has-delay", b'id="ucDelay"' in uc)
check("uc-no-location", b'id="location"' not in uc, "urlcheck must not have location selector")
check("uc-no-scanbtn", b'id="diffBtn"' not in uc and b'id="fullBtn"' not in uc)

# ---- 3. both read SAME /api/status ----
check("root-polls-status", b"/api/status" in root, "scanner JS must poll status")
check("uc-polls-status", b"/api/status" in uc, "urlcheck JS must poll status")
s, h, st = get("/api/status")
j = json.loads(st)
check("status-has-scanner-keys", all(k in j for k in ("status","phase","pct","log","files","location","urlcheck")), list(j.keys()))
check("status-has-urlcheck", "urlcheck" in j and isinstance(j["urlcheck"], dict))
# shared runner state visible: set a marker and see it via status (both pages read same endpoint)
with A._state_lock:
    A.state["phase"] = "marker-phase-123"
    A.state["urlcheck"]["staged"] = "/tmp/marker.csv"
s, h, st2 = get("/api/status")
j2 = json.loads(st2)
check("shared-state-phase", j2["phase"] == "marker-phase-123", j2["phase"])
check("shared-state-uc", j2["urlcheck"]["staged"] == "/tmp/marker.csv")
with A._state_lock:
    A.state["phase"] = ""
    A.state["urlcheck"]["staged"] = None

# ---- 4. shared slot: 409s ----
# helper: stage a fake csv for urlcheck runs
os.makedirs(A.upload_dir(), exist_ok=True)
fake_staged = os.path.join(A.upload_dir(), "upload_test.csv")
with open(fake_staged, "w") as fh:
    fh.write("Source URL,Remove\nhttp://x,False\n")
with A._state_lock:
    A.state["status"] = "idle"
    A.state["urlcheck"] = A.new_urlcheck_state()
    A.state["urlcheck"]["staged"] = fake_staged
    A.state["urlcheck"]["rows"] = 1

class QuickPopen:
    def __init__(self, cmd, **kw):
        self.stdout = ["checked=1 gone=0 errors=0 -> x.csv\n"]
        self.returncode = 0
    def wait(self):
        return 0
subprocess.Popen = QuickPopen

# idle => both allowed (run scan in background then immediately try urlcheck? use busy flags instead for determinism)
# a) running scan => urlcheck/run 409 "a scan is already running"
with A._state_lock:
    A.state["status"] = "running"
    A.state["urlcheck"]["status"] = "idle"
s, b = post_json("/api/urlcheck/run", {"delay": "1.0"})
check("scan-blocks-urlcheck-409", s == 409 and b"a scan is already running" in b, (s, b[:150]))
# busy_reason is source of truth
check("busy-scan-msg", A.busy_reason() == "a scan is already running", A.busy_reason())
with A._state_lock:
    A.state["status"] = "idle"
# b) running URL check => /api/run 409 "a URL check is already running"
with A._state_lock:
    A.state["urlcheck"]["status"] = "running"
s, b = post_json("/api/run", {"mode": "diff"})
check("urlcheck-blocks-scan-409", s == 409 and b"a URL check is already running" in b, (s, b[:150]))
check("busy-uc-msg", A.busy_reason() == "a URL check is already running", A.busy_reason())
# c) two URL checks => 409
s, b = post_json("/api/urlcheck/run", {"delay": "1.0"})
check("urlcheck-blocks-urlcheck-409", s == 409 and b"a URL check is already running" in b, (s, b[:150]))
with A._state_lock:
    A.state["urlcheck"]["status"] = "idle"
    A.state["status"] = "idle"
check("busy-idle-empty", A.busy_reason() == "", repr(A.busy_reason()))
# d) idle => both allowed
s, b = post_json("/api/run", {"mode": "diff", "location": "TPE", "sections": "26", "radius": "2.5",
    "min_build_area": "17", "max_price": "50000", "bedrooms": "2,3", "delay": "1.2",
    "workers": "3", "list_delay": "0.8", "trust_cache": "on"})
# /api/run spawns run_scan thread with QuickPopen? run_scan uses Popen too — but QuickPopen returns instantly.
# It may set status running briefly. Accept 200.
check("idle-scan-allowed", s == 200, (s, b[:150]))
time.sleep(0.4)
with A._state_lock:
    A.state["status"] = "idle"
s, b = post_json("/api/urlcheck/run", {"delay": "1.0"})
check("idle-urlcheck-allowed", s == 200, (s, b[:150]))
time.sleep(0.5)
with A._state_lock:
    A.state["urlcheck"]["status"] = "idle"
    A.state["status"] = "idle"

# ---- 5. busy_reason single source: both handlers call it ----
import inspect as _ins
src_post = _ins.getsource(A.Handler.do_POST) + _ins.getsource(A.Handler.urlcheck_run)
check("doPOST-uses-busy", src_post.count("busy_reason()") >= 2, "both /api/run and /api/urlcheck/run must call busy_reason()")
src_busy = _ins.getsource(A.busy_reason)
check("busy-src-scan-msg", "a scan is already running" in src_busy)
check("busy-src-uc-msg", "a URL check is already running" in src_busy)

# ---- 6. 404s + stable urlcheck shape ----
for bad in ["/nope", "/urlcheck/extra", "/api/nope"]:
    s, h, bb = get(bad)
    check(f"unknown-{bad}-404", s == 404, s)
# stable shape even when state predates feature (no urlcheck key)
with A._state_lock:
    if "urlcheck" in A.state:
        del A.state["urlcheck"]
s, h, bb = get("/api/status")
uc = json.loads(bb)["urlcheck"]
for k in ("status","staged","rows","csv","last","error","log"):
    check(f"stable-shape-{k}", k in uc, list(uc.keys()))
# restore
with A._state_lock:
    A.state["urlcheck"] = A.new_urlcheck_state()

srv.shutdown()
subprocess.Popen = orig_popen
A.HERE = orig_HERE
shutil.rmtree(tmp_base, ignore_errors=True)
print(f"\nQA F12: {len(PASS)} passed")
print("ALL TESTS PASSED")
