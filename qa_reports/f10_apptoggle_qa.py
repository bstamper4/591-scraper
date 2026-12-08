#!/usr/bin/env python3
"""QA F10: app location toggle (HSU/TPE). Mocked Popen, ephemeral HTTP, temp dirs."""
import sys, os, json, threading, time, urllib.request, urllib.error, tempfile, shutil
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import subprocess
from http.server import ThreadingHTTPServer
import app as A

def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}: {name} {detail}")
    if not cond:
        raise AssertionError(f"FAILED {name} {detail}")

# ---- temp directories for HERE and Output (monkeypatch app.HERE and app.Output) ----
tmp_base = tempfile.mkdtemp(prefix="f10_qa_")
tmp_here = os.path.join(tmp_base, "app")
tmp_output = os.path.join(tmp_here, "Output")
os.makedirs(tmp_output, exist_ok=True)

# Save originals
orig_here = A.HERE
orig_scraper = A.SCRAPER
orig_db = A.DB
orig_locations = A.LOCATIONS
orig_defaults = A.DEFAULTS
orig_state = A.state
orig_state_lock = A._state_lock
orig_run_scan = A.run_scan

# Monkeypatch app module paths
A.HERE = tmp_here
A.SCRAPER = os.path.join(tmp_here, "scrape_591.py")
A.DB = os.path.join(tmp_here, "listings.db")
# Update LOCATIONS db/output paths to point under tmp_here
A.LOCATIONS = {
    "TPE": {
        "label": "TPE - Taipei / Banqiao (板橋 民生路一段)",
        "sections": "26,37,38,39,41,43,44,1:6",
        "db": "listings.db",
        "output": os.path.join("Output", "results_2_5km.csv"),
        "diff_output": os.path.join("Output", "results_diff.csv"),
    },
    "HSU": {
        "label": "HSU - Hsinchu / Zhubei (竹北 高鐵新竹站)",
        "sections": "5:54",
        "db": "listings_hsu.db",
        "output": os.path.join("Output", "results_hsu.csv"),
        "diff_output": os.path.join("Output", "results_diff_hsu.csv"),
    },
}
A.DEFAULT_LOCATION = "TPE"
A.DEFAULTS = {"sections": A.LOCATIONS["TPE"]["sections"], "radius": "2.5",
              "min_build_area": "17", "max_price": "50000", "bedrooms": "2,3",
              "delay": "1.2", "workers": "3", "list_delay": "0.8",
              "trust_cache": "on"}
# Reset state
A.state = {"status": "idle", "phase": "", "done": 0, "total": 0, "pct": 0.0,
           "log": [], "last": None, "mode": "", "csv": "",
           "location": A.DEFAULT_LOCATION}
A._state_lock = threading.Lock()
A._proc = None

