#!/bin/bash
# run_muse_quality.sh — sequential quality suites for Muse-Glimmer on the CPU lane
# (fastest plain decode). Writes benchmarks/muse_quality_<date>.jsonl
set -u
ROOT="${LLMNPU_ROOT:-$HOME/llmnpu}"
cd "$ROOT" || exit 1
LOG="$ROOT/logs/muse_quality_pipeline.log"
mkdir -p "$ROOT/logs"

echo "=== $(date -u +%H:%M:%S) quality pipeline start ===" >> "$LOG"

echo "=== $(date -u +%H:%M:%S) 3.1bpw suite all ===" >> "$LOG"
python3 scripts/muse_quality.py --lane cpu --quant 3.1bpw --suite all >> "$LOG" 2>&1

echo "=== $(date -u +%H:%M:%S) 3.1bpw suite effort ===" >> "$LOG"
python3 scripts/muse_quality.py --lane cpu --quant 3.1bpw --suite effort >> "$LOG" 2>&1

echo "=== $(date -u +%H:%M:%S) 2.5bpw suite core ===" >> "$LOG"
python3 scripts/muse_quality.py --lane cpu --quant 2.5bpw --suite core >> "$LOG" 2>&1

echo "=== $(date -u +%H:%M:%S) quality pipeline done ===" >> "$LOG"
