#!/usr/bin/env python3
"""One-off cleanup: remove LOCAL/Archives rows that duplicate an existing
non-LOCAL row, now that the received-date comparison is timezone-aware
(the first import compared naive datetimes, so UTC vs +02:00 dates ~1-2h
apart slipped through as "new")."""
import difflib
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from record_parse import html_to_text
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from schema import connect as db_connect

LOCAL_FOLDER = 'LOCAL/Archives'


def pdate(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace('Z', '+00:00'))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def norm_body(s):
    if s and '<' in s and '>' in s:
        s = html_to_text(s)
    return re.sub(r'\s+', ' ', (s or '').lower()).strip()


def build_survivor_index(rows):
    """Index non-LOCAL rows by message-id and envelope, with full body length."""
    by_iid = {}
    by_env = {}
    for r in rows:
        body = norm_body(r['body_text'])
        entry = {
            'id': r['id'],
            'date': pdate(r['received']),
            'body': body[:400],
            'body_len': len(body),
        }
        mid = r['message_id']
        if mid:
            by_iid.setdefault(mid, []).append(entry)
        key = ((r['subject'] or '').strip(), (r['from_addr'] or '').lower())
        by_env.setdefault(key, []).append(entry)
    return by_iid, by_env


def removal_reason(local_row, by_iid, by_env):
    """Return why a LOCAL row is safe to delete, or None (fail closed).

    A LOCAL row is removable only when a comparable surviving copy exists
    and is at least as complete by body length. Envelope fallback requires
    valid parsed dates on both sides and matching/similar bodies.
    """
    local_body = norm_body(local_row['body_text'])
    local_len = len(local_body)
    lb = local_body[:400]
    mid = local_row['message_id']
    if mid and mid in by_iid:
        if any(e['body_len'] >= local_len for e in by_iid[mid]):
            return 'iid'

    ld = pdate(local_row['received'])
    if ld is None:
        return None
    key = ((local_row['subject'] or '').strip(),
           (local_row['from_addr'] or '').lower())
    for e in by_env.get(key, []):
        od = e['date']
        if od is None:
            continue
        if abs((ld - od).total_seconds()) > 300:
            continue
        ob = e['body']
        if len(lb) < 20 or len(ob) < 20:
            if lb != ob:
                continue
        elif difflib.SequenceMatcher(None, lb, ob).ratio() < 0.6:
            continue
        if e['body_len'] >= local_len:
            return 'envelope+body'
    return None


def plan_cleanup(local_rows, survivor_rows):
    """Pure decision pass: list of (local_id, reason) safe to delete."""
    by_iid, by_env = build_survivor_index(survivor_rows)
    victims = []
    for r in local_rows:
        why = removal_reason(r, by_iid, by_env)
        if why:
            victims.append((r['id'], why))
    return victims


def main():
    db = db_connect(os.environ.get('MAILSTORE_DB',
                                  os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'mailstore.db')))
    by_iid, by_env = build_survivor_index(db.execute(
        "SELECT id, folder, message_id, subject, from_addr, received, body_text "
        "FROM messages WHERE folder <> ?", (LOCAL_FOLDER,)))

    victims = []
    for r in db.execute(
            "SELECT id, message_id, subject, from_addr, received, body_text "
            "FROM messages WHERE folder = ?", (LOCAL_FOLDER,)):
        why = removal_reason(r, by_iid, by_env)
        if why:
            victims.append((r['id'], why))

    print(f'LOCAL rows: '
          f'{db.execute("SELECT COUNT(*) FROM messages WHERE folder = ?", (LOCAL_FOLDER,)).fetchone()[0]}, '
          f'duplicates to remove: {len(victims)}')
    for mid, why in victims:
        db.execute("DELETE FROM messages WHERE id = ?", (mid,))
    db.commit()
    left = db.execute("SELECT COUNT(*) FROM messages WHERE folder = ?",
                      (LOCAL_FOLDER,)).fetchone()[0]
    fts = db.execute(
        "SELECT COUNT(*) FROM msg_fts JOIN messages m ON m.id = msg_fts.rowid "
        "WHERE m.folder = ?", (LOCAL_FOLDER,)).fetchone()[0]
    print(f'removed {len(victims)}; LOCAL rows left: {left}; FTS rows: {fts}')


if __name__ == '__main__':
    main()