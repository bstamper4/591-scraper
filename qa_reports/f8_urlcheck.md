# QA Verdict: f8_urlcheck

**Date:** 2026-09-29  
**Feature:** url_check.py — CSV URL checker  
**Verdict:** PASS  

---

## Test Summary

| Test Suite | Tests | Passed | Failed |
|------------|-------|--------|--------|
| f8_urlcheck_qa.py (new) | 102 | 102 | 0 |
| f1_scraper_qa.py (regression) | 25 | 25 | 0 |
| f3_tracker_qa.py (regression) | 28 | 28 | 0 |
| f5_diffopt_qa.py (regression) | 23 | 23 | 0 |
| f6_cooldown_qa.py (regression) | 14 | 14 | 0 |

**Total: 192 tests passed, 0 failed**

---

## f8_urlcheck Acceptance Criteria Verification

### 1. GONE_MARKER & is_gone() ✅
- Constant `GONE_MARKER = "很抱歉，您查詢的物件不存在"` verified
- `is_gone()` substring matching works (marker in middle, prefix, suffix)
- Empty string, None, bytes, bytearray, non-string inputs all return False correctly

### 2. check_urls(rows, fetcher, delay) ✅
- **URL header variants:** `Source URL`, `Source_URL`, `URL`, `Url`, `url` — all detected with correct priority
- **Fallback:** `sourceurl`, `source_url`, `SourceURL` also work via normalized key matching
- **Missing/empty URL:** rows untouched, Remove unchanged, no fetch attempted
- **Gone listings:** `Remove` set to `"True"` (string)
- **Kept listings:** `Remove` unchanged (`"False"`)
- **Fetch exceptions:** No raise; `Remove` kept as-is; error appended to `Notes` (column created if missing)
- **Stats:** `total`, `gone`, `kept`, `errors` all correct (`kept = total - gone`, errors counted separately)

### 3. run(in, out, delay, fetcher) ✅
- **Column order preserved** — input fieldnames maintained, `Notes` appended only if missing
- **Only expected cells change** — `Remove` and `Notes` only; all other columns verbatim
- **Pre-existing Notes** — appended with `; ` separator, no duplicate column
- **BOM preservation** — UTF-8-SIG BOM maintained on output
- **Line terminator** — matches input (CRLF/LF)
- **Stats returned** match check_urls stats

### 4. CLI ✅
- `--help` → exit code 0, prints usage
- Missing input file → exit code 2, error to stderr
- Default output path: `Output/url_check_MM_DD_NN.csv` (max+1 pattern, no gap-fill, no year)
- Summary line printed: `checked=N gone=X errors=Y -> path`

### 5. Imports ✅
- Only stdlib + `requests` + local (`scrape_591`)
- No forbidden imports (bs4, lxml, pandas, numpy, playwright, selenium, etc.)
- Import has no side effects (no files created, no threads started, no network calls)

---

## Regression Test Results

| Feature | Status | Notes |
|---------|--------|-------|
| F1: Cloudflare-resilient scraper | PASS | 25/25 |
| F3: SQLite tracker DB | PASS | 28/28 |
| F5: Diff optimization | PASS | 23/23 |
| F6: Global cooldown | PASS | 14/14 |
| F7: Dated diff (dateddiff_qa) | PRE-EXISTING FAIL | Known failure on `full-default-output` check; unrelated to url_check |
| F7: Reports + log (reports_log_qa) | PASS | 25/25 |

---

## Evidence Log (Key Commands)

```bash
# New F8 tests
python3 qa_reports/f8_urlcheck_qa.py
# → 102 PASS, 0 FAIL

# Regression tests
python3 qa_reports/f1_scraper_qa.py   # 25 PASS
python3 qa_reports/f3_tracker_qa.py   # 28 PASS
python3 qa_reports/f5_diffopt_qa.py   # 23 PASS
python3 qa_reports/f6_cooldown_qa.py  # 14 PASS
```

All tests completed in <10 seconds total.

---

## Notes

- F7 `dateddiff_qa.py` has a pre-existing failure on the `full-default-output` check (expects `default="results_2_5km.csv"` in scrape_591.py but the default has changed). This is unrelated to the url_check feature and was noted as "known pre-existing fail, do not touch".
- No modifications were made to product code (`url_check.py`, `scrape_591.py`, etc.) — all verification done via independent test scripts.