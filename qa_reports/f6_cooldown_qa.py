#!/usr/bin/env python3
"""QA F6: global cooldown shared. Offline."""
import sys, os, time, threading
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import scrape_591 as S

def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}: {name} {detail}")
    if not cond:
        raise AssertionError(f"FAILED {name} {detail}")

# escalation: 15,30,60,120,180 cap
import time as tmod
real_mono = tmod.monotonic
base = real_mono()
tmod.monotonic = lambda: base
try:
    S._cf_cooldown_until = 0.0
    expected = {1: 15, 2: 30, 3: 60, 4: 120, 5: 180, 6: 180, 10: 180}
    for att, exp in expected.items():
        S._cf_cooldown_until = 0.0
        S._cf_report_block(att)
        got = S._cf_cooldown_until - base
        check(f"escalation-{att}", abs(got - exp) < 0.01, f"got {got} exp {exp}")
    # max() no shrink
    S._cf_cooldown_until = base + 180
    S._cf_report_block(1)
    check("no-shrink", S._cf_cooldown_until - base >= 180, S._cf_cooldown_until - base)
finally:
    tmod.monotonic = real_mono
    S._cf_cooldown_until = 0.0

# wait_if_cooling
slept = []
orig_sleep = time.sleep
time.sleep = lambda s: slept.append(s)
try:
    tmod.monotonic = lambda: 100.0
    S._cf_cooldown_until = 110.0
    S._cf_wait_if_cooling()
    check("wait-sleeps-10", len(slept) == 1 and abs(slept[0] - 10) < 0.5, slept)
    slept.clear()
    S._cf_cooldown_until = 90.0
    S._cf_wait_if_cooling()
    check("wait-noop", len(slept) == 0, slept)
finally:
    time.sleep = orig_sleep
    tmod.monotonic = real_mono
    S._cf_cooldown_until = 0.0

# thundering herd: shared global across threads
S._cf_cooldown_until = 0.0
S._cf_report_block(2)  # sets ~30s
v1 = S._cf_cooldown_until
results = []
def reader():
    import time as _t
    with S._cf_lock:
        results.append(S._cf_cooldown_until)
threads = [threading.Thread(target=reader) for _ in range(8)]
[x.start() for x in threads]; [x.join() for x in threads]
check("shared-visible", all(v == v1 for v in results), results)

# fetch_with_retry respects pre-set cooldown
import random
orig_sleep = time.sleep
orig_uniform = random.uniform
slept2 = []
time.sleep = lambda s: slept2.append(s)
random.uniform = lambda a, b: 0.0
class Resp:
    status_code = 200; text = "clean"
class Sess:
    def __init__(self):
        self.order = []
    def get(self, url, headers=None, timeout=None):
        self.order.append(("get", url))
        return Resp()
try:
    tmod.monotonic = lambda: 50.0
    S._cf_cooldown_until = 55.0  # 5s cooldown
    s = Sess()
    S.fetch_with_retry(s, "http://x/y", tries=1)
    check("cooldown-respected", len(slept2) >= 1 and slept2[0] >= 4.5, slept2)
finally:
    time.sleep = orig_sleep
    random.uniform = orig_uniform
    tmod.monotonic = real_mono
    S._cf_cooldown_until = 0.0

print("\nQA F6: ALL passed")
