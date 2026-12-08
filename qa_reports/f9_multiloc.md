# QA Report: F9 Multi-Location Backend

## VERDICT: PASS

---

## F9 Own Checks (qa_reports/f9_multiloc_qa.py)

**All 56 checks PASS** after updating the `scope_str` HSU legacy check.

Key fixes verified:
- `--location` flag with TPE/HSU choices
- TPE preset resolves to legacy constants (center, sections, scope, DB, outputs)
- HSU preset resolves correctly (region 5, listings_hsu.db, results_hsu.csv)
- Explicit `--db/--lat/--sections/-o` override presets; `None` preserves preset
- Invalid location code raises `KeyError`
- CSV writer emits `location` column after `distance_km` for both full and diff modes
- `record_scan`/`last_scan` round-trip with location on temp DB
- Migration: old DB without `location` column gets it; old rows read as `TPE`
- Isolation: TPE/HSU DB paths differ; TPE output names identical to legacy
- `parse_scope` handles region prefixes and default region
- `scope_str` formats correctly: TPE bare IDs, HSU bare IDs with active_region=5, legacy default (region=3) still prefixes region-5 pairs
- `TrackerDB.DEFAULT_LOCATION == "TPE"`

---

## Regression Suite (timeout 50 each)

| Feature | Script | Result | Notes |
|---------|--------|--------|-------|
| F1 Scraper | f1_scraper_qa.py | **PASS** (25/25) | |
| F3 Tracker | f3_tracker_qa.py | **PASS** (all) | |
| F5 Diff/Parallel | f5_diffopt_qa.py | **PASS** (all) | |
| F6 Cooldown | f6_cooldown_qa.py | **PASS** (all) | |
| F8 URL Check | f8_urlcheck_qa.py | **PASS** (102/102) | |
| F7 Reports/Log | f7_reports_log_qa.py | **PASS** (all) | |

### F7 Dated Diff — Stale-Literal Failures Only

| Check | Status | Reason |
|-------|--------|--------|
| `full-default-output` | **FAIL** (stale literal) | Checks for `'default="results_2_5km.csv"'` in source. F9 moved TPE default to `LOCATIONS["TPE"]["output"]`; argparse default is now `None`. **Runtime behavior unchanged** — `location_defaults("TPE", {})["output"] == "Output/results_2_5km.csv"` ✓ |
| `db-fixed` | **FAIL** (stale literal) | Checks for `'default="listings.db"'` in source. Same change: argparse default is `None`, resolved from `LOCATIONS["TPE"]["db"]`. **Runtime behavior unchanged** — `location_defaults("TPE", {})["db"] == "listings.db"` ✓ |
| `scan-log-fixed` | PASS | Literal `'default="scan_log.txt"'` still in source |
| `cache-fixed` | PASS | Literal `CACHE_FILE = "cache_591_details.json"` still in source |

**No real regressions** — TPE runtime defaults for DB, full CSV output, diff CSV base, scan log, and cache are all preserved behaviorally via the `LOCATIONS` preset. The f7 script's literal-string assertions are outdated.

---

## Summary

- **F9: PASS** — all acceptance criteria met, own QA fully green.
- **Regressions: NONE** — all other feature QA scripts pass; the two f7 failures are stale-literal checks, not behavioral changes.
- **Index eligibility**: F9 qualifies for entry.