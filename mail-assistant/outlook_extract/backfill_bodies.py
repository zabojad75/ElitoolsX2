#!/usr/bin/env python3
"""Backfill empty body_text in existing app rows (INBOX/INBOX/Sent) from the
Outlook cache backup. Those rows were ingested from IMAP with no text/plain
part (attachment-only mail), so the app stored nothing to search — while the
Outlook cache holds the rendered body of the same message.

Only touches rows whose body is < 20 chars; fills from archive_backup.jsonl
matches (same internet-message-id, or same subject+sender within 5 minutes
timezone-aware). Re-runnable; never shortens a body.
"""
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from leveldb_read import SSTable, iter_ldb_files
from record_parse import parse_message, get_str, read_string, parse_body, marker
from extract_archive import load_record, wal_puts
from schema import connect as db_connect
import mailutil

BACKUP = os.path.join(HERE, 'archive_backup.jsonl')
MAILBOX = os.environ.get('MAILBOX', 'you@example.com')


def collect_cache_index():
    """All example-mailbox messages from the cache: iid + envelope -> body."""
    D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

    def mailbox_of(rec):
        m = rec.find(marker('mailboxSmtpAddress'))
        if m >= 0:
            s, _ = read_string(rec, m + 2 + len('mailboxSmtpAddress'))
            return s or ''
        return ''

    # folder id -> mailbox
    folder_mbox = {}
    for fn in iter_ldb_files(D):
        try:
            t = SSTable(fn)
        except Exception:
            continue
        for k, v in t.entries():
            if b'MailFolder' not in v[:400] or b'displayName' not in v:
                continue
            rec = load_record(v) or v
            fid = get_str(rec, 'id')
            if fid:
                folder_mbox[fid] = mailbox_of(rec)

    idx_iid = {}
    idx_env = {}
    vals = []
    for fn in iter_ldb_files(D):
        try:
            t = SSTable(fn)
        except Exception:
            continue
        for k, v in t.entries():
            vals.append(v)
    vals.extend(v for k, v in wal_puts())
    for v in vals:
        if b'Message' not in v[:200]:
            continue
        rec = load_record(v)
        if rec is None:
            continue
        m = parse_message(rec)
        if m is None:
            continue
        pid = m.get('parent_folder_id')
        if not pid or folder_mbox.get(pid) != MAILBOX:
            continue
        body_html, _ = parse_body(rec)
        body_text = (body_html or '')
        import record_parse
        if body_text:
            body_text = record_parse.html_to_text(body_text)
        if not body_text or len(body_text.strip()) < 20:
            continue
        entry = {'body': body_text.strip(),
                 'subject': m.get('subject'),
                 'from_addr': m.get('from_addr'),
                 'date': m.get('date_received') or m.get('date_sent'),
                 'display_to': m.get('display_to') or ''}
        if m.get('internet_message_id'):
            idx_iid.setdefault(m['internet_message_id'], entry)
        key = ((m.get('subject') or '').strip(), (m.get('from_addr') or '').lower())
        idx_env.setdefault(key, []).append(entry)
    return idx_iid, idx_env


def pdate(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace('Z', '+00:00'))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def main():
    db = db_connect(os.environ.get('MAILSTORE_DB',
                                    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'mailstore.db')))
    rows = db.execute(
        "SELECT id, folder, message_id, subject, from_addr, received, body_text "
        "FROM messages WHERE folder IN ('INBOX', 'INBOX/Sent') "
        "AND length(body_text) < 20").fetchall()
    print(f'empty-bodied app rows: {len(rows)}')

    # pass 1: archive backup (already on disk)
    cache = [json.loads(line) for line in open(BACKUP, encoding='utf-8')]
    by_iid = {c['internet_message_id']: c for c in cache if c['internet_message_id']}
    by_env = {}
    for c in cache:
        key = ((c.get('subject') or '').strip(), (c.get('from_addr') or '').lower())
        by_env.setdefault(key, []).append(c)

    # pass 2: full example cache scan for the rest
    print('scanning full example cache for the rest...')
    all_iid, all_env = collect_cache_index()
    print(f'cache index: {len(all_iid)} by iid, '
          f'{sum(len(v) for v in all_env.values())} by envelope')

    def match(cands_iid, cands_env, r, rd):
        if r['message_id'] and r['message_id'] in cands_iid:
            return cands_iid[r['message_id']]
        key = ((r['subject'] or '').strip(), (r['from_addr'] or '').lower())
        for cand in cands_env.get(key, []):
            cd = pdate(cand.get('date'))
            if rd and cd and abs((rd - cd).total_seconds()) <= 300:
                return cand
        return None

    filled = unmatched = 0
    for r in rows:
        rd = pdate(r['received'])
        c = match(by_iid, by_env, r, rd)
        if c is None:
            c = match(all_iid, all_env, r, rd)
        if c is None:
            unmatched += 1
            continue
        body = (c.get('body_text') or c.get('body') or '').strip()
        if len(body) < 20:
            unmatched += 1
            continue
        if r['folder'] == 'INBOX/Sent':
            # asks_question drives "already replied" detection on own sent
            # text; recompute now that the body exists. INBOX rows keep 0
            # (the flag is only ever set for sent mail).
            db.execute(
                "UPDATE messages SET body_text = ?, asks_question = ? WHERE id = ?",
                (body[:5000], mailutil.asks_question(body), r['id']))
        else:
            db.execute("UPDATE messages SET body_text = ? WHERE id = ?",
                       (body[:5000], r['id']))
        filled += 1
    db.commit()
    print(f'backfilled: {filled}, no cache match: {unmatched}')

    left = db.execute(
        "SELECT COUNT(*) FROM messages WHERE folder IN ('INBOX', 'INBOX/Sent') "
        "AND length(body_text) < 20").fetchone()[0]
    print(f'empty-bodied rows remaining: {left}')


if __name__ == '__main__':
    main()