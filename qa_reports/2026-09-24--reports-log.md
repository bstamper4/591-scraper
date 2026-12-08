# QA verdict: F7 scan reports + log

## Summary
- Verdict: PASS
- Date: 2026-09-24
- QA script: `qa_reports/f7_reports_log_qa.py` (exit 0, offline, stdlib only)
- Checks: 24 passed

## Verbose
- `SCAN_LOG_HEADER` exact: `# started -> finished | mode | listed new changed removed matched | csv`.
- `format_scan_line`: mode/counts/csv/timestamps present; counts round-trip via regex.
- `append_scan_log`: creates header+1 line when missing; second append adds line without duplicating header.
- `backfill_scan_log`: no-op (0, file untouched) when log exists; builds header+2 lines from `scans` table with `csv=-` in order; empty DB yields header-only, 0.
- `--help` exposes `--scan-log` with `scan_log.txt` default; source `default="scan_log.txt"`; order `backfill < record < append`.
