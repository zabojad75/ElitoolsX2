#!/usr/bin/env python3
"""eval_decision_npu.py — compare an NPU decision model with the tev1-4b verdicts.

The corpus is the mail already judged in `classify` (judged_by='tev1-4b'):
for a sample of messages we rebuild the exact `state` judge.py sends, ask the
candidate model the same three questions, and report agreement + latency.

Two modes:
  decide  — GenieX v0.11 `/v1/decisions` (Liquid d1-*): one request, 3 questions,
            returns choice + probabilities.
  chat    — `/v1/chat/completions` with the judge.py prompts (Tev1-*): 3 requests,
            max_tokens=2, thinking off.

Usage:
  python3 eval_decision_npu.py --model LiquidAI/d1-2B-GGUF:Q4_0
  python3 eval_decision_npu.py --mode chat --model local/tev1-0.8b-q4_0:Q4_0
  python3 eval_decision_npu.py --limit 60 --port 18183

The script starts its own GenieX server on --port (default 18182) with the CLI
cache as data dir, then stops it. Results append to
~/llmnpu/benchmarks/decision_npu_<date>.jsonl.
"""
import argparse
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mailutil  # noqa: E402

WIN_USER = os.environ.get("WINUSER") or os.environ.get("USERNAME") or os.environ.get("USER") or "user"
GENIEX = os.environ.get("GENIEX_EXE_WIN", f"C:\\Users\\{WIN_USER}\\AppData\\Local\\GenieX CLI\\geniex.exe")
GENIEX_WSL = os.environ.get("LLMNPU_GENIEX_WSL", f"/mnt/c/Users/{WIN_USER}/AppData/Local/GenieX CLI/geniex.exe")
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mailstore.db")
OUT_DIR = os.path.expanduser("~/llmnpu/benchmarks")
SENT_FOLDER = "INBOX/Sent"

Q_NEEDS = {
    "name": "needs_reply", "type": "choice",
    "instructions": "Does the recipient need to reply or act?",
    "choices": [{"value": "A", "description": "Yes, reply or act needed"},
                {"value": "B", "description": "No, informational only"}],
}
Q_DUE = {
    "name": "due", "type": "choice",
    "instructions": "When does this email require action by the recipient?",
    "choices": [{"value": "A", "description": "today"},
                {"value": "B", "description": "this week"},
                {"value": "C", "description": "no deadline"}],
}
Q_URG = {
    "name": "urgency", "type": "choice",
    "instructions": "How urgent is this email?",
    "choices": [{"value": "A", "description": "high"},
                {"value": "B", "description": "medium"},
                {"value": "C", "description": "low"}],
}
# judge.py's letter -> semantic mappings
DUE_MAP = {"A": "today", "B": "week", "C": "none"}
URG_MAP = {"A": "hi", "B": "md", "C": "lo"}
FIELD_MAPS = {
    "needs_reply": {"A": 1, "B": 0},
    "due": DUE_MAP,
    "urgency": URG_MAP,
}
FIELDS = ("needs_reply", "due", "urgency")
TRIM_BUCKETS = (800, 1200, 1800, 2400)


def parse_letter(answer, qname):
    """Strictly parse one chat answer to its exact option letter."""
    if not isinstance(answer, str):
        raise ValueError(f"{qname}: answer is not a string: {answer!r}")
    letter = answer.strip().upper()
    if letter not in FIELD_MAPS[qname]:
        raise ValueError(f"{qname}: expected one of "
                         f"{'/'.join(sorted(FIELD_MAPS[qname]))}, got {answer!r}")
    return letter


def evaluate_field_answers(raw):
    """Turn per-field raw letters into pred/valid/errors maps.

    Missing or invalid answers are explicitly invalid (pred=None) so they
    never count as prediction 0/none/lo in the metrics.
    """
    pred, valid, errors = {}, {}, {}
    for qname in FIELDS:
        value = raw.get(qname)
        mapping = FIELD_MAPS[qname]
        if isinstance(value, str) and value in mapping:
            pred[qname] = mapping[value]
            valid[qname] = True
        else:
            pred[qname] = None
            valid[qname] = False
            errors[qname] = f"invalid {qname} choice: {value!r}"
    return pred, valid, errors


