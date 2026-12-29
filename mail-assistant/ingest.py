#!/usr/bin/env python3
"""Incremental IMAP ingest into the local SQLite store.

Only mail newer than each folder's watermark (sync_state.last_uid) is fetched,
so a run costs one login plus a couple of commands when nothing is new. The
first run after upgrading catches up mail that arrived while the old
"download the whole mailbox every time" ingest was in place (see
migrate_legacy), then switches to UID-based incremental sync.

Read-only on the server: SELECT ... (readonly) + BODY.PEEK[], so mail is never
marked as seen. IMAP FLAGS are read (never written here) so the dashboard's
TODO list can follow the flags set in Outlook; flag writes happen only when the
user marks a TODO done (see server.py mark_done).

Run: python3 ingest.py [--config PATH] [--limit N] [--folders INBOX,INBOX/Sent]
                       [--full]   # rebuild the listed folders from scratch
"""
import argparse
import email
import email.header
import email.utils
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_imap  # noqa: E402
import mailutil  # noqa: E402
from schema import connect, init_db  # noqa: E402


def decode_header_value(raw):
    if not raw:
        return ""
    try:
        parts = email.header.decode_header(raw)
        out = []
        for text, charset in parts:
            if isinstance(text, bytes):
                out.append(text.decode(charset or "utf-8", "replace"))
            else:
                out.append(text)
        return "".join(out)
    except Exception:
        return str(raw)


def walk_parts(msg, prefix=""):
    """Yield (imap_part_key, part) for every leaf part of a message.

    IMAP numbers body parts like '1', '1.2', '2.1.3'; these keys are what
    BODY.PEEK[key] needs for on-demand attachment downloads.
    """
    if msg.is_multipart():
        for i, sub in enumerate(msg.get_payload(), 1):
            key = f"{prefix}.{i}" if prefix else str(i)
            yield from walk_parts(sub, key)
    else:
        yield prefix or "1", msg


def parse_msg(raw_bytes):
    msg = email.message_from_bytes(raw_bytes)
    subject = decode_header_value(msg.get("Subject", ""))
    from_h = decode_header_value(msg.get("From", ""))
    # from "Name <addr>" extract name and addr
    if "<" in from_h and ">" in from_h:
        from_name = from_h[:from_h.index("<")].strip().strip('"').strip()
        from_addr = from_h[from_h.rindex("<") + 1:].rstrip(">")
    else:
        from_name = ""
        from_addr = from_h
    # recipients (ask/search "who was addressed" questions). to_cc stays the
    # merged To+Cc field for search; to_h/cc_h are returned separately so
    # store() can classify the user's own role (my_role).
    to_h = decode_header_value(msg.get("To", ""))
    cc_h = decode_header_value(msg.get("Cc", ""))
    to_cc = "; ".join(x for x in (to_h, cc_h) if x)
    date_hdr = msg.get("Date", "")
    received = None
    if date_hdr:
        try:
            dt = email.utils.parsedate_to_datetime(date_hdr)
            received = dt.isoformat()
        except Exception:
            pass
    # extract body text
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            if ct == "text/plain" and not part.get("Content-Disposition", "").startswith("attachment"):
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    body = payload.decode(charset, "replace")
                    break
    else:
        payload = msg.get_payload(decode=True)
        if isinstance(payload, bytes):
            charset = msg.get_content_charset() or "utf-8"
            body = payload.decode(charset, "replace")
        elif isinstance(payload, str):
            body = payload
    attachments = []
    for key, part in walk_parts(msg):
        filename = part.get_filename()
        disposition = (part.get("Content-Disposition") or "").lower()
        if not filename and not disposition.startswith("attachment"):
            continue
        payload = part.get_payload(decode=True)
        size = len(payload) if payload is not None else len(part.as_bytes())
        attachments.append({
            "part_key": key,
            "filename": decode_header_value(filename or f"attachment-{key}"),
            "content_type": part.get_content_type(),
            "size": size,
            "encoding": (part.get("Content-Transfer-Encoding") or "").lower(),
        })
    message_id = (msg.get("Message-ID") or "").strip()
    return (subject, from_name, from_addr, body, received, message_id,
            attachments, to_cc, to_h, cc_h)


def folder_status(conn, folder):
    """Return (uidvalidity, uidnext) for a folder, or (None, None)."""
    typ, data = conn.status(f'"{folder}"', "(UIDVALIDITY UIDNEXT)")
    if typ != "OK" or not data or not data[0]:
        return None, None
    raw = data[0].decode("utf-8", "replace") if isinstance(data[0], bytes) else str(data[0])
    m = re.search(r"UIDVALIDITY (\d+)", raw)
    n = re.search(r"UIDNEXT (\d+)", raw)
    return (int(m.group(1)) if m else None,
            int(n.group(1)) if n else None)


