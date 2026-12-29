#!/usr/bin/env python3
"""gateway.py — single OpenAI-compatible origin, task router and job ledger.

Every LLM task is meant to come through here (Vibe, OpenCode, the mail
assistant, Open WebUI). Routing policy:

  1. NPU-first — a request naming an ``NPU/*`` model runs on geniex (:18181)
     when its estimated context fits the NPU's fixed window (4096 tokens).
     Too-large requests are REFUSED with HTTP 413.
  2. GPU — one model and one task at a time. If a different model is loaded the
     request is REFUSED with HTTP 503. If the right model is loaded but another
     task is in flight, the request is QUEUED in arrival order and only
     refused (with Retry-After) after ``GPU_QUEUE_WAIT`` seconds or when more
     than ``GPU_QUEUE_MAX`` requests are already waiting. (The Adreno GPU uses
     the machine's unified RAM; two models at once is what OOM-crashed it on
     2026-11-10.) Queueing matters because Open WebUI fires title/tags/
     follow-up completions alongside the chat: an instant refusal made the
     user's own chat fail while a 1.5 s housekeeping call held the GPU.
  3. Every queued, running, refused or failed task is appended to the job
     ledger ``~/llmnpu/run/jobs.json``; the llmnpu panel renders it in its
     Jobs card (queued and running are both "in flight", queued shown apart).
     Completed jobs are also appended (one JSON line) to the append-only daily
     archive ``~/llmnpu/run/jobs-YYYY-MM-DD.jsonl`` — jobs.json keeps only the
     last JOBS_KEEP entries, so the archive is the long-term history.
     Client disconnects are recorded as "aborted", not "error", so the error
     rate stays meaningful. Where the backend reports it, real token counts
     and llama.cpp timings are stored with each job ("usage"/"timings").

Endpoints:
  GET  /v1/models            merged model list from every backend
  GET  /health               one-status answer for the whole stack
  POST /v1/chat/completions  routed; streaming responses pass straight through
"""
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

BACKEND_PORTS = [8081, 8082, 8083, 18181]  # llama.cpp lanes + geniex NPU
CPU_PORT = 8082                        # Unsloth CPU lane (separate from the GPU gate)
GPU_PORTS = [8081, 8083]               # GPU lane + mail judge; CPU routed separately
NPU_PORT = 18181
DECISION_PORT = int(os.environ.get("LLMNPU_DECISION_PORT", "18182"))
NPU_CTX_TOKENS = 4096          # geniex runs a fixed 4k window
CHARS_PER_TOKEN = 2.5          # conservative for Czech-heavy mail
CACHE_TTL = 15                 # seconds between backend model-list refreshes

LLMNPU_ROOT = Path(os.environ.get("LLMNPU_ROOT", Path.home() / "llmnpu")).expanduser()
JOBS_PATH = LLMNPU_ROOT / "run" / "jobs.json"
JOBS_ARCHIVE = JOBS_PATH.parent          # jobs-YYYY-MM-DD.jsonl, never truncated
JOBS_KEEP = 100                          # jobs.json keeps only the live tail
NPU_CALIB_PATH = JOBS_PATH.parent / "npu_calib.json"
MAX_BODY_BYTES = 16 * 1024 * 1024        # request body cap (ordinary + chunked)
RESPONSE_TAIL_BYTES = 4 * 1024 * 1024    # metadata-only response buffer tail
NPU_CALIB_ALPHA = 0.2                    # EWMA weight of a new chars/token sample
_jobs_lock = threading.Lock()
_calib_lock = threading.Lock()

# One GPU task at a time: the gate below serialises them, _gpu_info names the
# holder so a refusal can say exactly what is running.
GPU_QUEUE_WAIT = float(os.environ.get("LLMNPU_GPU_QUEUE_WAIT", "600"))
GPU_QUEUE_MAX = int(os.environ.get("LLMNPU_GPU_QUEUE_MAX", "8"))
# Blocked client writes must fail, not hang: on this stack a suspended laptop
# or a dead TUI leaves the socket open with a zero window, and an untimed
# send() blocks forever inside the request handler — holding the GPU gate.
CLIENT_WRITE_TIMEOUT = float(os.environ.get("LLMNPU_CLIENT_WRITE_TIMEOUT", "60"))


def _gateway_host(environ=None):
    """Bind host from GATEWAY_HOST, defaulting to localhost-only."""
    env = os.environ if environ is None else environ
    host = (env.get("GATEWAY_HOST") or "").strip()
    return host or "127.0.0.1"


GATEWAY_HOST = _gateway_host()


class GpuGate:
    """FIFO single-owner gate for the GPU.

    A plain ``Lock.acquire(timeout=...)`` is not fair: a stream of short
    title/tags calls could starve a long chat. Tickets are served strictly in
    arrival order, and a waiter that times out leaves the queue cleanly.
    ``acquire`` returns the waited seconds, ``"full"`` when the queue is at
    GPU_QUEUE_MAX, or ``None`` when the wait budget ran out.
    """

    def __init__(self):
        self._cv = threading.Condition()
        self._owner = None
        self._waiters = []          # tickets, oldest first

    def acquire(self, jid, timeout):
        t0 = time.monotonic()
        ticket = object()
        with self._cv:
            if len(self._waiters) >= GPU_QUEUE_MAX:
                return "full"
            self._waiters.append(ticket)
            try:
                while self._owner is not None or self._waiters[0] is not ticket:
                    left = timeout - (time.monotonic() - t0)
                    if left <= 0:
                        return None
                    self._cv.wait(left)
                self._waiters.pop(0)
                self._owner = jid
                return round(time.monotonic() - t0, 2)
            finally:
                if ticket in self._waiters:
                    self._waiters.remove(ticket)
                    self._cv.notify_all()

    def release(self):
        with self._cv:
            self._owner = None
            self._cv.notify_all()

    def snapshot(self):
        with self._cv:
            return self._owner, len(self._waiters)


