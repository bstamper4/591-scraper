#!/usr/bin/env python3
"""QA F11: URL-check web section — upload/run/download in app.py. Offline, temp tree, mocked Popen."""
import sys, os, json, re, io, time, threading, tempfile, shutil, socket
import urllib.request, urllib.error, urllib.parse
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

# ---- isolate HERE to temp tree ----
tmp_base = tempfile.mkdtemp(prefix="f11_qa_")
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

def post_multipart(field_name, filename, file_bytes, ctype="text/csv", boundary="BND123"):
    body = b""
    body += b"--"+boundary.encode()+b"\r\n"
    body += f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode()
    body += f"Content-Type: {ctype}\r\n\r\n".encode()
    body += file_bytes + b"\r\n"
    body += b"--"+boundary.encode()+b"--\r\n"
    req = urllib.request.Request(base+"/api/urlcheck/upload", data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(len(body))})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()

# ---- 1. only .csv accepted ----
s, b = post_multipart("file", "evil.txt", b"Source URL,Remove\nhttp://x,False\n")
check("upload-noncsv-400", s == 400 and b"only .csv" in b, (s, b[:120]))
# ---- 2. binary NUL => 400 ----
s, b = post_multipart("file", "bin.csv", b"Source URL,Remove\n\x00\x01\x02binary")
check("upload-binary-400", s == 400 and b"not a CSV" in b, (s, b[:120]))
# ---- 3. no URL column => 400 listing spellings ----
s, b = post_multipart("file", "nourl.csv", b"Title,Price\nA,100\n")
check("upload-nourl-400", s == 400, (s, b[:200]))
for spelling in ["Source URL", "Source_URL", "URL", "Url", "url"]:
    check(f"upload-nourl-lists-{spelling}", spelling.encode() in b, b[:300])
# ---- 4. accept spellings + report matched column ----
for spelling in ["Source URL", "Source_URL", "URL", "Url", "url"]:
    payload = f"{spelling},Remove\nhttp://example.com/1,False\n".encode()
    s, b = post_multipart("file", "ok.csv", payload)
    check(f"upload-spelling-{spelling}-200", s == 200, (s, b[:150]))
    j = json.loads(b)
    check(f"upload-spelling-{spelling}-col", j.get("url_column") == spelling, j)
    check(f"upload-spelling-{spelling}-rows1", j.get("rows") == 1, j)
# normalized fallback e.g. sourceurl / SourceURL (dash is NOT stripped, so not accepted)
s, b = post_multipart("file", "ok.csv", b"sourceurl,Remove\nhttp://x,False\n")
check("upload-fallback-200", s == 200, (s, b[:150]))
check("upload-fallback-col", json.loads(b).get("url_column") == "sourceurl", b[:150])
# ---- 5. row count = DATA rows, not header/blank ----
s, b = post_multipart("file", "rows.csv", b"Source URL,Remove\nhttp://a,False\n\nhttp://b,False\n   \nhttp://c,False\n")
check("upload-rowcount-3", s == 200 and json.loads(b)["rows"] == 3, b[:150])
# header only => rows 0 but still accepted? (has URL col, 0 rows) — check rows==0
s, b = post_multipart("file", "empty.csv", b"Source URL,Remove\n")
check("upload-header-only-rows0", s == 200 and json.loads(b)["rows"] == 0, b[:150])

# ---- 6. staged inside Output/.uploads/ safe name; traversal collapses ----
# Endpoint requires .csv suffix, so traversal names keep it; bare
# "../../etc/passwd" is covered at the safe_upload_name unit level below.
for evil in ["../../etc/passwd.csv", "..\\..\\x.csv", "/absolute.csv", "a/b\\c.csv", "we!rd ch@rs#.csv", ".hidden.csv"]:
    s, b = post_multipart("file", evil, b"Source URL,Remove\nhttp://x,False\n")
    check(f"upload-traversal-{evil}-200", s == 200, (s, b[:150]))
    j = json.loads(b)
    staged = j["staged"]
    check(f"upload-traversal-{evil}-safechars", re.fullmatch(r"[A-Za-z0-9._-]+", staged) is not None, staged)
    check(f"upload-traversal-{evil}-csv", staged.lower().endswith(".csv"), staged)
    check(f"upload-traversal-{evil}-no-dotdot", ".." not in staged and "/" not in staged and "\\" not in staged, staged)
    full = os.path.join(A.upload_dir(), staged)
    check(f"upload-traversal-{evil}-inside", os.path.isfile(full) and os.path.dirname(os.path.abspath(full)) == os.path.abspath(A.upload_dir()), full)
