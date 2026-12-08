#!/usr/bin/env python3
"""QA F4: runner web app. Mocked Popen, ephemeral HTTP."""
import sys, os, json, threading, time, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import subprocess
from http.server import ThreadingHTTPServer
import app as A

def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}: {name} {detail}")
    if not cond:
        raise AssertionError(f"FAILED {name} {detail}")

# 1. log cap 800
with A._state_lock:
    A.state["log"] = []
for i in range(900):
    A.log(f"line {i}")
check("log-cap-800", len(A.state["log"]) == 800, len(A.state["log"]))
with A._state_lock:
    A.state["log"] = []

# 2. set_progress
A.set_progress(5, 10, "detail")
check("progress-pct", A.state["pct"] == 50.0, A.state["pct"])
check("progress-fields", (A.state["done"], A.state["total"], A.state["phase"]) == (5, 10, "detail"))

# 3. run_scan with FakePopen
captured = {}
class FakeStdout(list):
    pass
class FakePopen:
    def __init__(self, cmd, **kw):
        captured["cmd"] = cmd
        self.stdout = ["PROGRESS 5 10 detail\n", "RESULT matched=3 new=2 changed=1 same=0 adopted=1 removed=0 csv=results_diff.csv\n"]
        self.returncode = 0
    def wait(self):
        return 0
orig_popen = subprocess.Popen
subprocess.Popen = FakePopen
try:
    opts = {"sections": "26,39,38", "radius": "2.5", "min_build_area": "17",
            "max_price": "50000", "bedrooms": "2,3", "delay": "1.2",
            "workers": "3", "list_delay": "0.8", "trust_cache": "on"}
    A.run_scan("diff", opts)
    cmd = captured["cmd"]
    check("cmd-mode", "--mode" in cmd and "diff" in cmd, cmd)
    check("cmd-out", any("results_diff.csv" in c for c in cmd), cmd)
    check("cmd-no-notrust", "--no-trust-cache" not in cmd)
    check("result-last", A.state["last"] and A.state["last"]["matched"] == 3, A.state["last"])
    check("result-adopted", A.state["last"]["adopted"] == 1)
    check("status-idle", A.state["status"] == "idle")
    # full mode + trust off
    opts2 = dict(opts, trust_cache="off")
    A.run_scan("full", opts2)
    cmd2 = captured["cmd"]
    check("cmd-full-out", any("results_2_5km.csv" in c for c in cmd2), cmd2)
    check("cmd-notrust", "--no-trust-cache" in cmd2, cmd2)
    # failing rc
    class FailPopen(FakePopen):
        def __init__(self, cmd, **kw):
            captured["cmd"] = cmd
            self.stdout = ["PROGRESS 1 10 detail\n"]
            self.returncode = 1
    subprocess.Popen = FailPopen
    A.run_scan("diff", opts)
    check("fail-phase", "failed" in A.state["phase"], A.state["phase"])
finally:
    subprocess.Popen = orig_popen
    with A._state_lock:
        A.state.update(status="idle", phase="done")

# 4. HTTP endpoints on ephemeral port
srv = ThreadingHTTPServer(("127.0.0.1", 0), A.Handler)
port = srv.server_address[1]
t = threading.Thread(target=srv.serve_forever, daemon=True)
t.start()
time.sleep(0.2)
base = f"http://127.0.0.1:{port}"
def get(p):
    with urllib.request.urlopen(base + p) as r:
        return r.status, r.read()
def post(p, data):
    req = urllib.request.Request(base + p, data=json.dumps(data).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
import urllib.error
s, body = get("/")
check("get-root", s == 200 and b"591" in body)
s, body = get("/api/status")
check("get-status", s == 200 and "pct" in json.loads(body), body[:100])
s, _ = post("/api/run", {"mode": "bad"})
check("run-bad-mode-400", s == 400, s)
with A._state_lock:
    A.state["status"] = "running"
s, _ = post("/api/run", {"mode": "diff"})
check("run-busy-409", s == 409, s)
with A._state_lock:
    A.state["status"] = "idle"
# bad json
req = urllib.request.Request(base + "/api/run", data=b"{bad", headers={"Content-Type": "application/json"}, method="POST")
try:
    with urllib.request.urlopen(req) as r:
        code = r.status
except urllib.error.HTTPError as e:
    code = e.code
check("run-bad-json-400", code == 400, code)
s, _ = post("/api/stop", {})
check("stop-200", s == 200, s)
try:
    get("/csv/../../etc/passwd")
    check("csv-traversal-404", False, "should 404")
except urllib.error.HTTPError as e:
    check("csv-traversal-404", e.code == 404, e.code)
srv.shutdown()
print("\nQA F4: ALL passed")