_gpu_gate = GpuGate()
_gpu_info_lock = threading.Lock()
_gpu_info = {"job": None, "model": None, "started": None}

# Optional: GPU models that may transparently use an NPU model when the GPU is
# busy (the README's planned fallback chain). Empty by default — the judge is
# kept on tev1 for quality. Example: {"judge": "NPU/Qwen3-0.6B:W4A16"}
NPU_FALLBACK = {
}

# Generic client alias: request model "local" and the gateway targets whichever
# GPU model the panel has loaded. Model swaps then need no client config edits
# (Vibe / OpenCode / Open WebUI can all use "local"). Named model requests stay
# strict (informative 503 when that specific model is not loaded).
# Logical model aliases: a client can keep a stable name while the panel loads
# the real model under its own name (on any GPU slot). "judge" remains a valid
# alias for older scripts, but judge.py now asks for the real model directly.
MODEL_ALIASES = {"judge": "tev1-4b"}

LOCAL_ALIAS = {"local"}


# ---------------------------------------------------------------- job ledger
def _load_jobs():
    try:
        with open(JOBS_PATH) as fh:
            return json.load(fh)
    except Exception:
        return {"next": 1, "jobs": []}


def _save_jobs(data):
    JOBS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = JOBS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, JOBS_PATH)


def _job_archive(job):
    """Append a terminal job to the daily, never-truncated archive.

    jobs.json keeps only the last JOBS_KEEP entries so the panel can poll it
    cheaply; at mail-run rates (tens of judge calls per minute) that used to
    mean the whole job history evaporated within hours. The archive is one
    JSON line per finished job in ~/llmnpu/run/jobs-YYYY-MM-DD.jsonl
    (~200 B/job, no rotation needed).
    """
    try:
        day = time.strftime("%Y-%m-%d", time.localtime(job.get("ts") or time.time()))
        path = JOBS_ARCHIVE / f"jobs-{day}.jsonl"
        with open(path, "a") as fh:
            fh.write(json.dumps(job, separators=(",", ":")) + "\n")
    except OSError:
        pass      # archiving must never break request routing


_ACTIVE_JOB_STATES = ("queued", "running")


def _trim_jobs(jobs, keep=JOBS_KEEP):
    """Keep active jobs and the newest finished jobs, preserving list order."""
    jobs = list(jobs)
    if len(jobs) <= keep:
        return jobs
    active = [j for j in jobs if j.get("status") in _ACTIVE_JOB_STATES]
    finished = [j for j in jobs if j.get("status") not in _ACTIVE_JOB_STATES]
    keep_finished = max(0, keep - len(active))
    kept_ids = {id(j) for j in active}
    if keep_finished:
        kept_ids.update(id(j) for j in finished[-keep_finished:])
    return [j for j in jobs if id(j) in kept_ids]


def _job_add(model, decision, detail, status="running"):
    with _jobs_lock:
        data = _load_jobs()
        jid = int(data.get("next", 1))
        data["next"] = jid + 1
        now = time.time()
        active = status in _ACTIVE_JOB_STATES
        job = {
            "id": jid, "ts": now, "model": model, "decision": decision,
            "status": status, "detail": detail,
            "finished": None if active else now,
            "duration": None if active else 0,
        }
        data.setdefault("jobs", []).append(job)
        data["jobs"] = _trim_jobs(data["jobs"])
        if not active:
            _job_archive(job)
        _save_jobs(data)
    return jid


def _job_start(jid, wait, model=None):
    """Promote a queued job to running once it owns the GPU."""
    with _jobs_lock:
        data = _load_jobs()
        for job in data.get("jobs", []):
            if job.get("id") == jid:
                job["status"] = "running"
                job["started"] = time.time()
                job["wait"] = wait
                if model:
                    job["model"] = model
                break
        _save_jobs(data)


def _job_end(jid, status, detail="", extra=None):
    """Close a job. `extra` merges measured fields (usage/timings) into it."""
    with _jobs_lock:
        data = _load_jobs()
        for job in data.get("jobs", []):
            if job.get("id") == jid:
                job["status"] = status
                if detail:
                    job["detail"] = (job.get("detail", "") +
                                     (" · " if job.get("detail") else "") +
                                     detail)[:240]
                job["finished"] = time.time()
                job["duration"] = round(job["finished"] - job["ts"], 2)
                if extra:
                    job.update(extra)
                _job_archive(job)
                break
        _save_jobs(data)


_TERMINAL_JOB_STATES = ("done", "error", "aborted", "refused")


def _job_end_unless_terminal(jid, status, detail=""):
    """Close jid only if no terminal state was recorded for it."""
    with _jobs_lock:
        data = _load_jobs()
        job = next((j for j in data.get("jobs", []) if j.get("id") == jid), None)
        if job is None or job.get("status") in _TERMINAL_JOB_STATES:
            return
    _job_end(jid, status, detail)


