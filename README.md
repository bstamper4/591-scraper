# 591 rent scraper

A small, dependency-light scraper and local dashboard for finding rental
listings on [591](https://www.591.com.tw/) within a chosen radius of a target
address. It was built for a personal apartment search in Banqiao (TPE) and
Zhubei/Hsinchu (HSU), but the search center, sections, radius and filters are
all configurable.

## What it does

- Walks 591 list pages, enriches each listing through the public detail API,
  and keeps only `整層住家` (whole-floor) listings.
- Filters by distance, monthly rent, bedroom count and minimum building area
  (ping, excluding public facilities).
- Writes a distance-sorted CSV and tracks every listing in SQLite so later
  runs can report **new / changed / same / removed** instead of re-fetching
  everything.
- Ships a local web dashboard (`app.py`, stdlib only) with:
  - Diff and full scans, live progress, and CSV downloads
  - TPE/HSU location profiles with separate databases and outputs
  - persisted scanner options (`settings.json`)
  - a URL checker page that marks vanished listings `Remove=True`
  - an "all files" page for every generated CSV
- Includes an offline QA suite under `qa_reports/` (run on demand; no network
  required in most tests).

## Requirements

- Python 3.9+
- `requests` and `beautifulsoup4` for the scraper
- Optional: `playwright` for the Chromium fallback (`USE_PLAYWRIGHT=1`)

The dashboard, tracker and URL checker run on the standard library alone.

```bash
python3 -m pip install requests beautifulsoup4
```

## Quick start

```bash
./run.sh                 # dashboard at http://127.0.0.1:8765
# or
python3 app.py --open
```

`run.sh` binds to `0.0.0.0` so other machines on your network can reach the
dashboard. **There is no authentication** — only do this on a network you
trust. For local-only use, run `python3 app.py` (defaults to `127.0.0.1`).

### Command line

```bash
# TPE / Banqiao profile, diff scan against the local tracker DB
python3 scrape_591.py --location TPE --mode diff

# Full scan, custom radius and price cap
python3 scrape_591.py --location TPE --mode full --radius 3 --max-price 45000

# Override the center entirely
python3 scrape_591.py --lat 25.033 --lng 121.5654 --radius 2

# Check a CSV of listing URLs and mark the gone ones
python3 url_check.py URL_check.csv
```

Run any command with `--help` for the full option list, including the
`--location` presets and per-run overrides.

## Data and files

Generated state stays out of git (see `.gitignore`):

| Path | Purpose |
|---|---|
| `listings.db`, `listings_hsu.db` | SQLite tracker databases per location |
| `Output/*.csv` | scan results, dated diff outputs, URL-check results |
| `Output/.uploads/` | uploaded CSVs for the web URL checker |
| `cache_*.json` | resumable detail cache |
| `settings.json` | last-used scanner options |
| `logs/`, `scan_log.txt`, `full_run.log` | run logs |
| `URL_check.csv` | input CSV for the URL checker |

These files contain scraped listing data — including addresses, agent names
and phone numbers — so keep them local. Nothing in this table is tracked.

## Project layout

| File | Role |
|---|---|
| `scrape_591.py` | scraper: list walk, detail API, filters, CSV output |
| `listing_db.py` | SQLite tracker, diffing and batched writes |
| `app.py` | local dashboard, scan/URL-check runner, file browser |
| `url_check.py` | standalone "is this listing gone?" checker |
| `run.sh`, `autostart.sh`, `shutdown.sh` | launcher/host helpers |
| `qa_reports/` | offline QA scripts and notes, run by hand |

## Notes and caveats

- 591 sits behind Cloudflare. The scraper uses browser-like headers, session
  cookies, polite delays and a global cooldown across workers, but access can
  still be interrupted. Keep runs small and be a good citizen.
- Scraping is for personal use; respect 591's terms of service and applicable
  law when running this.
- The HSU profile is a multi-stop scan (Zhubei, Neihu, Xindian, Danshui, Bali)
  with per-stop radii; its radius is intentionally fixed by that geometry.
- A full scan clears the tracker database for the active location only. Use
  `--mode diff` for routine updates.

## License

No license is granted. This repository is published for reference and personal
use; all rights are reserved by the author.
