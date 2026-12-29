#!/usr/bin/env python3
"""LLM judge for mail-assistant: classifies needs_reply / due / urgency.

Primary path: the NPU decision lane — GenieX `d1-2B` on the Hexagon NPU answers
all three questions in one `/v1/decisions` request (~0.5 s per email with a
probability per option). Verdicts whose needs_reply confidence is below
`JUDGE_DECIDE_CONF` are escalated to the GPU judge (tev1-4b) when it is loaded.
A missing decision server degrades to the previous GPU behaviour instead of
failing.

Measured 2026-11-16 on 120 already-judged emails with identical prompts:
d1-2B vs tev1-4b — needs_reply 91.7%, due 89.2%, urgency 65.8% agreement, and
100% agreement when d1-2B's own confidence is >= 0.8. tev1-4b: ~6.2 s/email,
d1-2B: ~0.5 s/email.

Writes verdicts to the classify table for the dashboard's TODO views.
"""
import json
import math
import os
import sqlite3
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mailutil  # noqa: E402
from schema import connect, init_db  # noqa: E402

JUDGE_URL = "http://127.0.0.1:8080"   # mail-assistant gateway (all lanes)
JUDGE_MODEL = "tev1-4b"               # GPU fallback; the gateway routes by name
SENT_FOLDER = "INBOX/Sent"            # own mail is never judged: its verdicts
                                      # feed nothing (proposals exclude Sent)

# NPU decision lane (Liquid d1-2B via GenieX /v1/decisions)
DECIDE_ENABLED = os.environ.get("JUDGE_DECIDE", "1") != "0"
DECIDE_URL = os.environ.get("JUDGE_DECIDE_URL", JUDGE_URL + "/v1/decisions")
DECIDE_MODEL = os.environ.get("JUDGE_DECIDE_MODEL", "LiquidAI/d1-2B-GGUF:Q4_0")
DECIDE_CONF = float(os.environ.get("JUDGE_DECIDE_CONF", "0.6"))
DECIDE_BODY_CHARS = int(os.environ.get("JUDGE_DECIDE_BODY_CHARS", "2000"))
# Smallest body slice the decision lane is asked to judge before giving up on
# it and falling back to the GPU judge (~125 tokens at 0.5 tok/char).
DECIDE_MIN_BODY_CHARS = 250