def _recover_stale_jobs():
    """Close jobs left 'queued'/'running' by a previous gateway process.

    There is only ever one gateway (port 8080), so when this one starts any
    in-flight entry in the ledger is an orphan. Without this the panel would
    show a phantom task forever after a crash or a manual restart.
    """
    with _jobs_lock:
        data = _load_jobs()
        now = time.time()
        changed = False
        for job in data.get("jobs", []):
            if job.get("status") in ("queued", "running"):
                job["status"] = "error"
                job["detail"] = ((job.get("detail") or "") +
                                 " · gateway restarted")[:240]
                job["finished"] = now
                job["duration"] = round(now - job.get("ts", now), 2)
                _job_archive(job)
                changed = True
        if changed:
            _save_jobs(data)


def _migrate_ledger():
    """Seed the archive from jobs.json the first time this feature runs.

    Without it the panel's lifetime counters would start at zero even though
    jobs.json still holds the recent tail. Runs once (marker: any archive
    file); the stale-job recovery that follows archives its own closing.
    """
    try:
        if any(JOBS_ARCHIVE.glob("jobs-*.jsonl")):
            return
    except OSError:
        return
    with _jobs_lock:
        data = _load_jobs()
        for job in data.get("jobs", []):
            if job.get("status") not in ("queued", "running"):
                _job_archive(job)


# ---------------------------------------------------------------- backends
def _backend_hosts():
    """Backends run on the Windows host, reachable via the WSL NAT gateway."""
    try:
        with open("/proc/net/route") as fh:
            for line in fh.readlines()[1:]:
                parts = line.split()
                if len(parts) > 2 and parts[1] == "00000000":
                    gw = ".".join(str(b) for b in reversed(bytes.fromhex(parts[2])))
                    return gw if gw else "127.0.0.1"
    except OSError:
        pass
    return "127.0.0.1"


_gateway_ip = _backend_hosts()
_model_map = {}          # model name -> port
_map_stamp = 0.0

# Short-lived cache for the GPU busy/probe checks so each request doesn't pay
# 3 closed-port timeouts. 2 s staleness is harmless: the task lock is the gate.
_gpu_cache = {"stamp": 0.0, "models": {}}
_gpu_cache_lock = threading.Lock()


