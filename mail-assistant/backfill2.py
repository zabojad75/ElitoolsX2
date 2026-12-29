"""Per-folder backfill: re-fetch full bodies for messages stored truncated.

Fixes the earlier single-folder backfill that overwrote INBOX/Sent bodies
with INBOX bodies when uids collided across folders.
"""
import email
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_imap
from schema import connect


def extract_body(raw_bytes):
    msg = email.message_from_bytes(raw_bytes)
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in (part.get("Content-Disposition") or ""):
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(part.get_content_charset() or "utf-8", "replace")
        return ""
    payload = msg.get_payload(decode=True)
    if payload is None:
        return ""
    return payload.decode(msg.get_content_charset() or "utf-8", "replace")


def backfill_folder(conn, db, folder):
    """Backfill truncated bodies in one folder using UID FETCH."""
    status, _ = conn.select(folder, readonly=True)
    if status != "OK":
        print(f"SKIP {folder}")
        return 0
    rows = db.execute(
        "SELECT id, uid FROM messages WHERE folder = ? AND LENGTH(body_text) >= 4999",
        (folder,)).fetchall()
    print(f"{folder}: {len(rows)} truncated rows to backfill")
    fixed = 0
    for r in rows:
        # Stored ids are IMAP UIDs, not volatile sequence numbers.
        status, data = conn.uid("FETCH", str(r["uid"]), "(BODY.PEEK[])")
        if status != "OK" or not data or data[0] is None:
            print(f"  SKIP uid {r['uid']}")
            continue
        body = extract_body(data[0][1])
        db.execute("UPDATE messages SET body_text = ? WHERE id = ?", (body, r["id"]))
        fixed += 1
    db.commit()
    print(f"  fixed {fixed}/{len(rows)}")
    return fixed


def main():
    with open(Path(__file__).resolve().parent / "config.toml", "rb") as fh:
        cfg = tomllib.load(fh)
    password = fetch_imap.read_password(Path(cfg["imap"]["password_file"]))
    conn = fetch_imap.connect(cfg, password)

    db = connect()
    folders = [r["folder"] for r in db.execute("SELECT DISTINCT folder FROM messages")]
    total_fixed = 0
    for folder in folders:
        total_fixed += backfill_folder(conn, db, folder)
    conn.logout()
    print(f"TOTAL fixed: {total_fixed}")


if __name__ == "__main__":
    main()
