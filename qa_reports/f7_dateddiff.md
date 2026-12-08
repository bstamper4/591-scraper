# QA Report: F7 Dated Diff CSV Outputs

**Feature:** Dated diff CSV outputs (`results_diff_MM_DD_XX.csv`)

**Date:** 2026-09-29

**Verdict:** PASS

## Test Script
`qa_reports/f7_dateddiff_qa.py`

## Evidence Summary

### (a) Empty directory → `_01` with today's MM_DD
- **Command:** `S.dated_diff_output("results_diff.csv")` in empty temp dir
- **Result:** `results_diff_09_29_01.csv` ✓

### (b) Gap-fill check (`_01`, `_03` → `_04` not `_02`)
- **Setup:** Created `results_diff_09_29_01.csv` and `results_diff_09_29_03.csv`
- **Result:** `results_diff_09_29_04.csv` ✓ (max+1, no gap-fill)

### (c) Sequential increment (`_01` exists → next is `_02`)
- **Setup:** Created `results_diff_09_29_01.csv`
- **Result:** `results_diff_09_29_02.csv` ✓

### (d) Different date files ignored
- **Setup:** Created `results_diff_09_28_99.csv` (yesterday)
- **Result:** Today's file starts at `results_diff_09_29_01.csv` ✓

### (e) No year in filename
- **Check:** `"202" not in filename and "2026" not in filename`
- **Result:** `results_diff_09_29_01.csv` contains no year ✓

### (f) Helper preserves directory; full mode default unchanged
- **Directory preservation:** Output placed in same subdir as base path ✓
- **Full mode default:** `default="results_2_5km.csv"` at line 584 ✓

### (g) `app.py` untouched — still contains `results_diff.csv` substring
- **Location:** Line 55: `out_csv = ("results_2_5km.csv" if mode == "full" else "results_diff.csv")` ✓
- **Git diff:** Only mode bit changed (100644→100755), no content change ✓

### (h) `main()` wiring — `dated_diff_output` called once at top for diff only
- **Location:** Lines 613-614 in `scrape_591.py`
- **Code:** 
  ```python
  if args.mode == "diff":
      args.output = dated_diff_output(args.output)
  ```
- **Call count in main():** Exactly 1 ✓
- **Position:** After arg parsing, before any scraping logic ✓

### (i) Fixed names unchanged (no year)
- `scan_log.txt` (line 598) ✓
- `listings.db` (line 596) ✓
- `cache_591_details.json` (line 112) ✓

### (j) Regression test: `f4_runner_qa.py` passes
- **Command:** `python3 qa_reports/f4_runner_qa.py`
- **Result:** All 19 checks PASS, exit code 0 ✓

## Conclusion
All acceptance criteria verified independently. The dated diff CSV naming scheme works correctly with max+1 increment (no gap-fill), zero-padded MM_DD, no year, directory preservation, and diff-mode-only wiring. Full mode and `app.py` remain unchanged. No regressions detected.

**VERDICT: PASS**