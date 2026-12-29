#!/usr/bin/env python3
"""muse_lib.py — shared helpers to bench Muse-Glimmer-1.5-30B on the llmnpu lanes.

Launches the Windows-side llama-server.exe directly from WSL (interop), waits
for /health, sends OpenAI-style requests via the NAT gateway IP, and collects
the server-reported timings. Modelled on scripts/spec_ab_35b.py.

Lanes:
  gpu  -> pkg-opencl build (Adreno OpenCL), port 8081, -ngl 99 -fa on -t 4
  cpu  -> Unsloth build (CPU-only),          port 8082, -t 18
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

WIN_USER = os.environ.get("WINUSER") or os.environ.get("USERNAME") or os.environ.get("USER") or "user"
WIN_HOME = Path("/mnt/c/Users") / WIN_USER
WIN = Path(os.environ.get("LLMNPU_WIN_ROOT", WIN_HOME / "llmnpu"))
MODELS = WIN / "models"
LOGS = Path(__file__).resolve().parent.parent / "logs"
OUT = Path(__file__).resolve().parent.parent / "benchmarks"
TASKKILL = "/mnt/c/Windows/System32/taskkill.exe"

BUILDS = {
    "gpu": {
        "bin": WIN / "pkg-opencl" / "bin" / "llama-server.exe",
        "bench": WIN / "pkg-opencl" / "bin" / "llama-bench.exe",
        "port": 8081,
        "base_args": ["-ngl", "99", "-fa", "on", "-t", "4"],
    },
    "cpu": {
        "bin": WIN_HOME / ".unsloth/llama.cpp/build/bin/Release/llama-server.exe",
        "bench": WIN_HOME / ".unsloth/llama.cpp/build/bin/Release/llama-bench.exe",
        "port": 8082,
        "base_args": ["-t", "18"],
    },
}

QUANTS = {
    "3.1bpw": "Muse-Glimmer-1.5-30B-Ora-3.1bpw.gguf",
    "2.5bpw": "Muse-Glimmer-1.5-30B-Ora-2.5bpw.gguf",
}
DRAFTER = "dflash-Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf"
ALIAS = "muse-glimmer-30b"
CTX = 16384


def gateway_ip():
    """Windows host address from WSL (NAT mode: the default route gateway)."""
    try:
        with open("/proc/net/route") as fh:
            for line in fh.readlines()[1:]:
                parts = line.split()
                if len(parts) > 2 and parts[1] == "00000000":
                    gw = ".".join(str(b) for b in reversed(bytes.fromhex(parts[2])))
                    return gw or "127.0.0.1"
    except OSError:
        pass
    return "127.0.0.1"


HOST = gateway_ip()


def win_path(p):
    return str(p).replace("/mnt/c/", "C:\\").replace("/", "\\")


def port_pid(port):
    """PID of the Windows process listening on `port", or None."""
    try:
        out = subprocess.run(
            ["/mnt/c/Windows/System32/netstat.exe", "-ano"],
            capture_output=True, text=True, timeout=30).stdout
        for line in out.splitlines():
            if f":{port}" in line and "LISTENING" in line:
                return line.split()[-1]
    except Exception:
        pass
    return None


def stop_server(port):
    """Kill whatever listens on `port" (port-specific, leaves other lanes alone)."""
    pid = port_pid(port)
    if pid:
        subprocess.run([TASKKILL, "/PID", pid, "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://{HOST}:{port}/health", timeout=1):
                time.sleep(0.5)
        except Exception:
            return True
    return False


def wait_health(port, timeout=300):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://{HOST}:{port}/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(1)
    return False


def start_server(lane, quant, drafter=False, ctx=CTX, extra_args=None,
                 log_name=None, reasoning_effort=None):
    """Launch the Windows llama-server for `lane`/`quant`; return (proc, log_path, port)."""
    b = BUILDS[lane]
    port = b["port"]
    model = MODELS / QUANTS[quant]
    if not model.exists():
        raise RuntimeError(f"missing model file: {model}")
    stop_server(port)
    args = [str(b["bin"]), "-m", win_path(model), "--alias", ALIAS,
            "-c", str(ctx), "--host", "0.0.0.0", "--port", str(port),
            "--no-webui", *b["base_args"]]
    if drafter:
        dpath = MODELS / DRAFTER
        if not dpath.exists():
            raise RuntimeError(f"missing drafter file: {dpath}")
        args += ["--spec-type", "draft-dflash", "-md", win_path(dpath),
                 "--spec-draft-n-max", "4"]
        if lane == "gpu":
            args += ["-ngld", "99"]
    if reasoning_effort:
        args += ["--reasoning-effort", reasoning_effort]
    if extra_args:
        args += extra_args
    log_path = LOGS / (log_name or f"muse_{lane}_{quant}{'_drafter' if drafter else ''}.log")
    log = open(log_path, "wb")
    proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL)
    if not wait_health(port):
        proc.kill()
        raise RuntimeError(f"server did not come up for {lane}/{quant} "
                           f"(see {log_path})")
    return proc, log_path, port


