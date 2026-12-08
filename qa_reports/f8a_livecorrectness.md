# QA Report: f8a url_check live-page correctness

**Feature:** 404-as-valid, UTF-8 body decode, BFF gone fallback
**Date:** 2026-09-30
**Verdict:** PASS
**Test script:** `qa_reports/f8a_livecorrectness_qa.py` (55 checks, rc=0, offline mocked only)

## Evidence (per acceptance criterion)

- UTF-8 body containing the marker detected as gone; same bytes mis-decoded as ISO-8859-1 NOT: `utf8-marker-present`, `mojibake-hides-marker`, `is_gone-utf8-true`, `is_gone-mojibake-false` all PASS. `_body_text` on a FakeResp with `text` mojibake returns marker-visible UTF-8 and pins `encoding=utf-8` (`body_text-decodes-utf8`, `fakeresp-text-hides-marker`).
- 404 carrying marker => gone=True, no 5 retry sleeps: probe GET returns 404 directly, `fetch_with_retry` call_count==0, `session.get`==1, `gone_hint is None`, only politeness sleep + shared cooldown (`404-marker-*`, `checkurls-404-marker-*`).
- 404 WITHOUT marker => consults BFF: `_bff_verdict` maps status:0 / msg 物件不存在 => True, data => False, else None (6 checks). Fetcher wiring with mocked BFF JSON returns hint True/False/None correctly (`bff-fetch-*`); `check_urls` honours hint (`checkurls-bff-gone`, `checkurls-bff-live-kept` with 0 errors).
- 404 no marker + no BFF verdict => row untouched, errors=1, Notes appended (`undecided-*`: Remove stays FALSE, Notes `keep me; HTTP 404 without gone marker...`).
- Non-404 challenges use backoff + shared cooldown: 403 delegates to `fetch_with_retry` (call_count==1), `_cf_wait_if_cooling` called, `_looks_challenged` delegates to `is_challenge`; real `scrape_591._cf_wait_if_cooling` + `fetch_with_retry` exist (`challenge-*`, `shared-cooldown-exists`).
- Row/column order + verbatim preservation, Notes appended not overwritten: `run()` round-trip preserves field order, titles with double spaces, prices; gone row keeps orig Notes; error row `n1; RuntimeError: boom-fail` (`order-*`, `verbatim-*`, `gone-*`, `error-*`).

## How to reproduce

`python3 qa_reports/f8a_livecorrectness_qa.py` — no network, no pip.

**VERDICT: PASS**
