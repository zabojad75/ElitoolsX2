#!/usr/bin/env python3
"""Manual inspection tool for ask retrieval (no LLM call).

Shows what _fts_rows retrieves and the reply states for real local data.
It is deliberately not collected as an automated test: run it explicitly.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

QUESTIONS = [
    "Did I reply to David Philipp's UTK letter?",
    "What did colleague@example.com ask about the PL datovou schránku?",
    "What did David Philipp write about strojvedoucí",
    "What did David Philipp ask me about UTK and Warszawa Wschodnia?",
    "Did I already answer Michal Korzon?",
    "what did Lenka Kozdasová write about UTK dopis",
]


def main():
    import server

    db = server.db_connect()
    try:
        for q in QUESTIONS:
            emails, terms = server._ask_terms(q)
            print(f"Q: {q}")
            print(f"   emails={emails} terms={terms}")
            rows = server._fts_rows(db, q, None)
            print(f"   retrieved {len(rows)} rows:")
            for r in rows[:10]:
                note = server._reply_note(db, r)
                print(f"     [{r['folder']:14}] {r['received'][:16]} "
                      f"{(r['from_addr'] or '')[:34]:34} "
                      f"To:{(r['to_cc'] or '-')[:18]:18} "
                      f"{(r['subject'] or '')[:40]}")
                print(f"       -> {note}")
            print()
    finally:
        db.close()


if __name__ == "__main__":
    main()
