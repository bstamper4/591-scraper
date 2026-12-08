#!/usr/bin/env bash
# Launcher for the 591 Scraper runner app.
# Double-click / run ./run.sh — opens the dashboard in your browser.
set -e
cd "$(dirname "$0")"
exec python3 app.py --host 0.0.0.0 --open "$@"