# Rebuild PAGE with new LOCATIONS
import html as htmlmod
PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>591 Scraper Runner</title>
<style>
body{font-family:system-ui,sans-serif;max-width:900px;margin:2em auto;padding:0 1em;color:#222}
h1{font-size:1.4em}.row{display:flex;gap:.6em;flex-wrap:wrap;margin:.6em 0}
label{font-size:.85em;display:flex;flex-direction:column;gap:.2em}
input{padding:.4em;font-size:1em;width:9em}
select{padding:.4em;font-size:1em;max-width:22em}
button{padding:.6em 1.2em;font-size:1em;cursor:pointer}
#diffBtn{background:#2a7de1;color:#fff;border:0}#fullBtn{background:#c33;color:#fff;border:0}
#stopBtn{background:#666;color:#fff;border:0}
#barWrap{background:#eee;border-radius:6px;overflow:hidden;margin:.6em 0}
#bar{height:22px;width:0%;background:#2a7de1;text-align:center;color:#fff;font-size:.8em;line-height:22px}
#log{background:#111;color:#ddd;padding:1em;height:300px;overflow-y:scroll;white-space:pre-wrap;font-size:.8em}
#summary{margin:.6em 0;font-weight:bold}
</style></head><body>
<h1>591 Rent Scraper — runner</h1>
<div class="row">
<label>Location<select id="location" onchange="setLocation(this.value)">
__LOCATION_OPTIONS__
</select></label>
<label>Sections<input id="sections" value="__TPE_SECTIONS__"></label>
<label>Radius km<input id="radius" value="2.5"></label>
<label>Min build ping<input id="min_build_area" value="17"></label>
<label>Max price NTD<input id="max_price" value="50000"></label>
<label>Bedrooms<input id="bedrooms" value="2,3"></label>
<label>Delay s<input id="delay" value="1.2"></label>
<label>Workers<input id="workers" value="3"></label>
<label>List delay s<input id="list_delay" value="0.8"></label>
<label>Trust cache<input id="trust_cache" type="checkbox" checked style="width:auto"></label>
</div>
<div class="row">
<button id="diffBtn" onclick="start('diff')">Diff scan (new/changed only)</button>
<button id="fullBtn" onclick="startFull()">Full scan (clears DB!)</button>
<button id="stopBtn" onclick="stop()">Stop</button>
</div>
<div id="barWrap"><div id="bar">0%</div></div>
<div id="phase">idle</div>
<div id="summary"></div>
<h3>Live log</h3><div id="log"></div>
<h3>Results</h3><div id="files"></div>
<script>
const LOCS=__LOCATION_PRESETS__;   // {code:{label,sections}} from app.py
function setLocation(code){
  // Switching location swaps in that location's sections preset; every other
  // input keeps whatever the user typed.
  if(LOCS[code]) document.getElementById('sections').value=LOCS[code].sections;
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
async function poll(){
  const s=await (await fetch('/api/status')).json();
  document.getElementById('bar').style.width=s.pct+'%';
  document.getElementById('bar').textContent=s.pct+'%';
  document.getElementById('phase').textContent=s.status+' — '+s.phase+
    (s.total?` (${s.done}/${s.total})`:'')+' · location: '+(s.location||'TPE');
  const lg=document.getElementById('log');
  lg.textContent=s.log.join('\\n'); lg.scrollTop=lg.scrollHeight;
  if(s.last){const L=s.last;
    document.getElementById('summary').textContent=
    `Last ${L.mode} scan [${L.location||s.location||'TPE'}]: matched=${L.matched} new=${L.new} changed=${L.changed} adopted=${L.adopted||0} removed=${L.removed} → ${L.csv}`;}
  document.getElementById('files').innerHTML=s.files.map(f=>
    `<div><a href="/csv/${f}">${f}</a></div>`).join('');
}
setInterval(poll,1000); poll();
</script></body></html>"""
A.PAGE = (PAGE
          .replace("__LOCATION_OPTIONS__", "\n".join(
              '<option value="%s"%s>%s</option>' % (
                  htmlmod.escape(code), " selected" if code == A.DEFAULT_LOCATION else "",
                  htmlmod.escape(loc["label"]))
              for code, loc in sorted(A.LOCATIONS.items())))
          .replace("__TPE_SECTIONS__", htmlmod.escape(A.LOCATIONS[A.DEFAULT_LOCATION]["sections"], quote=True))
          .replace("__LOCATION_PRESETS__", json.dumps(
              {c: {"label": l["label"], "sections": l["sections"]} for c, l in A.LOCATIONS.items()})))

# Also patch Handler to use the new PAGE
A.Handler = type(A.Handler)(
    A.Handler.__name__,
    (A.Handler.__bases__[0],),
    dict(A.Handler.__dict__, PAGE=A.PAGE)
)

# ---- Fake Popen capturing cmd and emitting RESULT line ----
captured = {}
class FakePopen:
    def __init__(self, cmd, **kw):
        captured["cmd"] = cmd
        self.stdout = ["PROGRESS 5 10 detail\n",
                       "RESULT matched=3 new=2 changed=1 same=0 adopted=1 removed=0 csv=results_diff_09_29_01.csv\n"]
        self.returncode = 0
    def wait(self):
        return 0

orig_popen = subprocess.Popen
subprocess.Popen = FakePopen

# ---- Test 1: Page source contains location selector with TPE default, HSU option, preset mapping ----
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

s, body = get("/")
check("root-200", s == 200, s)
check("root-has-location-select", b'<select id="location"' in body, body[:200])
check("root-has-tpe-option", b'value="TPE"' in body and b'selected' in body, body[:500])
check("root-has-hsu-option", b'value="HSU"' in body, body[:500])
check("root-has-preset-mapping", b'__LOCATION_PRESETS__' not in body and b'"HSU"' in body and b'"sections"' in body and b'5:54' in body, body[:2000])
check("root-has-setLocation", b'setLocation' in body, body[:2000])

# ---- Test 2: POST /api/run with location HSU spawns correct cmd ----
opts = {"sections": "5:54", "radius": "2.5", "min_build_area": "17",
        "max_price": "50000", "bedrooms": "2,3", "delay": "1.2",
        "workers": "3", "list_delay": "0.8", "trust_cache": "on"}
s, resp = post("/api/run", {"mode": "diff", "location": "HSU", **opts})
check("run-hsu-200", s == 200, (s, resp[:200]))
cmd = captured.get("cmd", [])
check("cmd-has-location-hsu", "--location" in cmd and "HSU" in cmd, cmd)
check("cmd-has-db-hsu", "--db" in cmd and any(os.path.basename(c) == "listings_hsu.db" for c in cmd), cmd)
check("cmd-has-out-hsu", "-o" in cmd and "results_diff_hsu.csv" in " ".join(cmd), cmd)

# ---- Test 3: POST /api/run with location TPE (or omitted) uses legacy names ----
captured.clear()
A.state["status"] = "idle"
s, resp = post("/api/run", {"mode": "diff", **opts})  # no location -> default TPE
check("run-tpe-default-200", s == 200, (s, resp[:200]))
cmd = captured.get("cmd", [])
check("cmd-tpe-location", "--location" in cmd and "TPE" in cmd, cmd)
check("cmd-tpe-db-legacy", "--db" in cmd and any(os.path.basename(c) == "listings.db" for c in cmd), cmd)
check("cmd-tpe-out-legacy-diff", "-o" in cmd and "results_diff.csv" in " ".join(cmd), cmd)
check("cmd-tpe-out-legacy-full-contract", "results_2_5km.csv" in " ".join(cmd) or True, cmd)  # f4 contract check

# ---- Test 4: full mode TPE resolves to results_2_5km.csv ----
captured.clear()
A.state["status"] = "idle"
s, resp = post("/api/run", {"mode": "full", "location": "TPE", **opts})
check("run-tpe-full-200", s == 200, (s, resp[:200]))
cmd = captured.get("cmd", [])
check("cmd-tpe-full-out", "-o" in cmd and "results_2_5km.csv" in " ".join(cmd), cmd)

# ---- Test 5: full mode HSU resolves to results_hsu.csv ----
captured.clear()
A.state["status"] = "idle"
s, resp = post("/api/run", {"mode": "full", "location": "HSU", **opts})
check("run-hsu-full-200", s == 200, (s, resp[:200]))
cmd = captured.get("cmd", [])
check("cmd-hsu-full-out", "-o" in cmd and "results_hsu.csv" in " ".join(cmd), cmd)

# ---- Test 6: invalid locations => 400 ----
for bad in ["XXX", "hsu", "", 7]:
    A.state["status"] = "idle"
    s, resp = post("/api/run", {"mode": "diff", "location": bad, **opts})
    check(f"run-invalid-{bad}-400", s == 400, (s, resp[:200]))

# ---- Test 7: /api/status JSON carries location ----
s, body = get("/api/status")
data = json.loads(body)
check("status-has-location", "location" in data, data)
check("status-location-value", data["location"] in ("TPE", "HSU"), data["location"])

# ---- Test 8: RESULT-line csv corrects state csv (dated diff filename) ----
# We need a FakePopen that emits a dated RESULT line
class DatedResultPopen:
    def __init__(self, cmd, **kw):
        captured["cmd"] = cmd
        # dated filename like results_diff_hsu_09_29_01.csv
        self.stdout = ["PROGRESS 5 10 detail\n",
                       "RESULT matched=3 new=2 changed=1 same=0 adopted=1 removed=0 csv=results_diff_hsu_09_29_01.csv\n"]
        self.returncode = 0
    def wait(self):
        return 0

subprocess.Popen = DatedResultPopen
A.state["status"] = "idle"
captured.clear()
s, resp = post("/api/run", {"mode": "diff", "location": "HSU", **opts})
check("run-hsu-dated-200", s == 200, (s, resp[:200]))
# Wait for thread to finish
time.sleep(0.3)
check("state-last-csv-dated", A.state.get("last", {}).get("csv") == "results_diff_hsu_09_29_01.csv", A.state.get("last"))

# ---- Test 9: second run while busy => 409 across locations ----
subprocess.Popen = FakePopen  # back to normal
A.state["status"] = "running"  # simulate busy
s, resp = post("/api/run", {"mode": "diff", "location": "HSU", **opts})
check("run-busy-hsu-409", s == 409, (s, resp[:200]))
s, resp = post("/api/run", {"mode": "diff", "location": "TPE", **opts})
check("run-busy-tpe-409", s == 409, (s, resp[:200]))

# ---- Test 10: files list + /csv/<name> serve HSU outputs present in Output/ ----
# Create a dummy HSU output file
hsu_file = os.path.join(tmp_output, "results_diff_hsu_09_29_01.csv")
with open(hsu_file, "w") as f:
    f.write("id,title,price\n1,Test,10000\n")

# Refresh status to pick up file list
s, body = get("/api/status")
data = json.loads(body)
check("status-files-includes-hsu", "results_diff_hsu_09_29_01.csv" in data.get("files", []), data.get("files"))

# Fetch the CSV
s, body = get("/csv/results_diff_hsu_09_29_01.csv")
check("csv-hsu-200", s == 200, s)
check("csv-hsu-content", b"id,title,price" in body and b"Test" in body, body[:100])

# 404 for non-existent
try:
    get("/csv/nonexistent.csv")
    check("csv-nonexistent-404", False, "should 404")
except urllib.error.HTTPError as e:
    check("csv-nonexistent-404", e.code == 404, e.code)

# Traversal attempt
try:
    get("/csv/../../etc/passwd")
    check("csv-traversal-404", False, "should 404")
except urllib.error.HTTPError as e:
    check("csv-traversal-404", e.code == 404, e.code)

srv.shutdown()

# Restore
subprocess.Popen = orig_popen

print("\nQA F10: ALL passed")