def _port_open(port, timeout=0.5):
    try:
        with socket.create_connection((_gateway_ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def _backend_models(port, timeout=3):
    try:
        with urllib.request.urlopen(f"http://{_gateway_ip}:{port}/v1/models",
                                    timeout=timeout) as r:
            data = json.loads(r.read())
        return [m.get("name") or m.get("id")
                for m in (data.get("models") or data.get("data") or [])
                if m.get("name") or m.get("id")]
    except Exception:
        return []


def _refresh_model_map():
    """Rebuild model -> port from every reachable backend's live /v1/models."""
    global _model_map, _map_stamp
    new_map = {}
    for port in BACKEND_PORTS:
        if not _port_open(port, 0.4):
            continue
        for name in _backend_models(port):
            new_map[name] = port
    # The decision lane (:18182) is decision-only, but its models are listed so
    # clients and the judge probe can see that a decision model is available.
    # Chat never routes here: _gpu_models() only scans GPU_PORTS.
    if _port_open(DECISION_PORT, 0.4):
        for name in _backend_models(DECISION_PORT):
            new_map[name] = DECISION_PORT
    _model_map = new_map
    _map_stamp = time.time()
    print(f"[gateway] map: {_model_map}")


def _gpu_models():
    """model -> port for every GPU backend that is actually answering."""
    now = time.time()
    with _gpu_cache_lock:
        if now - _gpu_cache["stamp"] < 2.0:
            return dict(_gpu_cache["models"])
    out = {}
    for port in GPU_PORTS:
        if not _port_open(port, 0.4):
            continue
        for name in _backend_models(port):
            out[name] = port
    with _gpu_cache_lock:
        _gpu_cache.update(stamp=time.time(), models=out)
    return out


# The CPU lane (:8082, Unsloth build) is a separate single-model server,
# mutually exclusive with the GPU lane. It must NOT go through the GPU gate
# or be labelled "GPU" (jobs 2251-2254, 2026-12-11), so it is scanned apart
# from GPU_PORTS and routed on its own with decision="CPU".
_cpu_cache = {"stamp": 0.0, "models": {}}
_cpu_cache_lock = threading.Lock()


def _cpu_models():
    """model -> port for the Unsloth CPU lane (:8082) when it is answering."""
    now = time.time()
    with _cpu_cache_lock:
        if now - _cpu_cache["stamp"] < 2.0:
            return dict(_cpu_cache["models"])
    out = {}
    if _port_open(CPU_PORT, 0.4):
        out = {name: CPU_PORT for name in _backend_models(CPU_PORT)}
    with _cpu_cache_lock:
        _cpu_cache.update(stamp=time.time(), models=out)
    return out


# ---------------------------------------------------------------- request helpers
def _prompt_chars(body):
    """Characters of user-visible prompt text (the input to the estimators)."""
    chars = 0
    for msg in body.get("messages") or []:
        content = msg.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    chars += len(part.get("text") or "")
        tool_calls = msg.get("tool_calls")
        if tool_calls:
            chars += len(json.dumps(tool_calls))
    return chars


def _est_tokens(body, chars_per_token=None):
    """Prompt size estimate: chars / ratio + output budget.

    The NPU path passes a calibrated ratio (see _calib_update); GPU estimates
    keep the conservative default because they are only informational.
    """
    cpt = chars_per_token or CHARS_PER_TOKEN
    return int(_prompt_chars(body) / cpt) + int(body.get("max_tokens") or 512)


# ---------------------------------------------------------------- NPU calibration
# The NPU window is a hard 4096 tokens. A fixed chars/token constant caused
# both false refusals (estimator too pessimistic) and mid-stream overflow
# (too optimistic), so each model learns its own ratio from the real
# prompt_tokens the backend reports for completed jobs.
def _load_calib():
    try:
        return json.loads(NPU_CALIB_PATH.read_text())
    except Exception:
        return {}


def _cpt_for(model):
    entry = _load_calib().get(model) or {}
    try:
        ratio = float(entry.get("chars_per_token") or CHARS_PER_TOKEN)
    except (TypeError, ValueError):
        ratio = CHARS_PER_TOKEN
    return ratio if 0.5 <= ratio <= 20 else CHARS_PER_TOKEN


def _calib_update(model, chars, prompt_tokens):
    """Fold one completed NPU job into the model's chars/token EWMA."""
    if not chars or not prompt_tokens or prompt_tokens < 32:
        return
    sample = chars / prompt_tokens
    if not 0.5 <= sample <= 20:      # tokenizer/template oddity — ignore it
        return
    with _calib_lock:
        data = _load_calib()
        entry = data.get(model) or {}
        # Seed from the conservative default, not from the first sample: an
        # optimistic first sample could let a borderline NPU request overflow
        # the 4k window mid-stream, while a false refusal is recoverable.
        try:
            prev = float(entry.get("chars_per_token") or CHARS_PER_TOKEN)
        except (TypeError, ValueError):
            prev = CHARS_PER_TOKEN
        ratio = prev * (1 - NPU_CALIB_ALPHA) + sample * NPU_CALIB_ALPHA
        data[model] = {
            "chars_per_token": round(ratio, 3),
            "samples": int(entry.get("samples") or 0) + 1,
            "updated": round(time.time(), 0),
        }
        try:
            NPU_CALIB_PATH.write_text(json.dumps(data, indent=1))
        except OSError:
            pass


def _response_meta(body):
    """Pull real token counts / throughput out of the proxied backend answer.

    Non-streaming answers carry OpenAI `usage` plus llama.cpp `timings`. SSE
    streams only carry them if the client asked for stream usage, so as a
    fallback we count data events (one per generated step) — enough for
    trend graphs, while judge.py (non-streaming) gets exact numbers.
    """
    if not body:
        return {}
    text = body.decode("utf-8", "ignore")
    meta = {}
    if text.lstrip().startswith("data:"):
        events = 0
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            events += 1
            try:
                obj = json.loads(payload)
            except Exception:
                continue
            if isinstance(obj, dict):
                if isinstance(obj.get("usage"), dict) and obj["usage"]:
                    meta["usage"] = obj["usage"]
                if isinstance(obj.get("timings"), dict) and obj["timings"]:
                    meta["timings"] = obj["timings"]
        if "usage" not in meta and events:
            meta["sse_events"] = events
        return meta
    try:
        obj = json.loads(text)
    except Exception:
        return meta
    if isinstance(obj, dict):
        for key in ("usage", "timings"):
            if isinstance(obj.get(key), dict) and obj[key]:
                meta[key] = obj[key]
    return meta


def _client_label(headers):
    ua = (headers.get("User-Agent") or "").lower()
    for key in ("vibe", "opencode", "curl", "wget", "python"):
        if key in ua:
            return key
    return "client"


# ---- Thinking-channel handling ------------------------------------------
# Gemma on GenieX emits "<|channel>thought\n...<channel|>" before the answer.
# Open WebUI does not recognise that marker, so the raw analysis would show
# up as the reply (and a small max_tokens truncates it into gibberish).
CHANNEL_OPEN = "<|channel>"
CHANNEL_CLOSE = "<channel|>"
NO_ANSWER = ("(the NPU model spent its whole budget on internal reasoning "
             "and produced no answer — try again, or use a GPU model)")


def _strip_thought(text):
    """Drop every <|channel>...</channel|> span, keeping the answer that follows."""
    while CHANNEL_OPEN in text:
        start = text.index(CHANNEL_OPEN)
        end = text.find(CHANNEL_CLOSE, start)
        if end == -1:
            text = text[:start]          # truncated mid-thought: no answer yet
        else:
            text = text[:start] + text[end + len(CHANNEL_CLOSE):]
    return text.lstrip("\n")


class _ChannelFilter:
    """Incremental version of _strip_thought for SSE delta content."""

    def __init__(self):
        self.buf = ""
        self.mode = "undecided"          # undecided | suppress | passthrough
        self.dropped = False

    def feed(self, text):
        if not text:
            return ""
        if self.mode == "passthrough":
            return text
        self.buf += text
        if self.mode == "undecided":
            if not CHANNEL_OPEN.startswith(self.buf[:len(CHANNEL_OPEN)]):
                out, self.buf, self.mode = self.buf, "", "passthrough"
                return out
            if len(self.buf) < len(CHANNEL_OPEN):
                return ""
            self.mode = "suppress"
            self.dropped = True
        end = self.buf.find(CHANNEL_CLOSE)
        if end == -1:
            return ""
        out = self.buf[end + len(CHANNEL_CLOSE):]
        self.buf, self.mode = "", "passthrough"
        return out.lstrip("\n")

    def finish(self):
        if self.mode == "undecided":
            out, self.buf = self.buf, ""
            return out
        return ""


class _NoAnswerFilter:
    """Stream filter: strips thinking channels; emits a note if none survived."""

    def __init__(self):
        self.filter = _ChannelFilter()
        self.emitted = False
        self.suppressed = False

    def feed(self, text):
        out = self.filter.feed(text)
        if out.strip():
            self.emitted = True
        if self.filter.dropped:
            self.suppressed = True
        return out

    def finish(self):
        out = self.filter.finish()
        if out.strip():
            self.emitted = True
        return out


class _BodyTooLarge(Exception):
    """Raised when a request body exceeds MAX_BODY_BYTES."""


def _check_body_limit(size, limit=None):
    """Return size when within the cap, else raise _BodyTooLarge."""
    if limit is None:
        limit = MAX_BODY_BYTES
    if size > limit:
        raise _BodyTooLarge(f"request body exceeds {limit} bytes")
    return size


def _append_tail(buf, chunk, limit=None):
    """Append bytes to buf while retaining only the last limit bytes."""
    if limit is None:
        limit = RESPONSE_TAIL_BYTES
    buf.extend(chunk)
    if len(buf) > limit:
        del buf[:-limit]
    return buf


def _sse_is_done(line):
    return line.startswith("data:") and line[5:].strip() == "[DONE]"


def _sanitize_answer_json(raw):
    """Strip thinking channels from a non-streaming chat.completion body."""
    try:
        obj = json.loads(raw)
    except Exception:
        return raw
    changed = False
    for choice in obj.get("choices") or []:
        message = choice.get("message") or {}
        content = message.get("content")
        if isinstance(content, str) and CHANNEL_OPEN in content:
            clean = _strip_thought(content)
            message["content"] = clean if clean.strip() else NO_ANSWER
            changed = True
    return json.dumps(obj, ensure_ascii=False).encode() if changed else raw



class Handler(SimpleHTTPRequestHandler):
    # ---- request bodies: Content-Length or Transfer-Encoding: chunked ----
    def _read_body(self):
        """Read the request body. Some clients (Tether's relay among them)
        stream with chunked encoding and no Content-Length."""
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            raw = bytearray()
            while True:
                line = self.rfile.readline(65536)
                if not line:
                    break
                size = int(line.split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while True:  # discard trailers up to the blank line
                        line = self.rfile.readline(65536)
                        if line in (b"\r\n", b"\n", b""):
                            break
                    break
                _check_body_limit(len(raw) + size)
                raw.extend(self.rfile.read(size))
                self.rfile.read(2)  # trailing CRLF after each chunk
            return bytes(raw) or b"{}"
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length < 0:
            length = 0
        _check_body_limit(length)
        return self.rfile.read(length) if length else b"{}"

    def _read_body_error(self):
        """Read the body, or send HTTP 413 and return None when too large."""
        try:
            return self._read_body()
        except _BodyTooLarge:
            self.close_connection = True
            self._error(413, f"request body too large (limit "
                             f"{MAX_BODY_BYTES} bytes)")
            return None

    # ---- GET: /health aggregates, /v1/models merged from all backends ----
    def do_GET(self):
        if self.path == "/health":
            up = {port: _port_open(port, 0.5) for port in BACKEND_PORTS}
            self._json({"status": "ok" if any(up.values()) else "down",
                        "backends": up})
        elif self.path == "/v1/models":
            if time.time() - _map_stamp > CACHE_TTL:
                _refresh_model_map()
            merged = [{"id": name, "object": "model", "owned_by": f"port-{port}"}
                      for name, port in _model_map.items()]
            self._json({"object": "list", "data": merged})
        else:
            self.send_error(404)

    # ---- POST: route by model, enforcing NPU-first + one GPU task ----
    def do_POST(self):
        if self.path == "/v1/decisions":
            self._decisions()
            return
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        raw = self._read_body_error()
        if raw is None:
            return
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            self._error(400, "invalid JSON body")
            return

        model = str(body.get("model") or "")
        est = _est_tokens(body)
        client = _client_label(self.headers)

        # ---- 1. NPU-first -------------------------------------------------
        if model.startswith("NPU/"):
            if not _port_open(NPU_PORT):
                self._refused(model, "NPU", 503,
                              "NPU server is not running — start it in the llmnpu panel.")
                return
            cpt = _cpt_for(model)          # learned from earlier real usage
            # GenieX chat models are plain (no function calling). Clients such
            # as Open WebUI over Tether may still send builtin-tool schemas,
            # which blow past the 4k window without adding anything useful.
            tools = body.pop("tools", None)
            for key in ("tool_choice", "functions", "function_call"):
                body.pop(key, None)
            tool_chars = len(json.dumps(tools)) if tools else 0
            if os.environ.get("NPU_DEBUG"):
                try:
                    with open("/tmp/opencode/npu_last.json", "w") as fh:
                        json.dump(body, fh, ensure_ascii=False, indent=1)
                    print("[npu] roles=" + ", ".join(
                        f"{m.get('role')}:{len(str(m.get('content')))}:"
                        f"{str(m.get('content'))[:60]!r}"
                        for m in body.get("messages", [])), flush=True)
                except Exception as exc:  # noqa: BLE001
                    print("[npu] debug dump failed:", exc, flush=True)
            # GenieX chat templates do not understand tool messages. Open WebUI
            # implements memory as a builtin tool, so it appends a trailing
            # role=tool "<memory_context>" message plus an empty assistant
            # placeholder; small models derail on that. Tools are stripped
            # above, so these leftovers carry nothing the NPU can use.
            kept, dropped = [], 0
            for message in body.get("messages") or []:
                role = message.get("role")
                if role == "tool":
                    dropped += 1
                    continue
                if (role == "assistant" and not message.get("content")
                        and not message.get("tool_calls")):
                    dropped += 1
                    continue
                kept.append(message)
            if dropped:
                body["messages"] = kept
            # Gemma on GenieX "thinks" before answering and needs room for it;
            # a client default of 512 tokens truncates the analysis mid-word
            # and the user sees gibberish. Reserve a fair output budget.
            prompt_est = int(_prompt_chars(body) / cpt)
            wanted = int(body.get("max_tokens") or 512)
            budget = NPU_CTX_TOKENS - prompt_est - 64
            if budget <= 0:
                self._refused(model, "NPU", 413,
                              f"prompt needs ~{prompt_est} tokens "
                              f"({cpt:.2f} chars/token, calibrated); the NPU "
                              f"window is {NPU_CTX_TOKENS}. Use a GPU model "
                              "for long context.")
                return
            body["max_tokens"] = min(max(wanted, 1280), budget)
            est = prompt_est + body["max_tokens"]
            # Gemma on GenieX can burn the whole window inside its
            # <|channel>thought preamble and never emit an answer. The engine
            # honours enable_thinking; off is the sane default on a 4k NPU.
            # An explicit client value (top level or template kwarg) wins.
            kwargs = body.get("chat_template_kwargs") or {}
            if "enable_thinking" not in kwargs:
                body.setdefault("enable_thinking", False)
            thinking = body.get("enable_thinking", kwargs.get("enable_thinking"))
            jid = _job_add(model, "NPU", f"~{est} tok · {client}")
            print(f"[npu] {model} prompt_chars={_prompt_chars(body)} "
                  f"tools_chars={tool_chars} dropped={dropped} est={est} "
                  f"max_tokens={body['max_tokens']} think={thinking}", flush=True)
            meta = self._forward(jid, NPU_PORT, json.dumps(body).encode(),
                                 sanitize=True)
            usage = (meta or {}).get("usage") or {}
            _calib_update(model, _prompt_chars(body), usage.get("prompt_tokens"))
            return

        # ---- 2. CPU lane: Unsloth build on :8082 -------------------------
        # A separate single-model server, mutually exclusive with the GPU
        # lane. It never takes the GPU gate and its jobs are labelled "CPU":
        # OpenCode's "unsloth" provider now reaches it through this gateway
        # (:8080) so the jobs actually land in the shared ledger.
        cpu = _cpu_models()
        if model in LOCAL_ALIAS and not _gpu_models() and len(cpu) == 1:
            # "local" still resolves when the CPU lane is the only one up
            model = next(iter(cpu))
            body["model"] = model
        if model in cpu:
            jid = _job_add(model, "CPU", f"~{est} tok · :{cpu[model]} · {client}")
            try:
                self._forward(jid, cpu[model], json.dumps(body).encode())
            finally:
                _job_end_unless_terminal(jid, "error",
                                         "handler exited without terminal status")
            return

        # ---- 3. GPU: one model, one task ---------------------------------
        requested = model
        gpu = _gpu_models()
        if not gpu:
            self._refused(model, "GPU", 503,
                          "no GPU model loaded — start one in the llmnpu panel."
                          " (Still loading? Retry in a few seconds.)",
                          retry_after=15)
            return
        if model in LOCAL_ALIAS:
            if len(gpu) == 1:
                model = next(iter(gpu))
                body["model"] = model
            else:
                self._refused("local", "GPU", 503,
                              f"'local' is ambiguous — several GPU models are "
                              f"loaded: {', '.join(sorted(gpu))}.")
                return
        alias = MODEL_ALIASES.get(model)
        if alias:
            if alias not in gpu:
                self._refused(requested, "GPU", 503,
                              f"'{requested}' needs '{alias}', which is not "
                              "loaded. Start it in the llmnpu panel.")
                return
            model = alias
            body["model"] = model
        if model not in gpu:
            npu_model = NPU_FALLBACK.get(model)
            if npu_model and _port_open(NPU_PORT) and est <= NPU_CTX_TOKENS:
                body["model"] = npu_model
                body.pop("tools", None)
                for key in ("tool_choice", "functions", "function_call"):
                    body.pop(key, None)
                jid = _job_add(f"{model} -> {npu_model}", "NPU-fallback",
                               f"~{est} tok · {client}")
                self._forward(jid, NPU_PORT, json.dumps(body).encode(),
                              sanitize=True)
                return
            loaded = ", ".join(f"{name} (:{port})" for name, port in gpu.items())
            self._refused(model, "GPU", 503,
                          f"GPU is busy with {loaded}; '{model}' is not loaded. "
                          "Stop/switch the GPU model in the panel.")
            return
        port = gpu[model]
        jid = _job_add(model, "GPU", f"~{est} tok · :{port} · {client}",
                       status="queued")
        wait = _gpu_gate.acquire(jid, GPU_QUEUE_WAIT)
        if wait == "full":
            _job_end(jid, "refused", f"GPU queue full ({GPU_QUEUE_MAX} waiting)")
            self._error(503,
                        f"GPU queue is full ({GPU_QUEUE_MAX} requests already "
                        "waiting). Retry in ~10s.", retry_after=10)
            return
        if wait is None:
            with _gpu_info_lock:
                info = dict(_gpu_info)
            held = (f"'{info.get('model')}' (job {info.get('job')}, "
                    f"{int(time.time() - (info.get('started') or time.time()))}s)")
            _job_end(jid, "refused",
                     f"GPU still busy after {int(GPU_QUEUE_WAIT)}s: {held}")
            self._error(503,
                        f"GPU stayed busy for {int(GPU_QUEUE_WAIT)}s with {held}. "
                        "Retry in ~10s.", retry_after=10)
            return

        with _gpu_info_lock:
            _gpu_info.update(job=jid, model=model, started=time.time())
        try:
            # The panel may have swapped or stopped the model while we queued.
            live = _gpu_models()
            if requested in LOCAL_ALIAS:
                if len(live) != 1:
                    _job_end(jid, "error", "model changed while queued")
                    self._error(503,
                                "the loaded GPU model changed while this request "
                                "was queued; retry.", retry_after=5)
                    return
                model = next(iter(live))
            elif model not in live:
                _job_end(jid, "error", "model unloaded while queued")
                self._error(503,
                            f"'{model}' is no longer loaded (the model changed "
                            "while this request was queued); retry.", retry_after=5)
                return
            if body.get("model") != model:
                body["model"] = model
            _job_start(jid, wait, model)
            self._forward(jid, live[model], json.dumps(body).encode())
        finally:
            # Invariant: a handler that exits must never leave a phantom
            # 'running' job behind (the panel and the queue gate trust this).
            _job_end_unless_terminal(jid, "error",
                                     "handler exited without terminal status")
            with _gpu_info_lock:
                _gpu_info.update(job=None, model=None, started=None)
            _gpu_gate.release()

    # ---- local NPU decision lane (GenieX d1 models) ----------------------
    def _decisions(self):
        """Proxy a structured decision request to the NPU decision server.

        GenieX v0.11 keeps a d1 decision model resident on the Hexagon NPU and
        scores one batch of up to 64 questions per request (option letter +
        probability per question). It is a separate lane from the chat
        backends because d1 models are decision-only (they reject chat).
        """
        raw = self._read_body_error()
        if raw is None:
            return
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            self._error(400, "invalid JSON body")
            return
        model = str(body.get("model") or "")
        if not _port_open(DECISION_PORT):
            self._refused(model, "NPU-decide", 503,
                          "decision server is not running — start "
                          "serve_decide.bat (the caller falls back to the GPU "
                          "judge when it is available).")
            return
        n = len(body.get("questions") or [])
        jid = _job_add(model, "NPU-decide",
                       f"· {n} question(s) · {_client_label(self.headers)}")
        self._forward(jid, DECISION_PORT, raw, path="/v1/decisions")

    # ---- proxying ---------------------------------------------------------
    def _forward(self, jid, port, raw, path="/v1/chat/completions",
                 sanitize=False):
        """Proxy one completion; returns measured meta (usage/timings) or None.

        Backend failures and client disconnects are recorded differently on
        purpose: a client that goes away is "aborted" (it says nothing about
        the stack's health), while a backend that dies or times out is an
        "error".

        sanitize=True strips GenieX/Gemma thinking channels from the answer
        (JSON and SSE), since clients do not understand them.
        """
        url = f"http://{_gateway_ip}:{port}{path}"
        req = urllib.request.Request(url, data=raw,
                                     headers={"Content-Type": "application/json"})
        try:
            # 900 s: long-form generations on the GPU lane run at ~9 t/s, so a
            # full letter rewrite (~3k tokens) needs ~6 min; 300 s cut them
            # off with a 504 right before the answer finished.
            resp = urllib.request.urlopen(req, timeout=900)
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            _job_end(jid, "error", f"backend HTTP {exc.code}")
            try:
                self.send_response(exc.code)
                self.send_header("Content-Type",
                                 exc.headers.get("Content-Type", "application/json"))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                pass
            return None
        except (socket.timeout, TimeoutError):
            _job_end(jid, "error", "backend timeout")
            self._error(504, f"gateway: backend :{port} timed out")
            return None
        except Exception as exc:  # noqa: BLE001
            _job_end(jid, "error", f"backend unreachable: {str(exc)[:140]}")
            self._error(502, f"gateway: backend :{port} failed: {exc}")
            return None
        try:
            # A client that stops reading (suspended laptop, dead TUI, stalled
            # proxy) must not wedge the GPU gate: the send below raises after
            # CLIENT_WRITE_TIMEOUT instead of blocking forever.
            try:
                self.connection.settimeout(CLIENT_WRITE_TIMEOUT)
            except OSError:
                pass
            try:
                self.send_response(resp.status)
                self.send_header("Content-Type",
                                 resp.headers.get("Content-Type", "application/json"))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
            except OSError:
                _job_end(jid, "aborted", "client disconnected")
                return None
            buf = bytearray()
            is_sse = "text/event-stream" in (resp.headers.get("Content-Type") or "")
            if sanitize and is_sse:
                filt = _NoAnswerFilter()

                def emit(text):
                    try:
                        self.wfile.write(text.encode("utf-8"))
                        self.wfile.flush()
                        return True
                    except OSError:
                        return False

                def rewrite(line):
                    if line.startswith("data:"):
                        payload = line[5:].strip()
                        if payload and payload != "[DONE]":
                            try:
                                obj = json.loads(payload)
                            except Exception:
                                return line
                            for choice in obj.get("choices") or []:
                                delta = choice.get("delta") or {}
                                if isinstance(delta.get("content"), str):
                                    delta["content"] = filt.feed(delta["content"])
                            return "data: " + json.dumps(obj, ensure_ascii=False)
                    return line

                pending = b""
                done_lines = []
                while True:
                    try:
                        chunk = resp.read(8192)
                    except (socket.timeout, TimeoutError):
                        _job_end(jid, "error", "backend timeout mid-stream")
                        return None
                    except Exception as exc:  # noqa: BLE001
                        _job_end(jid, "error",
                                 f"backend died mid-stream: {str(exc)[:120]}")
                        return None
                    if not chunk:
                        break
                    _append_tail(buf, chunk)
                    pending += chunk
                    while b"\n" in pending:
                        line_bytes, pending = pending.split(b"\n", 1)
                        line = line_bytes.decode("utf-8", "replace")
                        if _sse_is_done(line):
                            done_lines.append(line)
                            continue
                        if not emit(rewrite(line) + "\n"):
                            _job_end(jid, "aborted", "client disconnected")
                            return None
                if pending:
                    line = pending.decode("utf-8", "replace")
                    if _sse_is_done(line):
                        done_lines.append(line)
                    elif not emit(rewrite(line) + "\n"):
                        _job_end(jid, "aborted", "client disconnected")
                        return None
                tail = filt.finish()
                if tail.strip():
                    event = {"id": "", "object": "chat.completion.chunk",
                             "created": int(time.time()), "model": "",
                             "choices": [{"index": 0, "delta": {"content": tail},
                                          "finish_reason": None}]}
                    if not emit("data: " + json.dumps(event) + "\n\n"):
                        _job_end(jid, "aborted", "client disconnected")
                        return None
                if filt.suppressed and not filt.emitted:
                    note = {"id": "", "object": "chat.completion.chunk",
                            "created": int(time.time()), "model": "",
                            "choices": [{"index": 0, "delta": {"content": NO_ANSWER},
                                         "finish_reason": None}]}
                    if not emit("data: " + json.dumps(note) + "\n\n"):
                        _job_end(jid, "aborted", "client disconnected")
                        return None
                for done_line in done_lines:
                    if not emit(done_line + "\n"):
                        _job_end(jid, "aborted", "client disconnected")
                        return None
            else:
                full_body = bytearray() if sanitize else None
                while True:
                    try:
                        chunk = resp.read(8192)
                    except (socket.timeout, TimeoutError):
                        _job_end(jid, "error", "backend timeout mid-stream")
                        return None
                    except Exception as exc:  # noqa: BLE001
                        _job_end(jid, "error",
                                 f"backend died mid-stream: {str(exc)[:120]}")
                        return None
                    if not chunk:
                        break
                    if sanitize:
                        full_body.extend(chunk)
                        continue                      # JSON is sent after the loop
                    _append_tail(buf, chunk)          # tail kept for usage/timings
                    try:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except OSError:
                        _job_end(jid, "aborted", "client disconnected")
                        return None
                if sanitize:
                    try:
                        self.wfile.write(_sanitize_answer_json(bytes(full_body)))
                        self.wfile.flush()
                    except OSError:
                        _job_end(jid, "aborted", "client disconnected")
                        return None
            meta_body = bytes(full_body) if sanitize and not is_sse else bytes(buf)
            meta = _response_meta(meta_body)
            _job_end(jid, "done", "ok", meta)
            return meta
        finally:
            try:
                resp.close()
            except Exception:
                pass

    # ---- small helpers ----------------------------------------------------
    def _refused(self, model, decision, code, msg, retry_after=None):
        _job_add(model, decision, f"REFUSED: {msg}", status="refused")
        self._error(code, msg, retry_after=retry_after)

    def _error(self, code, msg, retry_after=None):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        if retry_after is not None:
            self.send_header("Retry-After", str(int(retry_after)))
        self.end_headers()
        try:
            self.wfile.write(json.dumps(
                {"error": {"message": msg, "type": "gateway_refused", "code": code}}
            ).encode())
        except OSError:   # client went away
            pass

    def _json(self, obj, code=200):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(json.dumps(obj).encode())
        except OSError:   # client went away
            pass


def main():
    host = _gateway_host()
    server = ThreadingHTTPServer((host, 8080), Handler)
    # Only a gateway that actually owns the port may close orphaned ledger
    # entries (a second instance failing to bind must not touch live jobs).
    _migrate_ledger()
    _recover_stale_jobs()
    print(f"[gateway] serving on {host}:8080 -> backends", BACKEND_PORTS)
    print(f"[gateway] job ledger: {JOBS_PATH}")
    server.serve_forever()


if __name__ == "__main__":
    main()
