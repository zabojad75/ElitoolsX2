#!/usr/bin/env python3
"""Backfill attachment metadata for mail ingested before attachments existed.

Raw messages are not stored, so the only way to describe old attachments is to
peek at the message on the IMAP server again. Read-only (BODY.PEEK[]), one
message at a time, resumable: messages are marked attach_checked=1 after their
metadata rows are written, so an interrupted run picks up where it stopped.

Run: python3 backfill_attachments.py [--folders INBOX,INBOX/Sent]
"""
import argparse
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_imap  # noqa: E402
from ingest import parse_msg, save_attachments  # noqa: E402
from schema import connect, init_db  # noqa: E402


def backfill_folder(conn, db, folder):
    status, _ = conn.select(folder, readonly=True)
    if status != "OK":
        print(f"{folder}: skipped (select failed)")
        return 0
    rows = db.execute(
        """SELECT id, uid FROM messages
           WHERE folder = ? AND attach_checked = 0
           ORDER BY uid""", (folder,)).fetchall()
    done, failed = 0, 0
    for r in rows:
        typ, data = conn.uid("FETCH", str(r["uid"]), "(BODY.PEEK[])")
        if typ != "OK" or not data or data[0] is None:
            failed += 1
            continue  # archived server-side; retried on the next run
        # parse_msg returns attachments seventh; never use trailing unpacking
        # here because three more recipient fields follow it.
        attachments = parse_msg(data[0][1])[6]
        save_attachments(db, r["id"], attachments)
        db.execute("UPDATE messages SET attach_checked = 1 WHERE id = ?", (r["id"],))
        db.commit()
        done += 1
        if done % 50 == 0:
            print(f"{folder}: {done}/{len(rows)} scanned")
    print(f"{folder}: scanned {done} message(s), {failed} unavailable, "
          f"{len(rows)} pending at start")
    return done


def main():
    ap = argparse.ArgumentParser(description="Backfill attachment metadata over IMAP")
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent / "config.toml"))
    ap.add_argument("--folders", default="INBOX,INBOX/Sent")
    args = ap.parse_args()

    with open(args.config, "rb") as fh:
        cfg = tomllib.load(fh)
    password = fetch_imap.read_password(Path(cfg["imap"]["password_file"]))
    conn = fetch_imap.connect(cfg, password)
    db = connect()
    init_db(db)
    total = 0
    try:
        for folder in args.folders.split(","):
            folder = folder.strip()
            if folder:
                total += backfill_folder(conn, db, folder)
    finally:
        conn.logout()
        db.close()
    print(f"TOTAL: {total}")
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