def extract_flags(meta):
    """Pull the FLAGS list out of an IMAP FETCH response prefix."""
    if not meta:
        return ""
    if isinstance(meta, str):
        meta = meta.encode("utf-8", "replace")
    m = re.search(rb"FLAGS \(([^)]*)\)", meta)
    return m.group(1).decode("ascii", "replace") if m else ""


def fetch_raw(conn, uid):
    """Fetch one message body (peek, never marks seen) and its current flags."""
    typ, data = conn.uid("FETCH", str(uid), "(FLAGS BODY.PEEK[])")
    if typ != "OK" or not data or data[0] is None:
        return None, None
    meta, raw = data[0][0], data[0][1]
    return extract_flags(meta), raw


def already_stored(db, folder, message_id, received, subject, from_addr):
    # Message-ID is the strongest key (and what modern rows store).
    if message_id:
        # Storage and UID watermarks are per folder. A message may legitimately
        # appear in INBOX and INBOX/Sent (or move between folders), so a global
        # Message-ID check would silently drop that folder's copy.
        if db.execute(
                "SELECT 1 FROM messages WHERE folder = ? AND message_id = ? LIMIT 1",
                (folder, message_id)).fetchone() is not None:
            return True
    # Legacy rows (pre-UID ingest) have no Message-ID stored, so fall back to
    # the parsed envelope for them; without this the one-time catch-up would
    # re-insert every recent message.
    return db.execute(
        """SELECT 1 FROM messages
           WHERE folder = ? AND received = ? AND subject = ? AND from_addr = ?
           LIMIT 1""",
        (folder, received, subject, from_addr)).fetchone() is not None


def store(db, folder, uid, raw, flags="", me="", my_names=()):
    (subject, from_name, from_addr, body, received, message_id,
     attachments, to_cc, to_h, cc_h) = parse_msg(raw)
    if already_stored(db, folder, message_id, received, subject, from_addr):
        return False
    my_role = mailutil.my_role_for(to_h, cc_h, me, my_names)
    cur = db.execute(
        """INSERT OR IGNORE INTO messages
           (folder, uid, message_id, from_name, from_addr, subject, body_text,
            received, flags, attach_checked, thread_key, asks_question, to_cc,
            my_role)
           VALUES (?,?,?,?,?,?,?,?,?,1,?,?,?,?)""",
        (folder, uid, message_id, from_name, from_addr, subject, body[:5000],
         received, flags, mailutil.thread_key(subject),
         mailutil.asks_question(body) if folder == "INBOX/Sent" else 0,
         to_cc, my_role))
    if cur.rowcount > 0:
        save_attachments(db, cur.lastrowid, attachments)
    return cur.rowcount > 0


def save_attachments(db, msg_rowid, attachments):
    """Replace the attachment metadata rows for one message."""
    db.execute("DELETE FROM attachments WHERE msg_rowid = ?", (msg_rowid,))
    for a in attachments:
        db.execute(
            """INSERT OR IGNORE INTO attachments
               (msg_rowid, part_key, filename, content_type, size, encoding)
               VALUES (?,?,?,?,?,?)""",
            (msg_rowid, a["part_key"], a["filename"], a["content_type"],
             a["size"], a.get("encoding", "")))


def refresh_flags(conn, db, folder):
    """Mirror the server's IMAP flags into messages.flags for one folder.

    The dashboard's TODO list is driven by those flags (Outlook's follow-up
    flag is ``\\Flagged``), so this is how a flag set or cleared in Outlook
    shows up in the app. Read-only and cheap: one SEARCH + a few batched FETCH
    commands, no bodies. Returns the number of rows updated.
    """
    status, _ = conn.select(folder, readonly=True)
    if status != "OK":
        print(f"{folder}: flag refresh skipped (select failed)")
        return 0
    typ, data = conn.uid("SEARCH", None, "ALL")
    if typ != "OK":
        print(f"{folder}: flag refresh skipped (search failed)")
        return 0
    uids = [int(u) for u in (data[0].split() if data and data[0] else [])]
    rows = {r["uid"]: (r["id"], r["flags"], r["status"])
            for r in db.execute(
                "SELECT id, uid, flags, status FROM messages WHERE folder = ?",
                (folder,))}
    updated = 0
    for i in range(0, len(uids), 200):
        chunk = uids[i:i + 200]
        typ, data = conn.uid("FETCH", ",".join(str(u) for u in chunk), "(FLAGS)")
        if typ != "OK":
            continue
        for item in data or []:
            meta = item[0] if isinstance(item, tuple) else item
            # Response looks like b'1 (UID 1 FLAGS (\\Seen \\Flagged))'; the
            # sequence number starts the line, FLAGS can come after UID.
            seq = re.match(rb"(\d+)\s+\(", meta or b"")
            fm = re.search(rb"FLAGS \(([^)]*)\)", meta or b"")
            if not seq or not fm:
                continue
            # FETCH answers use the sequence number; the UID is inside the
            # response only because we asked by UID set. Use the UID when
            # present, else fall back to the sequence number.
            um = re.search(rb"UID (\d+)", meta or b"")
            uid = int(um.group(1)) if um else int(seq.group(1))
            flags = fm.group(1).decode("ascii", "replace")
            known = rows.get(uid)
            if known is None:
                continue
            # A row archived by "Done" that the user has deliberately flagged
            # again in Outlook comes back into the TODO list (still in folder).
            status = ("active" if "\\flagged" in flags.lower()
                      and known[2] == "archived" else known[2])
            if known[1] == flags and known[2] == status:
                continue
            db.execute("UPDATE messages SET flags = ?, status = ? WHERE id = ?",
                       (flags, status, known[0]))
            updated += 1
    db.commit()
    print(f"{folder}: flag refresh, {updated} changed")
    return updated


