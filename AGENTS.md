# AGENTS.md — 591 scraper project

## QA and work logging: OFF (2026-10-01)

The automatic QA pipeline and work-log instrumentation were disabled because
they were not paying for themselves. What this means concretely:

- **No mandatory QA runs.** You are NOT required to wrap test runs in
  `./run_qa.sh`, and NOT required to run a QA script or a regression sweep
  before reporting a task done. Verify what is cheap and obviously load-bearing
  (does it import, does it parse, does the edited function do what the brief
  said); skip ceremony beyond that.
- **No mandatory work logging.** Do NOT call `./logwork.sh` or
  `./workreport.sh`. The session/timing plugin is gone.
- **No independent QA agent.** The `quality-assurer` subagent has been removed.
  There is no QA verdict gate.
- **`FEATURE_INDEX.md` is a plain feature list now**, not a sign-off ledger.
  Nothing gets blocked waiting on a QA pass. Update it when it is useful, not
  as a ceremony.

Everything is still on disk and works if you want it by hand:
`./run_qa.sh qa_reports/<feature>_qa.py` runs a QA script with timestamped
output and a heartbeat; `./logwork.sh` / `./workreport.sh` do manual task
timing; `qa_reports/` holds the existing test scripts. Use them when a change
is genuinely risky, not by default.

## Code conventions

- `listing_db.py` and `url_check.py` are **stdlib only** — no third-party deps.
- `scrape_591.py` may use `bs4`. All network access is Cloudflare-fragile:
  keep the global cooldown, and mock the network in any test you do write.
- Real `listings.db` / `listings_hsu.db` are production data. Tests use temp
  dirs; verify with a sha256 that the real files were not touched.
- Keep DB write batching invisible: `WRITE_CHUNK` chunking must not change
  statuses, counters, or CSV output. See `qa_reports/f13b_dbwritebatch_qa.py`.
