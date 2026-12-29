#!/usr/bin/env python3
"""One-off backfill of messages.thread_key and messages.asks_question.

New mail gets both columns at ingest; this fills them for mail already in the
store (needed once after the reply-detection upgrade). Idempotent: re-running
simply recomputes the same values.

Run: python3 backfill_threads.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mailutil  # noqa: E402
from schema import connect, init_db  # noqa: E402


def main():
    db = connect()
    init_db(db)
    rows = db.execute("SELECT id, folder, subject, body_text FROM messages").fetchall()
    for r in rows:
        db.execute(
            "UPDATE messages SET thread_key = ?, asks_question = ? WHERE id = ?",
            (mailutil.thread_key(r["subject"]),
             mailutil.asks_question(r["body_text"]) if r["folder"] == "INBOX/Sent" else 0,
             r["id"]))
    db.commit()
    missing = db.execute(
        "SELECT COUNT(*) FROM messages WHERE thread_key IS NULL OR thread_key = ''"
    ).fetchone()[0]
    questions = db.execute(
        "SELECT COUNT(*) FROM messages WHERE folder = 'INBOX/Sent' AND asks_question = 1"
    ).fetchone()[0]
    print(f"backfilled {len(rows)} message(s); {missing} without a thread key")
    print(f"sent messages containing a question: {questions}")
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
