#!/bin/bash
# Download Muse-Glimmer-1.5-30B-Ora-GGUF files to the Windows-side models dir.
# Resumable; safe to re-run. Logs progress to logs/muse_download.log
set -u
ROOT="${LLMNPU_ROOT:-$HOME/llmnpu}"
WIN_ROOT="${LLMNPU_WIN_ROOT:-}"
if [ -z "$WIN_ROOT" ]; then
  for u in /mnt/c/Users/*/llmnpu; do
    [ -d "$u" ] && WIN_ROOT="$u" && break
  done
fi
DEST="${WIN_ROOT:-$ROOT}/models"
REPO=https://huggingface.co/oracomputing/Muse-Glimmer-1.5-30B-Ora-GGUF/resolve/main
LOG="$ROOT/logs/muse_download.log"
mkdir -p "$DEST" "$ROOT/logs"

cd "$DEST" || exit 1

for f in \
  "Muse-Glimmer-1.5-30B-Ora-3.1bpw.gguf" \
  "Muse-Glimmer-1.5-30B-Ora-2.5bpw.gguf" \
  "dflash-Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf" \
; do
  if [ -f "$f" ]; then
    echo "$(date -u +%H:%M:%S) SKIP $f (already exists, $(stat -c%s "$f") bytes)" >> "$LOG"
    continue
  fi
  echo "$(date -u +%H:%M:%S) START $f" >> "$LOG"
  curl -L --fail -C - --retry 60 --retry-all-errors --retry-delay 5 \
    -o "$f.part" "$REPO/$f" >> "$LOG" 2>&1
  if [ -f "$f.part" ]; then
    mv "$f.part" "$f"
    echo "$(date -u +%H:%M:%S) DONE $f ($(stat -c%s "$f") bytes)" >> "$LOG"
  else
    echo "$(date -u +%H:%M:%S) FAIL $f" >> "$LOG"
  fi
done
echo "$(date -u +%H:%M:%S) ALL DONE" >> "$LOG"
