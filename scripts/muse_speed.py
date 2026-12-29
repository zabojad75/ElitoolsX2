#!/usr/bin/env python3
"""muse_speed.py — server-based speed bench for Muse-Glimmer on the gpu/cpu lanes.

For each config (lane x quant x drafter): restart the Windows llama-server,
replay the same 4 prompts (code / math / story / JSON, mirroring the model
card's drafter methodology), record server-reported pp/tg + draft acceptance.

Usage:
    python3 scripts/muse_speed.py --lane gpu --quant 3.1bpw [--drafter]
    python3 scripts/muse_speed.py --all          # full 8-config matrix

Output: benchmarks/muse_speed_<date>.jsonl (one row per config x prompt)
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from muse_lib import (OUT, ALIAS, ask, content_of, start_server, stop_server,
                      timings_of, BUILDS, QUANTS)

MAX_TOKENS = 256

PROMPTS = [
    ("code", "Write a Python module that implements a least-recently-used (LRU) cache "
             "with O(1) get and put, plus a small demo under `if __name__ == \"__main__\":`. "
             "Include docstrings and type hints."),
    ("math", "A bakery sells croissants for $2.40 each and loaves of bread for $5.10 each. "
             "On Saturday they sold 37 croissants and 22 loaves. On Sunday they sold 41 "
             "croissants and 19 loaves. How much more revenue did Saturday bring in than "
             "Sunday? Show your reasoning, then give the final answer."),
    ("story", "Write a short story (about 300 words) about a lighthouse keeper who discovers "
              "that the lighthouse light can show possible futures."),
    ("json", "Extract the following into JSON with keys name, age, city, skills (array): "
             "'Marie is 34 years old, lives in Lyon, and speaks French, English and Spanish. "
             "Her friend Tom is 28, from Marseille, and codes in Python and Rust.' "
             "Output ONLY the JSON array, no explanation."),
]


def run_config(lane, quant, drafter, rows, date):
    tag = f"{lane}/{quant}{'+drafter' if drafter else ''}"
    print(f"\n=== {tag} ===", flush=True)
    proc, log_path, port = start_server(lane, quant, drafter=drafter,
                                        log_name=f"muse_speed_{lane}_{quant}{'_d' if drafter else ''}.log")
    try:
        # warm-up: short generation to load weights/KV fully
        ask(port, "Say OK.", max_tokens=8)
        for pid, prompt in PROMPTS:
            payload, wall = ask(port, prompt, max_tokens=MAX_TOKENS, temperature=0.0)
            t = timings_of(payload)
            text = content_of(payload)
            row = {
                "ts": time.time(), "date": date, "lane": lane, "quant": quant,
                "drafter": drafter, "prompt": pid, "wall_s": wall,
                "pp_tps": t["pp"], "tg_tps": t["tg"],
                "prompt_n": t["prompt_n"], "completion_n": t["completion_n"],
                "draft_n": t["draft_n"], "draft_accepted": t["draft_accepted"],
                "output_chars": len(text),
                "output_head": text[:300],
            }
            rows.append(row)
            acc = (f"{t['draft_accepted']}/{t['draft_n']}"
                   if t["draft_n"] else "-")
            print(f"  {pid:6s} pp={t['pp'] and round(t['pp'],1)} t/s  "
                  f"tg={t['tg'] and round(t['tg'],2)} t/s  "
                  f"n={t['completion_n']}  draft={acc}  wall={wall}s", flush=True)
    finally:
        proc.kill()
        try:
            proc.wait(timeout=15)
        except Exception:
            pass
        stop_server(port)
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lane", choices=["gpu", "cpu"])
    ap.add_argument("--quant", choices=list(QUANTS))
    ap.add_argument("--drafter", action="store_true")
    ap.add_argument("--all", action="store_true")
    args = ap.parse_args()

    date = time.strftime("%Y-%m-%d")
    OUT.mkdir(parents=True, exist_ok=True)
    out_path = OUT / f"muse_speed_{date}.jsonl"
    rows = []

    if args.all:
        configs = [(lane, q, d) for lane in ("gpu", "cpu")
                   for q in QUANTS for d in (False, True)]
    else:
        if not args.lane or not args.quant:
            sys.exit("need --lane and --quant (or --all)")
        configs = [(args.lane, args.quant, args.drafter)]

    for lane, quant, drafter in configs:
        try:
            run_config(lane, quant, drafter, rows, date)
        except Exception as exc:
            print(f"  FAILED {lane}/{quant}/drafter={drafter}: {exc}", flush=True)
            rows.append({"ts": time.time(), "date": date, "lane": lane,
                         "quant": quant, "drafter": drafter, "error": str(exc)})
        with open(out_path, "a") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")
        rows = []

    print(f"\nresults -> {out_path}")


if __name__ == "__main__":
    main()