def wipe_folder(db, folder):
    """Drop one folder's rows (and their judge/translation rows). Returns count."""
    ids = [r[0] for r in db.execute("SELECT id FROM messages WHERE folder = ?", (folder,))]
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    db.execute(f"DELETE FROM classify WHERE msg_rowid IN ({marks})", ids)
    db.execute(f"DELETE FROM translations WHERE msg_rowid IN ({marks})", ids)
    db.execute(f"DELETE FROM attachments WHERE msg_rowid IN ({marks})", ids)
    db.execute(f"DELETE FROM messages WHERE id IN ({marks})", ids)
    db.commit()
    return len(ids)


def migrate_legacy(conn, db, folder, uidnext, me="", my_names=()):
    """One-time catch-up for DBs populated before UID-based ingest.

    Legacy rows keep IMAP sequence numbers in messages.uid, so they cannot be
    matched by UID. Fetch a recent window and dedupe by Message-ID (or the
    parsed envelope when the server omits it), then jump the watermark to the
    mailbox's next UID. Returns the watermark to sync from.
    """
    newest = db.execute("SELECT MAX(received) FROM messages WHERE folder = ?",
                        (folder,)).fetchone()[0]
    if not newest:
        return 0  # empty folder: normal full sync below
    try:
        since = (datetime.fromisoformat(newest).date() - timedelta(days=3))
    except ValueError:
        since = datetime.now(timezone.utc).date()
    typ, data = conn.uid("SEARCH", None, "SINCE", since.strftime("%d-%b-%Y"))
    if typ != "OK":
        raise RuntimeError(f"{folder}: legacy SEARCH failed; watermark not advanced")
    try:
        uids = sorted(int(u) for u in
                      (data[0].split() if data and data[0] else []))
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{folder}: malformed legacy SEARCH response") from exc
    new = 0
    for uid in uids:
        flags, raw = fetch_raw(conn, uid)
        if raw is None:
            # Keep the old rows we already stored, but do not publish a
            # watermark. The next run sees no sync_state and retries.
            db.commit()
            raise RuntimeError(
                f"{folder}: legacy FETCH failed for uid {uid}; watermark not advanced")
        if store(db, folder, uid, raw, flags, me, my_names):
            new += 1
    db.commit()
    print(f"{folder}: legacy catch-up, {new} new message(s) of {len(uids)} checked")
    return (uidnext - 1) if uidnext else 0


