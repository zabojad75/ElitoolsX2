#!/usr/bin/env python3
"""Extract action items ("todos") for flagged mail with the local NPU model.

The dashboard's TODO list is driven by Outlook's follow-up flag; this script
fills the per-message action-item list behind that list. Only active flagged
messages that have no ``classify.todos`` yet are processed, so it is cheap to
run after every update and resumable when the model backend is down.

Model: NPU/Qwen3-8B:W4A16 through the gateway (:8080). The NPU has a fixed
4096-token window, so bodies are capped at 4000 chars like the rest of the
project. Stored as a JSON list of short strings in classify.todos ('' stays
NULL so a failed extraction is retried on the next run).

Run: python3 todos.py [--limit N]
"""
import os
import argparse
import json
import re
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mailutil  # noqa: E402
from schema import connect, init_db  # noqa: E402

GATEWAY = "http://127.0.0.1:8080"
MODEL = "NPU/Qwen3-8B:W4A16"
BODY_CHARS = 4000


def chat(prompt, system, max_tokens=300, timeout=180):
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.0,
        "max_tokens": max_tokens,
    }
    req = urllib.request.Request(
        GATEWAY + "/v1/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read())
    return (data["choices"][0]["message"].get("content") or "").strip()


def strip_think(text):
    return re.sub(r"<\s*think\s*>.*?(?:<\s*/\s*think\s*>|$)", "", text,
                  flags=re.S).strip()


class TodoParseError(ValueError):
    """The model did not return a valid JSON list of strings."""


def parse_todos(content):
    """Parse model output into short strings; raise on invalid output.

    Only a JSON list whose items are all strings is accepted (including []).
    Anything else must fail closed so the caller leaves the row pending
    instead of persisting an empty list as if the model found no tasks.
    """
    text = strip_think(content or "").strip()
    if not text:
        raise TodoParseError("empty model output")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("["), text.rfind("]")
        if start == -1 or end <= start:
            raise TodoParseError("model output did not contain a JSON array")
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError as exc:
            raise TodoParseError(f"invalid JSON array: {exc}") from exc
    if not isinstance(data, list):
        raise TodoParseError("model output is not a JSON list")
    out = []
    for item in data:
        if not isinstance(item, str):
            raise TodoParseError("TODO array contains a non-string item")
        item = " ".join(item.split())
        if item:
            out.append(item[:300])
    return out[:12]


def extract_todos(subject, body, from_addr):
    own_body = mailutil.own_text(body or "")
    prompt = (
        f"From: {from_addr}\nSubject: {subject}\n\n{own_body[:BODY_CHARS]}\n\n"
        "/no_think\nList the concrete action items the recipient has to do "
        "based on this email, as a JSON array of short strings. Use [] when "
        "there is nothing to do. Reply with the JSON array only."
    )
    content = chat(
        prompt,
        "You extract action items from emails. Reply with JSON only, no prose.",
    )
    return parse_todos(content)


def pending(db, limit):
    rows = db.execute(
        """SELECT m.id, m.from_addr, m.subject, m.body_text
           FROM messages m
           LEFT JOIN classify cl ON cl.msg_rowid = m.id
           WHERE m.status = 'active'
             AND m.folder <> 'INBOX/Sent'
             AND instr(lower(m.flags), '\\flagged') > 0
             AND (cl.todos IS NULL OR cl.todos = '')
           ORDER BY m.received DESC
           LIMIT ?""", (limit,)).fetchall()
    return rows


def save_todos(db, msg_rowid, todos):
    db.execute(
        """INSERT INTO classify (msg_rowid, todos, judged_at)
           VALUES (?, ?, datetime('now'))
           ON CONFLICT(msg_rowid) DO UPDATE SET todos = excluded.todos""",
        (msg_rowid, json.dumps(todos, ensure_ascii=False)))
    db.commit()


def main():
    ap = argparse.ArgumentParser(description="Extract action items for flagged mail")
    ap.add_argument("--limit", type=int, default=25,
                    help="max messages per run (default 25)")
    args = ap.parse_args()

    db = connect()
    init_db(db)
    rows = pending(db, args.limit)
    if not rows:
        print("OK")
        return 0

    done = 0
    for r in rows:
        try:
            todos = extract_todos(r["subject"] or "", r["body_text"] or "",
                                  r["from_addr"] or "")
        except Exception as exc:  # noqa: BLE001
            print(f"todos: backend failed ({exc}); leaving {len(rows) - done} "
                  "message(s) pending")
            break
        save_todos(db, r["id"], todos)
        done += 1
        shown = "; ".join(todos) if todos else "(none)"
        print(f"{r['id']} | {(r['subject'] or '')[:50]} => {shown[:160]}")
    db.close()
    print(f"TODOS: {done}")
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