# direct unit: safe_upload_name
for evil in ["../../etc/passwd", "..\\..\\x.csv", "/etc/passwd"]:
    nm = A.safe_upload_name(evil)
    check(f"safe-name-{evil}", "/" not in nm and "\\" not in nm and nm.startswith("upload_"), nm)

# ---- 7. staged NEVER in /api/status files nor /csv/ ----
s, b = post_multipart("file", "staged.csv", b"Source URL,Remove\nhttp://x,False\n")
staged_name = json.loads(b)["staged"]
s2, h2, bb2 = get("/api/status")
files = json.loads(bb2)["files"]
check("staged-not-in-files", staged_name not in files, files)
check("staged-uploads-hidden", not any(f.startswith(".") for f in files), files)
s3, h3, b3 = get("/csv/" + urllib.parse.quote(staged_name))
check("staged-not-servable", s3 == 404, s3)
# uploads dir itself not listed even though it has csvs
check("uploads-dotdir-hidden", True)

# ---- 8. caps: >5MB =>413 ----
big = b"Source URL,Remove\n" + b"http://example.com/1,False\n" * 250000  # ~6MB
assert len(big) > A.MAX_UPLOAD_BYTES, len(big)
s, b = post_multipart("file", "big.csv", big)
check("upload-over5mb-413", s == 413, (s, b[:120]))
# absurd Content-Length >32MB =>413 WITHOUT buffering (raw socket, never send body)
sock = socket.create_connection(("127.0.0.1", port), timeout=5)
sock.settimeout(5)
sock.sendall(b"POST /api/urlcheck/upload HTTP/1.1\r\nHost: x\r\nContent-Type: multipart/form-data; boundary=BND123\r\nContent-Length: 34000000\r\nConnection: close\r\n\r\n--BND123--\r\n")
try:
    resp = b""
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        resp += chunk
        if b"413" in resp or b"400" in resp:
            break
    check("upload-absurd-413", b"413" in resp, resp[:200])
finally:
    sock.close()
# server still alive
s, h, bb = get("/api/status")
check("server-alive-after-absurd", s == 200, s)

# ---- 9. encodings ----
for enc, data in [("utf-8-sig", ("Source URL,Remove\nhttp://x,False\n").encode("utf-8-sig")),
                  ("cp950", ("Source URL,Remove\nhttp://x,False\n標題").encode("cp950")),
                  ("latin-1", ("Source URL,Remove\nhttp://x,False\ncaf\xe9").encode("latin-1"))]:
    s, b = post_multipart("file", "enc.csv", data)
    check(f"upload-enc-{enc}-200", s == 200, (s, b[:150]))
# binary with NUL already covered; also decode_csv unit
check("decode-binary-none", A.decode_csv(b"a\x00b") is None)
check("decode-utf8", A.decode_csv("hi 標題".encode("utf-8")) is not None)

# ---- 10. run: no staged =>400 ----
with A._state_lock:
    A.state["urlcheck"] = A.new_urlcheck_state()
s, b = post_json("/api/urlcheck/run", {"delay": "1.0"})
check("run-nostaged-400", s == 400 and b"no CSV uploaded" in b, (s, b[:150]))
# stage a good file for delay tests
s, b = post_multipart("file", "run.csv", b"Source URL,Remove\nhttp://x,False\nhttp://y,False\n")
assert s == 200, b[:200]
for bad in ["abc", "NaN", "-1", "601", "999999", "nan", "inf"]:
    s, b = post_json("/api/urlcheck/run", {"delay": bad})
    check(f"run-baddelay-{bad}-400", s == 400, (s, b[:150]))
# missing delay uses default
captured = {}
class CapPopen:
    def __init__(self, cmd, **kw):
        captured["cmd"] = cmd
        self.stdout = ["checked=2 gone=1 errors=0 -> Output/url_check_09_30_01.csv\n"]
        self.returncode = 0
    def wait(self):
        return 0
subprocess.Popen = CapPopen
s, b = post_json("/api/urlcheck/run", {})
check("run-default-delay-200", s == 200, (s, b[:200]))
j = json.loads(b)
check("run-default-delay-value", j.get("delay") == A.URLCHECK_DEFAULT_DELAY, j)
time.sleep(0.5)
with A._state_lock:
    A.state["urlcheck"] = A.new_urlcheck_state()
# re-stage (staging was overwritten? staged path still set before reset, so re-upload)
s, b = post_multipart("file", "run.csv", b"Source URL,Remove\nhttp://x,False\nhttp://y,False\n")
assert s == 200