def parse_decision_answers(out):
    """Extract the raw choice letters from a /v1/decisions response."""
    if not isinstance(out, dict):
        raise ValueError("decision response is not a JSON object")
    answers = out.get("answers")
    if not isinstance(answers, list):
        raise ValueError("decision response has no answers list")
    by_name = {}
    for answer in answers:
        if isinstance(answer, dict) and isinstance(answer.get("name"), str):
            by_name[answer["name"]] = answer
    raw = {}
    for qname in FIELDS:
        ans = by_name.get(qname)
        raw[qname] = ans.get("choice") if isinstance(ans, dict) else None
    return raw


def trim_bucket(used, buckets=TRIM_BUCKETS):
    """Smallest configured cap >= the body length actually used."""
    ordered = sorted(buckets)
    for bucket in ordered:
        if used <= bucket:
            return bucket
    return ordered[-1]


def summarize_results(rows):
    """Aggregate per-field validity, agreement and successful latency.

    Only a field explicitly marked valid contributes to that field's
    denominator, agreement and latency (and only fully-valid rows to the
    all-three metrics). Failed responses are reported separately.
    """
    valid = {k: 0 for k in FIELDS}
    agree = {k: 0 for k in FIELDS}
    failed = {k: 0 for k in FIELDS}
    latency_by_field = {k: [] for k in FIELDS}
    all3_valid = 0
    all3_agree = 0
    successful_row_latency = []
    for row in rows:
        stored = row.get("stored") or {}
        pred = row.get("pred") or {}
        row_valid = row.get("valid") or {}
        row_valid_count = 0
        field_latencies = row.get("field_latency_s")
        for k in FIELDS:
            if not row_valid.get(k):
                failed[k] += 1
                continue
            valid[k] += 1
            row_valid_count += 1
            if pred.get(k) == stored.get(k):
                agree[k] += 1
            if isinstance(field_latencies, dict):
                lat = field_latencies.get(k)
            else:
                lat = row.get("latency_s")
            if lat is not None:
                latency_by_field[k].append(lat)
        if row_valid_count == len(FIELDS):
            all3_valid += 1
            if all(pred.get(k) == stored.get(k) for k in FIELDS):
                all3_agree += 1
            if row.get("latency_s") is not None:
                successful_row_latency.append(row["latency_s"])
    return {
        "total": len(rows),
        "valid": valid,
        "agree": agree,
        "failed": failed,
        "all3_valid": all3_valid,
        "all3_agree": all3_agree,
        "latency_by_field": latency_by_field,
        "latency": successful_row_latency,
    }


