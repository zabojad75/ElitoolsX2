#!/usr/bin/env python3
"""Pre-generate one-sentence summaries for "Suggested for TODO" mail.

The proposals header shows a one-line summary, so it needs to exist before the
list is read. This runs after judge/todos on each update and only fills
missing summaries (cached in classify.summary via server.summarize_message),
so repeat runs are nearly free. The Summarize button remains available for
everything else, on demand.

Run: python3 summaries.py [--limit N]
"""
import os
import argparse
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from schema import connect, init_db  # noqa: E402
from server import proposal_rows, summarize_message  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="Summarize proposed TODO mail")
    ap.add_argument("--limit", type=int, default=20,
                    help="max new summaries per run (default 20)")
    args = ap.parse_args()

    db = connect()
    init_db(db)
    rows = [m for m in proposal_rows(db) if not m.get("summary")][:args.limit]
    db.close()
    if not rows:
        print("OK")
        return 0

    done = 0
    for m in rows:
        result = summarize_message(m["id"])
        if result is None or "error" in result:
            print(f"summary failed for {m['id']}: {result}")
            break  # backend down: retry on the next update
        done += 1
        print(f"{m['id']} => {result['summary'][:120]}")
    print(f"SUMMARIES: {done}")
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
