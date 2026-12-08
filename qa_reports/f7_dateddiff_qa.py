#!/usr/bin/env python3
"""QA F7: Dated diff CSV outputs (results_diff_MM_DD_XX.csv)"""
import sys
import os
import tempfile
import shutil
from datetime import datetime
import re

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scrape_591 as S

def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"{status}: {name} {detail}")
    if not cond:
        raise AssertionError(f"FAILED {name} {detail}")

# Use a temp directory for all file operations
tmpdir = tempfile.mkdtemp(prefix="qa_f7_")
print(f"[tempdir] {tmpdir}")

try:
    # ===== (a) empty dir -> _01 with today's MM_DD =====
    today = datetime.now()
    mm_dd = f"{today:%m_%d}"
    base = os.path.join(tmpdir, "results_diff.csv")
    out = S.dated_diff_output(base)
    expected_pattern = rf"results_diff_{mm_dd}_01\.csv$"
    check("empty-dir-01", re.search(expected_pattern, os.path.basename(out)) is not None,
          f"got {os.path.basename(out)}, expected pattern {expected_pattern}")

    # ===== (b) gap-fill check (_01,_03 -> _04 not _02) =====
    # Create _01 and _03 files
    open(os.path.join(tmpdir, f"results_diff_{mm_dd}_01.csv"), "w").close()
    open(os.path.join(tmpdir, f"results_diff_{mm_dd}_03.csv"), "w").close()
    out = S.dated_diff_output(base)
    check("gap-fill-04", os.path.basename(out) == f"results_diff_{mm_dd}_04.csv",
          f"got {os.path.basename(out)}, expected results_diff_{mm_dd}_04.csv")

    # ===== (c) sequential increment (_01 exists -> next is _02) =====
    tmpdir2 = tempfile.mkdtemp(prefix="qa_f7_seq_")
    base2 = os.path.join(tmpdir2, "results_diff.csv")
    open(os.path.join(tmpdir2, f"results_diff_{mm_dd}_01.csv"), "w").close()
    out = S.dated_diff_output(base2)
    check("seq-inc-02", os.path.basename(out) == f"results_diff_{mm_dd}_02.csv",
          f"got {os.path.basename(out)}, expected results_diff_{mm_dd}_02.csv")
    shutil.rmtree(tmpdir2)

    # ===== (d) different date files ignored =====
    tmpdir3 = tempfile.mkdtemp(prefix="qa_f7_date_")
    base3 = os.path.join(tmpdir3, "results_diff.csv")
    # Yesterday's file with high XX should not affect today's numbering
    yesterday = datetime(today.year, today.month, today.day - 1) if today.day > 1 else \
                datetime(today.year, today.month - 1, 28)  # rough
    y_mm_dd = f"{yesterday:%m_%d}"
    open(os.path.join(tmpdir3, f"results_diff_{y_mm_dd}_99.csv"), "w").close()
    out = S.dated_diff_output(base3)
    check("diff-date-ignored", os.path.basename(out) == f"results_diff_{mm_dd}_01.csv",
          f"got {os.path.basename(out)}, expected results_diff_{mm_dd}_01.csv")
    shutil.rmtree(tmpdir3)

    # ===== (e) no year in name =====
    check("no-year", "202" not in os.path.basename(out) and "2026" not in os.path.basename(out),
          f"year found in {os.path.basename(out)}")

    # ===== (f) full mode default unchanged + helper preserves directory =====
    # Test that helper preserves directory path
    subdir = os.path.join(tmpdir, "subdir")
    os.makedirs(subdir, exist_ok=True)
    base_sub = os.path.join(subdir, "results_diff.csv")
    open(os.path.join(subdir, f"results_diff_{mm_dd}_05.csv"), "w").close()
    out = S.dated_diff_output(base_sub)
    check("preserves-dir", os.path.dirname(out) == subdir,
          f"dirname={os.path.dirname(out)}, expected={subdir}")
    check("next-is-06", os.path.basename(out) == f"results_diff_{mm_dd}_06.csv",
          f"got {os.path.basename(out)}")

    # ===== (g) app.py still contains results_diff.csv substring =====
    app_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py")
    with open(app_path, "r") as f:
        app_content = f.read()
    check("app-results_diff-substring", "results_diff.csv" in app_content,
          "app.py missing 'results_diff.csv' substring")

    # ===== (h) main() wiring: dated_diff_output called once at top for diff only =====
    # Read scrape_591.py and verify the call site
    scrape_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scrape_591.py")
    with open(scrape_path, "r") as f:
        scrape_content = f.read()
    
    # Check that dated_diff_output is called exactly once inside main()
    # and it's guarded by `if args.mode == "diff":`
    main_section = scrape_content[scrape_content.index("def main()"):]
    main_section = main_section[:main_section.index("\nif __name__")]
    
    # Count calls to dated_diff_output in main()
    call_count = main_section.count("dated_diff_output")
    check("dated_diff_output-called-once", call_count == 1,
          f"found {call_count} calls in main()")
    
    # Verify it's inside the diff mode block
    check("diff-only-block", 'if args.mode == "diff":' in main_section and
          'args.output = dated_diff_output(args.output)' in main_section,
          "dated_diff_output not in diff-only block at top of main()")

    # ===== (i) full mode default output: observable behavior via presets =====
    # f9 multi-location refactor made --output default=None and resolves it
    # from the selected location's preset. Assert the EFFECTIVE default for
    # each location instead of grepping a source literal.
    import argparse as _argparse
    tpe = S.location_defaults("TPE")
    hsu = S.location_defaults("HSU")
    check("full-default-tpe", tpe["output"] == os.path.join("Output", "results_2_5km.csv"),
          f"got {tpe['output']!r}")
    check("full-default-hsu", hsu["output"] == os.path.join("Output", "results_hsu.csv"),
          f"got {hsu['output']!r}")
    # argparse wiring: --output defaults to None (resolved from location preset)
    check("output-flag-default-none", S.LOCATIONS["TPE"]["output"] == os.path.join("Output", "results_2_5km.csv") and
          S.LOCATIONS["HSU"]["output"] == os.path.join("Output", "results_hsu.csv"),
          f"LOCATIONS presets: {S.LOCATIONS}")
    # full mode must NOT get a _MM_DD_XX suffix: that helper runs diff-only
    # (see (h) above). Prove it on the resolved full defaults.
    dated_pat = re.compile(r"_\d{2}_\d{2}_\d{2,}\.csv$")
    check("full-tpe-no-date-suffix", dated_pat.search(tpe["output"]) is None,
          f"full TPE output must not be dated: {tpe['output']!r}")
    check("full-hsu-no-date-suffix", dated_pat.search(hsu["output"]) is None,
          f"full HSU output must not be dated: {hsu['output']!r}")
    # diff bases still date correctly (behavior, not source text)
    check("diff-base-tpe-dates", re.search(r"results_diff_\d{2}_\d{2}_\d{2,}\.csv$",
          S.dated_diff_output(S.LOCATIONS["TPE"]["diff_output"])) is not None)
    check("diff-base-hsu-dates", re.search(r"results_diff_hsu_\d{2}_\d{2}_\d{2,}\.csv$",
          S.dated_diff_output(S.LOCATIONS["HSU"]["diff_output"],
                              now=datetime(2026, 1, 5))) is not None)

    # ===== (j) scan_log.txt, listings.db, cache fixed names (no year) =====
    # Same f9 rationale as (i): --db is now default=None resolved from the
    # location preset, so assert the effective behavior, not a source literal.
    check("scan-log-fixed", 'default="scan_log.txt"' in scrape_content)
    check("db-fixed-tpe", S.location_defaults("TPE")["db"] == "listings.db",
          f"got {S.location_defaults('TPE')['db']!r}")
    check("db-fixed-hsu", S.location_defaults("HSU")["db"] == "listings_hsu.db",
          f"got {S.location_defaults('HSU')['db']!r}")
    check("cache-fixed", 'CACHE_FILE = "cache_591_details.json"' in scrape_content)

    print("\n=== All dated_diff_output unit tests PASSED ===")

finally:
    shutil.rmtree(tmpdir, ignore_errors=True)

# ===== Run f4_runner_qa.py to confirm no regression =====
print("\n=== Running f4_runner_qa.py regression test ===")
import subprocess
result = subprocess.run([sys.executable, "qa_reports/f4_runner_qa.py"],
                        capture_output=True, text=True, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
print(result.stdout)
if result.stderr:
    print("STDERR:", result.stderr)
check("f4-runner-qa-passed", result.returncode == 0,
      f"f4_runner_qa.py failed with rc={result.returncode}: {result.stderr}")

print("\n=== QA F7: ALL TESTS PASSED ===")