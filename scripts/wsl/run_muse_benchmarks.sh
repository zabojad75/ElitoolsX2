#!/bin/bash
# run_muse_benchmarks.sh — sequential benchmark pipeline for Muse-Glimmer.
# Runs raw llama-bench configs first, then the server speed matrix.
# Everything sequential: concurrent load skews these numbers (project rule).
set -u
ROOT="${LLMNPU_ROOT:-$HOME/llmnpu}"
WIN_ROOT="${LLMNPU_WIN_ROOT:-}"
if [ -z "$WIN_ROOT" ]; then
  for u in /mnt/c/Users/*/llmnpu; do
    [ -d "$u" ] && WIN_ROOT="$u" && break
  done
fi
WIN_ROOT="${WIN_ROOT:-$ROOT}"
WIN_HOME="$(dirname "$WIN_ROOT")"
cd "$WIN_ROOT" || exit 1
LOG="$ROOT/logs/muse_bench_pipeline.log"
mkdir -p "$ROOT/logs"
UNSLOTH="$WIN_HOME/.unsloth/llama.cpp/build/bin/Release/llama-bench.exe"
GPU="./pkg-opencl/bin/llama-bench.exe"
M31="models/Muse-Glimmer-1.5-30B-Ora-3.1bpw.gguf"
M25="models/Muse-Glimmer-1.5-30B-Ora-2.5bpw.gguf"

echo "=== $(date -u +%H:%M:%S) pipeline start ===" >> "$LOG"

echo "=== $(date -u +%H:%M:%S) llama-bench CPU 3.1bpw ===" >> "$LOG"
"$UNSLOTH" -m "$M31" -p 512 -n 128,256 -r 2 -t 18 >> "$LOG" 2>&1

echo "=== $(date -u +%H:%M:%S) llama-bench GPU 2.5bpw ===" >> "$LOG"
"$GPU" -m "$M25" -p 512 -n 128,256 -r 2 -ngl 99 -fa on -t 4 >> "$LOG" 2>&1

echo "=== $(date -u +%H:%M:%S) llama-bench CPU 2.5bpw ===" >> "$LOG"
"$UNSLOTH" -m "$M25" -p 512 -n 128,256 -r 2 -t 18 >> "$LOG" 2>&1

echo "=== $(date -u +%H:%M:%S) server speed matrix (8 configs) ===" >> "$LOG"
cd "$ROOT"
python3 scripts/muse_speed.py --all >> "$LOG" 2>&1

echo "=== $(date -u +%H:%M:%S) pipeline done ===" >> "$LOG"
