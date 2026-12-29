#!/bin/bash
# mail-assistant refresh: ingest new mail, then judge unclassified messages.
# NOTE: the 30-min Windows task that ran this ("MailAssistant refresh") is
# disabled — updates are manual from the dashboard now. Kept for when the
# cadence is re-enabled; run by hand with: bash refresh.sh
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT" || exit 1

python3 ingest.py >> "$ROOT/refresh.log" 2>&1
python3 judge.py   >> "$ROOT/refresh.log" 2>&1