def _latency_stats(values):
    if not values:
        return "n/a"
    ordered = sorted(values)
    median = ordered[len(ordered) // 2]
    p95 = ordered[min(int(len(ordered) * 0.95), len(ordered) - 1)]
    return (f"median {median:.3f}s | p95 {p95:.3f}s | "
            f"max {ordered[-1]:.3f}s")

CHAT_PROMPTS = {
    "needs_reply": (
        "You are a decision model. Given an email state, decide if the recipient needs to reply or act. Answer with exactly one letter.",
        "State: {state}\n\nQuestion: Does the recipient need to reply or act?\nOptions: A: Yes, reply or act needed B: No, informational only\nAnswer with exactly one letter.",
    ),
    "due": (
        "You are a decision model. Given an email state, judge when it requires attention.",
        "State: {state}\n\nQuestion: When does this email require action by the recipient?\nOptions: A: today B: this week C: no deadline\nAnswer with exactly one letter.",
    ),
    "urgency": (
        "You are a decision model. Given an email state, judge how urgently it needs handling.",
        "State: {state}\n\nQuestion: How urgent is this email?\nOptions: A: high B: medium C: low\nAnswer with exactly one letter.",
    ),
}


def gateway_ip():
    for line in open("/proc/net/route").readlines()[1:]:
        p = line.split()
        if len(p) > 2 and p[1] == "00000000":
            return ".".join(str(b) for b in reversed(bytes.fromhex(p[2])))
    return "127.0.0.1"


HOST = gateway_ip()


def start_server(port, log_path):
    log = open(log_path, "wb")
    # Bind the Windows-side address reachable from this WSL guest rather than
    # every interface on the machine. GENIEX_EVAL_HOST is an explicit override
    # for a different WSL/network layout.
    bind_host = (os.environ.get("GENIEX_EVAL_HOST") or HOST).strip() or HOST
    proc = subprocess.Popen(
        [GENIEX_WSL, "serve", "--host", f"{bind_host}:{port}", "--keepalive", "999999"],
        stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    end = time.time() + 120
    while time.time() < end:
        try:
            socket.create_connection((HOST, port), timeout=1).close()
            return proc, log
        except OSError:
            time.sleep(1)
    proc.kill()
    raise SystemExit(f"geniex serve did not come up on :{port} (see {log_path})")


def http_json(url, payload=None, timeout=300):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
        try:
            return 200, json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            return 502, f"invalid JSON response: {exc}"
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "ignore")[:400]
    except Exception as exc:  # noqa: BLE001 (request failure -> field invalid)
        return 503, f"{type(exc).__name__}: {exc}"


def sample_messages(db, limit):
    rows = db.execute(
        """SELECT m.id, m.subject, m.body_text, m.from_addr, m.thread_key,
                  m.received, m.my_role, c.needs_reply, c.due, c.urgency
           FROM messages m JOIN classify c ON c.msg_rowid = m.id
           WHERE c.judged_by = 'tev1-4b' AND m.folder <> ?
           ORDER BY m.received DESC""", (SENT_FOLDER,)).fetchall()
    if not rows:
        raise SystemExit("no judged messages found")
    step = max(1, len(rows) // limit)
    return rows[::step][:limit]


MAX_STATE_CHARS = 2400   # d1-2B NPU physical-batch cap is ~2.5-3k chars


def _field(msg, key, default=""):
    try:
        value = msg[key]
    except (KeyError, IndexError):
        value = default
    return default if value is None else value


def compose_state(msg, state, reply, budget=MAX_STATE_CHARS):
    """Build the evaluation prompt state the same way production judge.py does."""
    context = mailutil.reply_context(state, reply)
    context += mailutil.addressing_note(_field(msg, "my_role", ""))
    head = (f"From: {_field(msg, 'from_addr')}\n"
            f"Subject: {_field(msg, 'subject')}\n\n")
    own_body = mailutil.own_text(_field(msg, "body_text"))
    room = max(200, budget - len(head) - len(context))
    return f"{head}{own_body[:room]}{context}"


def build_state(msg, budget=MAX_STATE_CHARS, db=None):
    state, reply = mailutil.reply_state(msg_db if db is None else db, msg)
    return compose_state(msg, state, reply, budget)


def decide_once(base, model, state, questions, trims):
    """One /v1/decisions request; retries with shorter bodies on size errors."""
    base = f"{base}/v1/decisions"
    for trim in trims:
        body = state if trim >= len(state) else state[:trim]
        code, out = http_json(base, {"model": model, "input": body,
                                     "questions": questions})
        if code == 200:
            return out, len(body)
        text = out if isinstance(out, str) else json.dumps(out)
        # The NPU rejects an over-long question as a plugin parameter error
        # (HTTP 400, code -100016); any failure is worth one shorter retry.
    return None, text


def chat_letter(base, model, state, qname):
    system, user = CHAT_PROMPTS[qname]
    code, out = http_json(
        f"{base}/v1/chat/completions",
        {"model": model,
         "messages": [{"role": "system", "content": system},
                      {"role": "user", "content": user.format(state=state)}],
         "temperature": 0, "max_tokens": 2, "enable_think": False,
         "chat_template_kwargs": {"enable_thinking": False}})
    if code != 200:
        return None, out if isinstance(out, str) else json.dumps(out)[:400]
    try:
        content = out["choices"][0]["message"]["content"]
    except Exception:
        return None, json.dumps(out)[:200]
    try:
        return parse_letter(content, qname), None
    except ValueError as exc:
        return None, f"parse error: {exc}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="LiquidAI/d1-2B-GGUF:Q4_0")
    ap.add_argument("--mode", choices=["decide", "chat"], default="decide")
    ap.add_argument("--limit", type=int, default=120)
    ap.add_argument("--port", type=int, default=18182)
    ap.add_argument("--base-url", default="",
                    help="use an existing OpenAI-compatible endpoint instead of "
                         "starting geniex (e.g. http://127.0.0.1:8080 for the gateway)")
    ap.add_argument("--no-server", action="store_true")
    args = ap.parse_args()

    os.makedirs(OUT_DIR, exist_ok=True)
    out_path = os.path.join(OUT_DIR, f"decision_npu_{time.strftime('%Y-%m-%d')}.jsonl")
    log_path = f"/tmp/opencode/geniex_eval_{args.port}.log"

    global msg_db
    msg_db = sqlite3.connect(DB)
    msg_db.row_factory = sqlite3.Row
    msgs = sample_messages(msg_db, args.limit)
    print(f"model {args.model} | mode {args.mode} | {len(msgs)} messages")

    base = args.base_url or f"http://{HOST}:{args.port}"
    if args.no_server or args.base_url:
        proc, log = None, None
    else:
        proc, log = start_server(args.port, log_path)
    rows_out = []
    trims_used = {}
    try:
        for i, m in enumerate(msgs):
            state = build_state(m)
            stored = {"needs_reply": int(m["needs_reply"] or 0),
                      "due": m["due"], "urgency": m["urgency"]}
            t0 = time.time()
            row = {"model": args.model, "msg_id": m["id"],
                   "chars": len(state), "stored": stored, "ts": time.time(),
                   "pred": {k: None for k in FIELDS},
                   "valid": {k: False for k in FIELDS},
                   "raw": {},
                   "field_latency_s": {k: None for k in FIELDS}}
            if args.mode == "decide":
                out, used = decide_once(base, args.model, state,
                                        [Q_NEEDS, Q_DUE, Q_URG],
                                        [len(state), 1800, 1200, 800])
                dt = time.time() - t0
                if out is None:
                    err = used if isinstance(used, str) else str(used)
                    row["error"] = err
                    row["errors"] = {k: err for k in FIELDS}
                else:
                    bucket = trim_bucket(used)
                    trims_used[bucket] = trims_used.get(bucket, 0) + 1
                    try:
                        raw = parse_decision_answers(out)
                    except ValueError as exc:
                        row["error"] = str(exc)
                        row["errors"] = {k: str(exc) for k in FIELDS}
                    else:
                        pred, valid, errors = evaluate_field_answers(raw)
                        row["pred"] = pred
                        row["valid"] = valid
                        row["raw"] = raw
                        if errors:
                            row["errors"] = errors
                        if any(valid.values()):
                            row["latency_s"] = round(dt, 3)
                            for k in FIELDS:
                                if valid[k]:
                                    row["field_latency_s"][k] = round(dt, 3)
                        ans = {}
                        if isinstance(out, dict):
                            for a in out.get("answers") or []:
                                if (isinstance(a, dict)
                                        and isinstance(a.get("name"), str)):
                                    ans[a["name"]] = a
                        row["probs"] = {
                            k: (ans.get(k) or {}).get("probabilities")
                            for k in FIELDS if isinstance(ans.get(k), dict)}
            else:
                for qname in FIELDS:
                    t1 = time.time()
                    letter, err = chat_letter(base, args.model, state, qname)
                    field_dt = time.time() - t1
                    row["raw"][qname] = letter
                    if err is not None or letter is None:
                        row["valid"][qname] = False
                        row["pred"][qname] = None
                        row.setdefault("errors", {})[qname] = err or "no answer"
                    else:
                        row["valid"][qname] = True
                        row["pred"][qname] = FIELD_MAPS[qname][letter]
                        row["field_latency_s"][qname] = field_dt
                success_lats = [v for v in row["field_latency_s"].values()
                                if v is not None]
                row["latency_s"] = (round(sum(success_lats), 3)
                                    if success_lats else None)
            if "latency_s" not in row:
                row["latency_s"] = None
            row["agree_all3"] = (all(row["valid"].get(k) for k in FIELDS)
                                 and all(row["pred"].get(k) == stored[k]
                                         for k in FIELDS))
            rows_out.append(row)
            if (i + 1) % 20 == 0:
                print(f"  {i + 1}/{len(msgs)} ...")
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()
            log.close()
        with open(out_path, "a") as fh:
            for r in rows_out:
                fh.write(json.dumps(r) + "\n")

    summary = summarize_results(rows_out)
    print(f"\nresults -> {out_path}")
    print(f"answered {summary['all3_valid']}/{summary['total']}")
    for k in FIELDS:
        v = summary["valid"][k]
        a = summary["agree"][k]
        pct = 100 * a / v if v else 0.0
        print(f"  {k:12s} agreement {a:3d}/{v:3d} = {pct:5.1f}% "
              f"| failed {summary['failed'][k]:3d}")
    all_valid = summary["all3_valid"]
    all_agree = summary["all3_agree"]
    print(f"  all 3 equal  {all_agree:3d}/{all_valid:3d} = "
          f"{100 * all_agree / all_valid if all_valid else 0:5.1f}%")
    print(f"  latency      {_latency_stats(summary['latency'])}")
    for k in FIELDS:
        print(f"  {k:12s} latency {_latency_stats(summary['latency_by_field'][k])}")
    if trims_used:
        print("  body trims used:", trims_used)


if __name__ == "__main__":
    main()
