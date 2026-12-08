# QA Report: f12 URL check own page

**Feature:** URL check moved to own page `/urlcheck` (nav both ways, shared busy lock)
**Date:** 2026-09-30
**Verdict:** PASS
**Test script:** `qa_reports/f12_urlcheck_page_qa.py` (47 checks, rc=0, offline temp tree + ephemeral HTTP)

## Evidence

- `/` serves SCANNER HTML, `/urlcheck` serves URL-CHECK HTML; both contain nav with Scanner + URL check links both ways; active page marked `class="on"` (unit `nav_html` exactly one active each).
- `/` has location selector + Diff/Full buttons, no `ucFile`/file picker or `ucRunBtn`/`ucUploadBtn`; `/urlcheck` has `ucFile`+`ucRunBtn`/`ucUploadBtn`+`ucDelay`, no `location` selector or `diffBtn`/`fullBtn`.
- Both pages' JS poll the SAME `/api/status`; status carries scanner keys + `urlcheck`; marker phase/staged set server-side visible via that one endpoint (shared runner state).
- Shared slot: running scan => `POST /api/urlcheck/run` 409 "a scan is already running"; running URL check => `POST /api/run` 409 "a URL check is already running"; two URL checks =>409; idle => both 200. Messages equal `busy_reason()` return in each state.
- `busy_reason()` single source: `do_POST` + `urlcheck_run` sources contain ≥2 `busy_reason()` calls; busy source contains both message literals.
- Unknown paths (`/nope`, `/urlcheck/extra`, `/api/nope`) =>404; `/api/status` with pre-feature state (no `urlcheck` key) still returns all 7 keys (status/staged/rows/csv/last/error/log).

## Reproduce

`python3 qa_reports/f12_urlcheck_page_qa.py`

**VERDICT: PASS**