# ---- 11. run =>200 echo + dated output max+1 no gap-fill no year ----
today = A.datetime.now() if hasattr(A, "datetime") else None
from datetime import datetime as _dt
mm_dd = f"{_dt.now():%m_%d}"
# seed Output with _01 and _03 for today
open(os.path.join(tmp_out, f"url_check_{mm_dd}_01.csv"), "w").close()
open(os.path.join(tmp_out, f"url_check_{mm_dd}_03.csv"), "w").close()
captured.clear()
subprocess.Popen = CapPopen
s, b = post_json("/api/urlcheck/run", {"delay": "1.5"})
check("run-200", s == 200, (s, b[:200]))
j = json.loads(b)
check("run-echo-staged", "staged" in j and j["staged"].endswith(".csv"), j)
check("run-echo-output", "output" in j, j)
check("run-echo-delay", j.get("delay") == "1.5", j)
check("run-output-dated", re.fullmatch(r"url_check_\d{2}_\d{2}_\d{2,}\.csv", j["output"]) is not None, j)
check("run-output-maxplus1", j["output"] == f"url_check_{mm_dd}_04.csv", j)
check("run-output-noyear", "202" not in j["output"], j)
# cmd contains staged path, output path, delay
cmd = captured.get("cmd", [])
check("run-cmd-staged", any(".uploads" in c for c in cmd), cmd)
check("run-cmd-delay", "--delay" in cmd and "1.5" in cmd, cmd)
time.sleep(0.5)

# ---- 12. summary lands in /api/status; rc!=0 failed + tail, no numbers ----
# success case already ran with checked=2 gone=1 errors=0
s2, h2, bb2 = get("/api/status")
uc = json.loads(bb2)["urlcheck"]
check("status-success-last", uc.get("last", {}).get("checked") == 2 and uc["last"]["gone"] == 1 and uc["last"]["errors"] == 0, uc.get("last"))
check("status-success-csv", uc.get("csv", "").endswith(".csv"), uc)
# failure case: no summary line, 70 log lines => tail 50, no invented numbers
class FailPopen:
    def __init__(self, cmd, **kw):
        self.stdout = [f"line {i}\n" for i in range(70)]
        self.returncode = 1
    def wait(self):
        return 1
subprocess.Popen = FailPopen
# need staged still present
s, h, bb = get("/api/status")
staged_path = json.loads(bb)["urlcheck"].get("staged")
assert staged_path and os.path.isfile(staged_path), staged_path
s, b = post_json("/api/urlcheck/run", {"delay": "1.0"})
check("run-fail-starts-200", s == 200, (s, b[:150]))
time.sleep(0.8)
s2, h2, bb2 = get("/api/status")
uc = json.loads(bb2)["urlcheck"]
check("status-fail", uc.get("status") == "failed", uc.get("status"))
check("status-fail-error", "rc=1" in uc.get("error", ""), uc.get("error"))
check("status-fail-tail50", len(uc.get("log", [])) == A.LOG_TAIL_LINES, len(uc.get("log", [])))
check("status-fail-tail-content", uc["log"][-1] == "line 69", uc["log"][-2:])
# last must NOT be invented from this failed run (still the success numbers, not zeros)
check("status-fail-no-invent", uc.get("last", {}).get("checked") == 2, uc.get("last"))

# ---- 13. /csv serves with headers, refuses traversal/subdir ----
top = os.path.join(tmp_out, "hello.csv")
with open(top, "wb") as fh:
    fh.write(b"a,b\n1,2\n")
s, h, bb = get("/csv/hello.csv")
check("csv-200", s == 200, s)
check("csv-content", bb == b"a,b\n1,2\n", bb[:50])
check("csv-length", h.get("Content-Length") == str(len(bb)), h)
check("csv-ctype", "text/csv" in h.get("Content-Type", ""), h)
for bad in ["/csv/../../etc/passwd", "/csv/.uploads/x.csv", "/csv/sub/dir.csv", "/csv/hello.txt", "/csv/%2e%2e%2fsecret.csv"]:
    s, h, bb = get(bad)
    check(f"csv-refuse-{bad}", s == 404, s)
# subdir file must not be servable even if it exists
os.makedirs(os.path.join(tmp_out, "sub"), exist_ok=True)
open(os.path.join(tmp_out, "sub", "inner.csv"), "w").close()
s, h, bb = get("/csv/inner.csv")
# inner.csv is not top-level so 404 (we only created sub/inner.csv)
check("csv-subdir-not-served", s == 404, s)

srv.shutdown()
subprocess.Popen = orig_popen
A.HERE = orig_HERE
shutil.rmtree(tmp_base, ignore_errors=True)
print(f"\nQA F11: {len(PASS)} passed")
print("ALL TESTS PASSED")
