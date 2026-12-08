# QA Report: f11 URL-check web section

**Feature:** upload/run/download in `app.py`
**Date:** 2026-09-30
**Verdict:** PASS
**Test script:** `qa_reports/f11_urlcheck_web_qa.py` (109 checks, rc=0, offline temp tree + mocked Popen + ephemeral HTTP)

## Evidence

- Only `.csv` accepted (`upload-noncsv-400`); NUL binary =>400 not-a-CSV; header without URL column =>400 listing all 5 spellings; each spelling accepted with `url_column` echoed; normalized fallback `sourceurl` accepted; row count counts DATA rows only (3 with blanks) and header-only =>0.
- Staged inside `Output/.uploads/` under `upload_<stamp>_<safe>.csv`, safe chars only, no traversal (`../../etc/passwd.csv`, `..\..\x.csv`, absolute, subdir, weird chars, dotfile all collapse inside); `safe_upload_name` unit for bare traversals; staged never in `/api/status` files nor `/csv/...` (404).
- Caps: >5MB =>413; Content-Length 34M =>413 via raw socket without sending body (proves no buffering), server stays alive.
- Encodings utf-8-sig/cp950/latin-1 accepted, binary rejected; `decode_csv` unit.
- Run no staged =>400; bad delays (abc/NaN/nan/inf/-1/601) =>400; missing delay => default `1.0` echoed.
- Run =>200 echoes staged/output/delay; output `url_check_MM_DD_04.csv` is max+1 over seeded _01/_03 (no gap-fill, no year); Popen cmd has staged/.uploads path + `--delay`.
- Success `checked=2 gone=1 errors=0` exposes `checked/gone/errors/csv` in `/api/status`; failure rc=1 leaves `failed` + `rc=1` error + 50-line tail (`line 69` last) and does NOT invent numbers (last stays checked=2).
- `/csv/hello.csv` serves bytes with Content-Length + text/csv; traversal/subdir/non-csv all 404; `sub/inner.csv` not servable via top-level name.

## Reproduce

`python3 qa_reports/f11_urlcheck_web_qa.py`

**VERDICT: PASS**