def sync_folder(conn, db, folder, limit, full, me="", my_names=()):
    uidvalidity, uidnext = folder_status(conn, folder)
    if uidvalidity is None:
        print(f"SKIP folder {folder} (no UIDVALIDITY)")
        return 0
    status, _ = conn.select(folder, readonly=True)
    if status != "OK":
        print(f"SKIP folder {folder} (select failed)")
        return 0

    state = db.execute("SELECT uidvalidity, last_uid FROM sync_state WHERE folder = ?",
                       (folder,)).fetchone()
    if state and state["uidvalidity"] != uidvalidity:
        dropped = wipe_folder(db, folder)
        print(f"{folder}: UIDVALIDITY changed ({state['uidvalidity']} -> {uidvalidity}); "
              f"rebuilt folder, dropped {dropped} stale row(s)")
        state = None

    if full:
        if state is not None:
            wipe_folder(db, folder)
        last_uid = 0
        db.execute("""INSERT OR REPLACE INTO sync_state
                      (folder, uidvalidity, last_uid, updated_at)
                      VALUES (?, ?, 0, datetime('now'))""", (folder, uidvalidity))
        db.commit()
    elif state is None:
        # Publish the watermark only after the legacy catch-up completes.
        # migrate_legacy raises on any search/fetch failure, leaving the
        # folder without sync_state so the next run retries instead of
        # permanently skipping the failed UIDs.
        last_uid = migrate_legacy(conn, db, folder, uidnext, me, my_names)
        db.execute("""INSERT INTO sync_state
                      (folder, uidvalidity, last_uid, updated_at)
                      VALUES (?, ?, ?, datetime('now'))""",
                   (folder, uidvalidity, last_uid))
        db.commit()
    else:
        last_uid = state["last_uid"]

    if last_uid > 0:
        typ, data = conn.uid("SEARCH", None, f"UID {last_uid + 1}:*")
    else:
        typ, data = conn.uid("SEARCH", None, "ALL")
    if typ != "OK":
        print(f"SKIP search {folder}")
        return 0
    uids = [int(u) for u in (data[0].split() if data and data[0] else [])]
    # "UID n:*" also returns the last message even when its UID <= n.
    uids = [u for u in uids if u > last_uid]
    if limit:
        uids = uids[:limit]  # oldest pending first, so the watermark stays contiguous

    new = 0
    synced = last_uid
    for uid in uids:
        flags, raw = fetch_raw(conn, uid)
        if raw is None:
            print(f"{folder}: FETCH failed for uid {uid}; stopping here (retried next run)")
            break
        if store(db, folder, uid, raw, flags, me, my_names):
            new += 1
        synced = uid
    db.execute("UPDATE sync_state SET last_uid = ?, updated_at = datetime('now') "
               "WHERE folder = ?", (synced, folder))
    db.commit()
    print(f"{folder}: {new} new message(s) (uid {last_uid} -> {synced})")
    return new


def reconcile_folder(conn, db, folder):
    """Mark DB rows whose message left the server folder as archived.

    Called after each incremental folder sync. UID SEARCH ALL gives the UIDs
    currently in the folder; rows we still hold as 'active' whose UID is not
    in that set were moved/deleted server-side, so they become 'archived'
    (kept as history, excluded from TODO views).
    """
    status, _ = conn.select(folder, readonly=True)
    if status != "OK":
        print(f"{folder}: reconcile skipped (select failed)")
        return 0
    typ, data = conn.uid("SEARCH", None, "ALL")
    if typ != "OK":
        print(f"{folder}: reconcile skipped (search failed)")
        return 0
    live = {int(u) for u in (data[0].split() if data and data[0] else [])}
    rows = db.execute("SELECT id, uid FROM messages WHERE folder = ? AND status = 'active'",
                      (folder,)).fetchall()
    gone = [r["id"] for r in rows if r["uid"] not in live]
    for i in range(0, len(gone), 500):
        chunk = gone[i:i + 500]
        q = ",".join("?" * len(chunk))
        db.execute(f"UPDATE messages SET status = 'archived' WHERE id IN ({q})", chunk)
    db.commit()
    print(f"{folder}: reconciled, {len(gone)} archived")
    return len(gone)


def main():
    ap = argparse.ArgumentParser(description="Incremental IMAP ingest into SQLite")
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent / "config.toml"))
    ap.add_argument("--folders", default="INBOX,INBOX/Sent")
    ap.add_argument("--limit", type=int, default=0,
                    help="max messages per folder per run (oldest pending first)")
    ap.add_argument("--full", action="store_true",
                    help="rebuild the listed folders from scratch (drops their judge rows)")
    args = ap.parse_args()

    import tomllib
    with open(args.config, "rb") as f:
        cfg = tomllib.load(f)
    imap_cfg = cfg["imap"]
    # The user's own address(es): 'me' defaults to the IMAP username. Used to
    # classify each message's recipient headers as my_role (to / cc / neither).
    me = imap_cfg.get("me") or imap_cfg.get("username", "")
    my_names = imap_cfg.get("my_names") or []
    password = fetch_imap.read_password(Path(imap_cfg["password_file"]))
    conn = fetch_imap.connect(cfg, password)
    db = connect()
    init_db(db)

    total_new = 0
    for folder in args.folders.split(","):
        folder = folder.strip()
        if not folder:
            continue
        total_new += sync_folder(conn, db, folder, args.limit, args.full,
                                 me, my_names)
        # Only reconcile after a clean incremental pass: with --full or --limit
        # the sync may legitimately lag behind the server folder.
        if not args.full and not args.limit:
            reconcile_folder(conn, db, folder)
        # Flags are cheap to re-read and change independently of new mail
        # (Outlook follow-up flags), so always refresh them.
        refresh_flags(conn, db, folder)

    conn.logout()
    print(f"TOTAL: {total_new}")
    print("OK")


if __name__ == "__main__":
    main()
