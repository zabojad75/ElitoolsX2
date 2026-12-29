#!/usr/bin/env python3
"""Backfill messages.my_role from the real To/Cc headers on the IMAP server.

The merged to_cc column cannot be split retroactively (Outlook display
strings, and senders mix ';' and ',' inside a single header), so the role is
re-derived from the server: batched BODY.PEEK[HEADER.FIELDS (TO CC)] fetches,
a few bytes per mail and never marking anything as read. Rows whose message
left the server keep my_role='' (unknown, treated as directly addressed).

Re-runnable: only rows with an empty my_role are fetched.

Run: python3 backfill_my_role.py [--config PATH] [--batch N]
"""
import argparse
import email
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_imap  # noqa: E402
import mailutil  # noqa: E402
from ingest import decode_header_value  # noqa: E402
from schema import connect, init_db  # noqa: E402


def role_from_headers(hdr_bytes, me, my_names):
    """(my_role, to_hdr, cc_hdr) from a HEADER.FIELDS fetch body, or None."""
    if not hdr_bytes or not hdr_bytes.strip():
        return None  # nothing came back: leave the row unknown
    msg = email.message_from_bytes(hdr_bytes)
    to_h = decode_header_value(msg.get("To", ""))
    cc_h = decode_header_value(msg.get("Cc", ""))
    if not to_h.strip() and not cc_h.strip():
        return None  # no recipient headers at all
    return mailutil.my_role_for(to_h, cc_h, me, my_names), to_h, cc_h


def fetch_batch(conn, uids):
    """BODY.PEEK the To/Cc headers of a UID batch. Returns {uid: hdr_bytes}.

    Falls back to per-UID fetches when the batched command fails, so one bad
    UID cannot stall the whole batch.
    """
    out = {}

    def one(uid):
        try:
            typ, data = conn.uid("FETCH", str(uid),
                                 "(BODY.PEEK[HEADER.FIELDS (TO CC)])")
        except Exception:  # noqa: BLE001  (dead UID / protocol hiccup)
            return None
        if typ != "OK" or not data or data[0] is None:
            return None
        item = data[0]
        meta, hdr = item if isinstance(item, tuple) else (item, b"")
        if isinstance(meta, str):
            meta = meta.encode("utf-8", "replace")
        # Response like b'5 (UID 123 BODY[HEADER.FIELDS (TO CC)] {87}'
        if meta and b"BODY[HEADER" not in meta:
            return None
        return hdr or b""

    if not uids:
        return out
    try:
        typ, data = conn.uid("FETCH", ",".join(str(u) for u in uids),
                             "(BODY.PEEK[HEADER.FIELDS (TO CC)])")
    except Exception:  # noqa: BLE001
        typ, data = "NO", None
    if typ == "OK" and data:
        for item in data:
            if not isinstance(item, tuple):
                continue
            meta, hdr = item
            um = re.search(rb"UID (\d+)", meta or b"")
            if um:
                out[int(um.group(1))] = hdr or b""
        return out
    # Batched fetch failed (some servers dislike large sets): go one by one.
    for uid in uids:
        hdr = one(uid)
        if hdr is not None:
            out[uid] = hdr
    return out


def main():
    ap = argparse.ArgumentParser(description="Backfill messages.my_role")
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent / "config.toml"))
    ap.add_argument("--batch", type=int, default=50,
                    help="UIDs per IMAP FETCH command")
    args = ap.parse_args()

    import tomllib
    with open(args.config, "rb") as f:
        cfg = tomllib.load(f)
    imap_cfg = cfg["imap"]
    me = imap_cfg.get("me") or imap_cfg.get("username", "")
    my_names = imap_cfg.get("my_names") or []
    if not me:
        raise SystemExit("ERROR: no [imap] username/me in the config; "
                         "cannot classify roles.")

    password = fetch_imap.read_password(Path(imap_cfg["password_file"]))
    conn = fetch_imap.connect(cfg, password)
    db = connect()
    init_db(db)

    counts = {}
    try:
        for (folder,) in db.execute(
                "SELECT DISTINCT folder FROM messages ORDER BY folder").fetchall():
            rows = db.execute(
                "SELECT id, uid FROM messages WHERE folder = ? AND my_role = ''",
                (folder,)).fetchall()
            if not rows:
                continue
            status, _ = conn.select(folder, readonly=True)
            if status != "OK":
                print(f"{folder}: select failed, skipping {len(rows)} row(s)")
                continue
            filled = skipped = 0
            by_uid = {r["uid"]: r["id"] for r in rows}
            uids = sorted(by_uid)
            for i in range(0, len(uids), args.batch):
                chunk = uids[i:i + args.batch]
                headers = fetch_batch(conn, chunk)
                for uid, hdr in headers.items():
                    parsed = role_from_headers(hdr, me, my_names)
                    if parsed is None:
                        skipped += 1
                        continue
                    role = parsed[0]
                    db.execute("UPDATE messages SET my_role = ? WHERE id = ?",
                               (role, by_uid[uid]))
                    counts[role] = counts.get(role, 0) + 1
                    filled += 1
                db.commit()
            print(f"{folder}: {filled} role(s) set, {skipped} without headers, "
                  f"{len(rows) - filled - skipped} not reachable on server")
    finally:
        conn.logout()

    total = sum(counts.values())
    print("distribution:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
          or "none", f"({total} total)")
    left = db.execute("SELECT COUNT(*) FROM messages WHERE my_role = ''").fetchone()[0]
    print(f"rows still unknown: {left}")
    db.close()
    print("OK")


if __name__ == "__main__":
    main()