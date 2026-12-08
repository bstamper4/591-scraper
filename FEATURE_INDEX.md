# Feature Index

A plain list of what's built. Kept because it's useful orientation, not as a
sign-off ledger — nothing here gates delivery. The QA pipeline and the
quality-assurer agent were turned off on 2026-10-01, so there are no approval
dates and no verdict column to satisfy. Test scripts still live in
`qa_reports/` and are run by hand when a change is risky.

| Feature | Built | QA script (on-demand) | Notes |
|---|---|---|---|
| 591 Cloudflare-resilient scraper (`scrape_591.py`) | 2026-09-24 | `qa_reports/f1_scraper_qa.py` | Offline FakeSession + fixture HTML; 25 checks |
| Price / bedroom / build-area filters + CSV output | 2026-09-24 | `qa_reports/f2_filters_qa.py` | Truth-table + CSV round-trip; 254 matched in full scan 2026-09-24 |
| SQLite tracker DB + `--mode full/diff` (`listing_db.py`) | 2026-09-24 | `qa_reports/f3_tracker_qa.py` | New/changed/same + removed-flagging on tmp DB |
| Runner web app with progress bar (`app.py`) | 2026-09-24 | `qa_reports/f4_runner_qa.py` | Mocked Popen + ephemeral HTTP; Diff/Full buttons, live log, CSV download |
| Diff optimization: trust-cache + parallel workers + list-delay | 2026-09-24 | `qa_reports/f5_diffopt_qa.py` | Adopt + workers 1vs3 + list-delay mocked |
| Global Cloudflare cooldown shared across workers | 2026-09-24 | `qa_reports/f6_cooldown_qa.py` | Escalation + shared-global + herd test, mocked clock |
| Dated diff CSV outputs (`results_diff_MM_DD_XX.csv`) | 2026-09-30 | `qa_reports/f7_dateddiff_qa.py` | TPE→Output/results_2_5km.csv, HSU→Output/results_hsu.csv, no _MM_DD_XX on full |
| URL checker: crawl CSV Source URLs, mark gone listings Remove=True (`url_check.py`) | 2026-09-29 | `qa_reports/f8_urlcheck_qa.py`, `f8a_livecorrectness_qa.py` | Mocked fetcher. f8a added 404-as-valid, UTF-8 body decode, BFF gone fallback |
| Multi-location backend: TPE/HSU `--location`, per-location DB/outputs, `location` CSV column | 2026-09-29 | `qa_reports/f9_multiloc_qa.py` | Region-aware `scope_str` |
| Runner location toggle TPE/HSU: selector, per-location `--location`/`--db`/`-o`, downloads (`app.py`) | 2026-09-29 | `qa_reports/f10_apptoggle_qa.py` | Mocked-Popen + ephemeral HTTP |
| f11: URL-check web section — upload/run/download in `app.py` | 2026-09-30 | `qa_reports/f11_urlcheck_web_qa.py` | csv-only, 5MB/32MB caps, encodings, safe staging |
| f12: URL check moved to own page `/urlcheck` (nav both ways, shared busy lock) | 2026-09-30 | `qa_reports/f12_urlcheck_page_qa.py` | Both pages HTML+nav active, shared 409s via `busy_reason()` |
| f13: Batched SQLite writes — `upsert_many`/`adopt_many`/`touch_seen_many`, one commit per `WRITE_CHUNK`=500 rows | 2026-10-01 | `qa_reports/f13b_dbwritebatch_qa.py` | Bulk vs per-row DB + CSV byte-identical across 6 fetch orders / 2 chunk sizes; commits 666→5; real DBs sha256-unchanged. Durability trade-off: a hard crash loses ≤1 uncommitted chunk (1199 vs 1000 rows survive). **Worth re-running by hand if this area is touched** — it was the last thing built and its script got hand-edited during review. |

| f14: Results list shows only files created today (`list_output_csvs(today_only=True)` in `/api/status`) | 2026-10-01 | — (verified by throwaway temp-dir script) | Creation stamp = `st_birthtime` when present else `st_ctime`; listing is display-only, `/csv/<name>` still serves any file by direct URL. On Linux `st_ctime` is inode-change time, so a copied-in old CSV counts as today's |
| f14b: "All Files" link beside the Results header + `/files` page (all CSVs, newest first, size/modified/created, today badge) and `GET /api/files` | 2026-10-01 | — (verified by throwaway temp-dir server scripts) | Third nav page; renders with `createElement`/`textContent`, never interpolates a filename into markup; polls 5s. `/files` page layout not checked in a real browser (no headless browser here) |
| f15: LAN access — `--host` arg in `app.py` (default `127.0.0.1`, behavior unchanged); `run.sh` passes `--host 0.0.0.0`, `--open` browses 127.0.0.1 when bound to 0.0.0.0 | 2026-10-22 | — (verified live: curl 200 via LAN IP / LAN-note prints / default bind unchanged) | No auth added (deliberate). LAN access is opt-in via `run.sh`; only expose it on a network you trust |
| f16: Scanner options persist — `settings.json` (location + 9 option fields) written atomically by every `/api/run`; page built from it on load | 2026-12-08 | — (verified with temp-dir script: save/load, page seeding, malformed-file fallback, HTML escaping, served-page→argv, scraper override resolution) | `app.py` `load_settings`/`save_settings`/`build_scanner_page`. Missing/corrupt file falls back to the named location's preset. HSU radius remains locked by its multi-stop geometry. `/api/run` now waits for the subprocess to spawn before 200 (removed an existing test race) |

## Open items

- f13 durability: batching trades crash-safety for speed. A clean crash or a
  small `WRITE_CHUNK` if you'd rather lose less on a hard kill.

## Housekeeping scripts (manual, not automatic)

- `./run_qa.sh qa_reports/<feature>_qa.py` — timestamped output + heartbeat
- `./logwork.sh` / `./workreport.sh` — manual task timing into `logs/`

