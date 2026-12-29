#!/usr/bin/env python3
"""muse_npu.py — try Muse-Glimmer on the Hexagon NPU via GenieX (llama_cpp runtime).

Steps:
  1. register the downloaded GGUF with `geniex pull --model-hub localfs`
  2. `geniex serve --compute <npu|hybrid|cpu>` on :18181
  3. time a short chat completion through the OpenAI-compatible API

The Ora 2.5/3.1bpw quants are exotic mixed formats; the Hexagon backend may
only accelerate some tensors (or none) — whatever happens gets recorded.

Usage: python3 scripts/muse_npu.py [--compute npu|hybrid|cpu] [--quant 2.5bpw]
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from muse_lib import gateway_ip, MODELS, QUANTS, OUT, WIN, WIN_USER, WIN_HOME

GENIEX = os.environ.get("GENIEX_EXE", str(WIN_HOME / "AppData/Local/GenieX CLI/geniex.exe"))
DATA_DIR = os.environ.get("GENIEX_DATA_DIR", str(WIN / "geniex" / "models" / "geniex").replace("/mnt/c/", "C:\\").replace("/", "\\"))
PORT = 18181
HOST = gateway_ip()
MODEL_NAME = "qualcomm/muse-glimmer-30b"


def geniex(*args, timeout=600):
    cmd = [GENIEX, "--data-dir", DATA_DIR, "--skip-update", *args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def register(quant):
    """Register the local GGUF with geniex (localfs hub) via a hardlink staging
    dir (hardlink = real file for Windows, no extra disk)."""
    model_file = QUANTS[quant]
    staging = MODELS / f"geniex-staging-{quant}"
    staging.mkdir(exist_ok=True)
    link = staging / model_file
    if not link.exists():
        os.link(MODELS / model_file, link)
    win_staging = str(staging).replace("/mnt/c/", "C:\\").replace("/", "\\")
    r = geniex("pull", MODEL_NAME, "--model-hub", "localfs",
               "--local-path", win_staging, timeout=1800)
    print("pull rc:", r.returncode)
    print((r.stdout or "")[-1500:])
    print((r.stderr or "")[-1500:])
    r2 = geniex("list")
    print("--- geniex list ---")
    print((r2.stdout or "")[-2000:])


def serve(compute, quant, proc_holder):
    LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
    LOG_DIR.mkdir(exist_ok=True)
    log = open(LOG_DIR / f"muse_npu_{compute}.log", "wb")
    cmd = [GENIEX, "--data-dir", DATA_DIR, "--skip-update", "serve",
           "--model", f"{MODEL_NAME}", "--compute", compute,
           "--nctx", "4096", "--host", f"0.0.0.0:{PORT}",
           "--keepalive", "999999"]
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL)
    proc_holder.append(proc)
    deadline = time.time() + 420
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://{HOST}:{PORT}/v1/models", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        if proc.poll() is not None:
            return False
        time.sleep(2)
    return False


def ask(prompt, max_tokens=256):
    body = {"model": MODEL_NAME,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens, "temperature": 0, "stream": False}
    req = urllib.request.Request(
        f"http://{HOST}:{PORT}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=1800) as resp:
        payload = json.loads(resp.read())
    return payload, round(time.time() - t0, 2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--compute", default="hybrid",
                    choices=["npu", "hybrid", "cpu", "gpu"])
    ap.add_argument("--quant", default="2.5bpw", choices=list(QUANTS))
    ap.add_argument("--register-only", action="store_true")
    args = ap.parse_args()

    print(f"gateway: {HOST}")
    register(args.quant)
    if args.register_only:
        return

    holder = []
    ok = serve(args.compute, args.quant, holder)
    print(f"serve --compute {args.compute}: up={ok}")
    if not ok:
        print("server did not come up; see logs/muse_npu_*.log")
        return
    try:
        # first request may trigger on-demand model load; do a tiny warm-up
        try:
            ask("Say OK.", max_tokens=8)
        except Exception as exc:
            print("warm-up failed:", exc)
        payload, wall = ask("What is 17 * 24? Answer with just the number.",
                            max_tokens=256)
        text = (payload.get("choices") or [{}])[0].get("message", {}).get("content", "")
        usage = payload.get("usage") or {}
        row = {"ts": time.time(), "compute": args.compute, "quant": args.quant,
               "wall_s": wall, "usage": usage, "output_head": text[:300],
               "timings": payload.get("timings"),
               "raw_keys": list(payload.keys())}
        print(json.dumps(row, indent=1)[:1200])
        OUT.mkdir(exist_ok=True)
        with open(OUT / f"muse_npu_{time.strftime('%Y-%m-%d')}.jsonl", "a") as fh:
            fh.write(json.dumps(row) + "\n")
    finally:
        for p in holder:
            p.kill()


if __name__ == "__main__":
    main()