def ask(port, prompt, max_tokens=256, temperature=0.0, seed=None,
        reasoning_effort=None, system=None, timeout=1800):
    """One non-streaming chat completion; returns (payload, wall_seconds)."""
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    body = {
        "model": ALIAS,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
        "cache_prompt": False,
    }
    if seed is not None:
        body["seed"] = seed
    if reasoning_effort:
        body["reasoning_effort"] = reasoning_effort
    req = urllib.request.Request(
        f"http://{HOST}:{port}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read())
    return payload, round(time.time() - t0, 2)


def message_of(payload):
    try:
        return payload["choices"][0]["message"] or {}
    except Exception:
        return {}


def content_of(payload):
    return message_of(payload).get("content") or ""


def answer_text(payload):
    """Final-answer text: message.content, falling back to the reasoning tail
    when the token budget was entirely spent thinking (content empty)."""
    msg = message_of(payload)
    content = msg.get("content") or ""
    if content.strip():
        return content
    return msg.get("reasoning_content") or ""


def timings_of(payload):
    t = payload.get("timings") or {}
    u = payload.get("usage") or {}
    return {
        "pp": t.get("prompt_per_second"),
        "tg": t.get("predicted_per_second"),
        "prompt_n": u.get("prompt_tokens"),
        "completion_n": u.get("completion_tokens"),
        "draft_n": t.get("draft_n"),
        "draft_accepted": t.get("draft_n_accepted"),
        "cache_n": t.get("cache_n"),
    }


def read_log_tail(log_path, offset=0):
    try:
        with open(log_path, "r", errors="ignore") as fh:
            fh.seek(offset)
            chunk = fh.read()
            return chunk, fh.tell()
    except OSError:
        return "", offset


def run_llama_bench(lane, quant, pp=512, tg=(128, 256), reps=2, extra_args=None):
    """Raw llama-bench numbers (no server, no drafter). Returns parsed rows."""
    b = BUILDS[lane]
    model = MODELS / QUANTS[quant]
    rows = []
    for n in tg:
        args = [str(b["bench"]), "-m", win_path(model),
                "-p", str(pp), "-n", str(n), "-r", str(reps),
                *b["base_args"]]
        if extra_args:
            args += extra_args
        res = subprocess.run(args, capture_output=True, text=True, timeout=3600)
        out = res.stdout + res.stderr
        m_pp = re.findall(r"pp\s*\d+\s*\|\s*([0-9.]+)", out)
        m_tg = re.findall(r"tg\s*\d+\s*\|\s*([0-9.]+)", out)
        rows.append({
            "lane": lane, "quant": quant, "pp": pp, "tg": n, "reps": reps,
            "pp_tps": float(m_pp[-1]) if m_pp else None,
            "tg_tps": float(m_tg[-1]) if m_tg else None,
            "raw_tail": out[-2000:],
        })
    return rows