def chat(url, model, messages, temperature=0.0, max_tokens=2, timeout=120):
    payload = {"model": model, "messages": messages, "temperature": temperature,
               "max_tokens": max_tokens, "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(url + "/v1/chat/completions",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read())
    return data["choices"][0]["message"]["content"].strip()


def _model_loaded(name):
    """Is the named GPU model currently served? (cheap /v1/models probe)."""
    try:
        with urllib.request.urlopen(JUDGE_URL + "/v1/models", timeout=5) as r:
            models = json.loads(r.read()).get("data") or []
        return name in [m.get("id") for m in models]
    except Exception:
        return False


def _choice(name, instructions, choices):
    return {"name": name, "type": "choice",
            "instructions": instructions, "choices": choices}


NEEDS_CHOICES = {"A": 1, "B": 0}
DUE_CHOICES = {"A": "today", "B": "week", "C": "none"}
URGENCY_CHOICES = {"A": "hi", "B": "md", "C": "lo"}


class JudgeParseError(ValueError):
    """The judge model returned output that is not a valid option/letter."""


def _decision_confidence(value):
    """Parse the decision server's probability, failing closed on bad data."""
    if value is None:
        return 0.0
    if isinstance(value, bool):
        raise JudgeParseError("invalid confidence: boolean")
    try:
        conf = float(value)
    except (TypeError, ValueError) as exc:
        raise JudgeParseError(f"invalid confidence: {value!r}") from exc
    if not math.isfinite(conf) or not 0.0 <= conf <= 1.0:
        raise JudgeParseError(f"confidence out of range: {value!r}")
    return conf


def _parse_decision(out):
    """Strictly parse a /v1/decisions answer into a judge verdict.

    Every one of the three named answers must be present with a choice from
    its option map; confidence must be a finite probability in [0, 1].
    """
    if not isinstance(out, dict):
        raise JudgeParseError("decision response is not a JSON object")
    raw_answers = out.get("answers")
    if not isinstance(raw_answers, list):
        raise JudgeParseError("decision response has no answers list")
    ans = {}
    for answer in raw_answers:
        if isinstance(answer, dict) and isinstance(answer.get("name"), str):
            ans[answer["name"]] = answer

    def _answer(name):
        answer = ans.get(name)
        return answer if isinstance(answer, dict) else {}

    nr = _answer("needs_reply")
    nr_choice = nr.get("choice")
    if not isinstance(nr_choice, str) or nr_choice not in NEEDS_CHOICES:
        raise JudgeParseError(f"invalid needs_reply choice: {nr_choice!r}")
    due_choice = _answer("due").get("choice")
    if not isinstance(due_choice, str) or due_choice not in DUE_CHOICES:
        raise JudgeParseError(f"invalid due choice: {due_choice!r}")
    urg_choice = _answer("urgency").get("choice")
    if not isinstance(urg_choice, str) or urg_choice not in URGENCY_CHOICES:
        raise JudgeParseError(f"invalid urgency choice: {urg_choice!r}")
    conf = _decision_confidence(nr.get("confidence"))
    return {"needs_reply": NEEDS_CHOICES[nr_choice],
            "due": DUE_CHOICES[due_choice],
            "urgency": URGENCY_CHOICES[urg_choice],
            "conf": conf}


def _decide(state):
    """One NPU decision request covering the three judge questions.

    Returns (verdict, failure): verdict is {needs_reply, due, urgency, conf}
    on success, else failure is 'too_long' — the decision server refuses the
    input (it has a hard ~1024-token cap and answers such oversize with a
    400) — or 'unavailable' (server down, model missing, malformed answer).
    """
    payload = {"model": DECIDE_MODEL, "input": state,
               "questions": [
                   _choice("needs_reply",
                           "Does the recipient need to reply or act?",
                           [{"value": "A", "description": "Yes, reply or act needed"},
                            {"value": "B", "description": "No, informational only"}]),
                   _choice("due",
                           "When does this email require action by the recipient?",
                           [{"value": "A", "description": "today"},
                            {"value": "B", "description": "this week"},
                            {"value": "C", "description": "no deadline"}]),
                   _choice("urgency", "How urgent is this email?",
                           [{"value": "A", "description": "high"},
                            {"value": "B", "description": "medium"},
                            {"value": "C", "description": "low"}]),
               ]}
    req = urllib.request.Request(DECIDE_URL, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            out = json.loads(resp.read())
        return _parse_decision(out), None
    except urllib.error.HTTPError as e:
        # The GenieX decision server caps the input at ~1024 tokens and
        # rejects oversize states with a 400 ("Parameter not supported by
        # this plugin"); everything else means the lane cannot answer.
        return None, ("too_long" if e.code == 400 else "unavailable")
    except Exception:
        # Includes network errors, bad JSON and malformed/invalid answers
        # (including unparseable confidence): fail over to the GPU judge.
        return None, "unavailable"


def _judge_chat(subject, body, from_addr, context):
    return {"needs_reply": int(judge_needs_reply(subject, body, from_addr, context)),
            "due": judge_due(subject, body, from_addr, context),
            "urgency": judge_urgency(subject, body, from_addr, context),
            "conf": None}


def judge_all(subject, body, from_addr, context):
    """All three verdicts + the model that produced them.

    NPU d1-2B first; if its needs_reply confidence is low and the GPU judge is
    loaded, let the 4B redo the message. Anything unavailable -> GPU judge.
    Raises when neither lane can answer: the caller skips the message (it
    stays pending) instead of writing a wrong verdict.
    """
    # Judge the message's own words, not the quoted thread below them (both
    # lanes build their prompt from `body`).
    body = mailutil.own_text(body)
    if DECIDE_ENABLED:
        # The decision server caps the input at ~1024 tokens (~0.5 tokens per
        # char of mail text), and From/Subject/context eat into that budget.
        # When a state is refused as too long, halve the body slice and retry;
        # short mail (the common case) succeeds with the full budget.
        budget = DECIDE_BODY_CHARS
        while True:
            state = (f"From: {from_addr}\nSubject: {subject}\n\n"
                     f"{(body or '')[:budget]}{context}")
            decided, failure = _decide(state)
            if decided is not None:
                if decided["conf"] >= DECIDE_CONF or not _model_loaded(JUDGE_MODEL):
                    return decided, "d1-2b"
                # Low confidence and the 4B judge is up: let it decide. If
                # that call fails (model swapped away meanwhile), keep the
                # NPU verdict.
                try:
                    return _judge_chat(subject, body, from_addr, context), JUDGE_MODEL
                except Exception:
                    return decided, "d1-2b"
            if failure != "too_long" or budget <= DECIDE_MIN_BODY_CHARS:
                break
            budget = max(budget // 2, DECIDE_MIN_BODY_CHARS)
    return _judge_chat(subject, body, from_addr, context), JUDGE_MODEL


def _parse_letter(answer, question, choices):
    """Strictly parse a one-letter GPU answer; raise on anything else."""
    if not isinstance(answer, str):
        raise JudgeParseError(f"{question}: answer is not a string: {answer!r}")
    letter = answer.strip().upper()
    if letter not in choices:
        raise JudgeParseError(f"{question}: expected one of "
                              f"{'/'.join(sorted(choices))}, got {answer!r}")
    return letter


def judge_needs_reply(subject, body, from_addr, context=""):
    state = f"From: {from_addr}\nSubject: {subject}\n\n{body[:3000]}{context}"
    answer = chat(JUDGE_URL, JUDGE_MODEL, [
        {"role": "system", "content": "You are a decision model. Given an email state, decide if the recipient needs to reply or act. Answer with exactly one letter."},
        {"role": "user", "content": f"State: {state}\n\nQuestion: Does the recipient need to reply or act?\nOptions: A: Yes, reply or act needed B: No, informational only\nAnswer with exactly one letter."}
    ], max_tokens=2)
    return _parse_letter(answer, "needs_reply", NEEDS_CHOICES) == "A"


def judge_due(subject, body, from_addr, context=""):
    state = f"From: {from_addr}\nSubject: {subject}\n\n{body[:3000]}{context}"
    answer = chat(JUDGE_URL, JUDGE_MODEL, [
        {"role": "system", "content": "You are a decision model. Given an email state, judge when it requires attention."},
        {"role": "user", "content": f"State: {state}\n\nQuestion: When does this email require action by the recipient?\nOptions: A: today B: this week C: no deadline\nAnswer with exactly one letter."}
    ], max_tokens=2)
    return DUE_CHOICES[_parse_letter(answer, "due", DUE_CHOICES)]


def judge_urgency(subject, body, from_addr, context=""):
    state = f"From: {from_addr}\nSubject: {subject}\n\n{body[:3000]}{context}"
    answer = chat(JUDGE_URL, JUDGE_MODEL, [
        {"role": "system", "content": "You are a decision model. Given an email state, judge how urgently it needs handling."},
        {"role": "user", "content": f"State: {state}\n\nQuestion: How urgent is this email?\nOptions: A: high B: medium C: low\nAnswer with exactly one letter."}
    ], max_tokens=2)
    return URGENCY_CHOICES[_parse_letter(answer, "urgency", URGENCY_CHOICES)]


def judge_message(msg_rowid, subject, body, from_addr):
    """Full 3-question judging pass for one message, written to classify."""
    db = connect()
    init_db(db)
    row = db.execute("SELECT thread_key, received, my_role FROM messages WHERE id = ?",
                     (msg_rowid,)).fetchone()
    state, reply = (mailutil.reply_state(db, row) if row
                    else ("no_reply", None))
    context = mailutil.reply_context(state, reply)
    context += mailutil.addressing_note(row["my_role"] if row else "")
    verdicts, judged_by = judge_all(subject, body, from_addr, context)
    db.execute("""INSERT INTO classify
                  (msg_rowid, needs_reply, due, urgency, judged_by, judged_at)
                  VALUES (?, ?, ?, ?, ?, datetime('now'))
                  ON CONFLICT(msg_rowid) DO UPDATE SET
                    needs_reply = excluded.needs_reply,
                    due = excluded.due,
                    urgency = excluded.urgency,
                    judged_by = excluded.judged_by,
                    judged_at = excluded.judged_at""",
               (msg_rowid, verdicts["needs_reply"], verdicts["due"],
                verdicts["urgency"], judged_by))
    db.commit()
    db.close()
    return verdicts


BATCH_DEFAULT = 100    # messages judged per run; the dashboard shows the rest


def pending_count(db):
    """Incoming active messages with no verdict yet (Sent is not judged)."""
    return db.execute(
        """SELECT COUNT(*) FROM messages m
           LEFT JOIN classify cl ON cl.msg_rowid = m.id
           WHERE m.status = 'active'
             AND m.folder <> ?
             AND (cl.msg_rowid IS NULL OR cl.needs_reply IS NULL)""",
        (SENT_FOLDER,)).fetchone()[0]


if __name__ == "__main__":
    argv = sys.argv[1:]
    ids = None
    if "--ids" in argv:
        i = argv.index("--ids")
        ids = [int(x) for x in argv[i + 1].split(",")]
        del argv[i:i + 2]
    dry = "--dry-run" in argv
    argv = [a for a in argv if not a.startswith("--")]
    db = connect()
    init_db(db)
    pending = pending_count(db)
    if ids:
        marks = ",".join("?" * len(ids))
        rows = db.execute(
            f"""SELECT m.id, m.from_name, m.from_addr, m.subject,
                       m.body_text, m.thread_key, m.received, m.my_role
                FROM messages m WHERE m.id IN ({marks})""", ids).fetchall()
    else:
        limit = int(argv[0]) if argv else min(pending, BATCH_DEFAULT)
        rows = db.execute("""SELECT m.id, m.from_name, m.from_addr, m.subject,
                                    m.body_text, m.thread_key, m.received,
                                    m.my_role
                             FROM messages m
                             LEFT JOIN classify cl ON cl.msg_rowid = m.id
                             WHERE m.status = 'active'
                               AND m.folder <> ?
                               AND (cl.msg_rowid IS NULL OR cl.needs_reply IS NULL)
                             ORDER BY m.received DESC LIMIT ?""",
                          (SENT_FOLDER, limit)).fetchall()
    # Machine-readable progress lines for the dashboard's update status.
    print(f"total={len(rows)} pending={pending}{' DRY-RUN' if dry else ''}", flush=True)
    done = failed = 0
    for r in rows:
        reply_state, reply = mailutil.reply_state(db, r)
        context = mailutil.reply_context(reply_state, reply)
        context += mailutil.addressing_note(r["my_role"])
        try:
            verdicts, judged_by = judge_all(r["subject"], r["body_text"],
                                            r["from_addr"], context)
        except Exception as e:  # noqa: BLE001  (both lanes down: skip, stay pending)
            failed += 1
            print(f"failed | {r['id']} | {(r['subject'] or '')[:50]} "
                  f"| {type(e).__name__}: {e}", flush=True)
            continue
        if not dry:
            db.execute("""INSERT INTO classify
                          (msg_rowid, needs_reply, due, urgency, judged_by, judged_at)
                          VALUES (?, ?, ?, ?, ?, datetime('now'))
                          ON CONFLICT(msg_rowid) DO UPDATE SET
                            needs_reply = excluded.needs_reply,
                            due = excluded.due,
                            urgency = excluded.urgency,
                            judged_by = excluded.judged_by,
                            judged_at = excluded.judged_at""",
                       (r["id"], verdicts["needs_reply"], verdicts["due"],
                        verdicts["urgency"], judged_by))
            db.commit()
        done += 1
        print(f"done={done} | {r['id']} | {(r['subject'] or '')[:50]} "
              f"=> reply: {verdicts['needs_reply']} | due: {verdicts['due']} "
              f"| urgency: {verdicts['urgency']} | by: {judged_by} "
              f"| conf: {verdicts['conf']}", flush=True)
    db.close()
    print(f"judged={done} failed={failed} pending={max(pending - done, 0)}", flush=True)
    print("OK")
