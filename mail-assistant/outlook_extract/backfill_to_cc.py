#!/usr/bin/env python3
"""Backfill messages.to_cc (display recipients) from the Outlook cache.

The column lets ask/search tell who a message was addressed to — key for
"did I reply to X?" questions, where the answer lives in Sent rows whose
recipient (to_cc) is X while from_addr is the user.

Two passes, like backfill_bodies.py:
  1. archive_backup.jsonl (484 archive messages, display_to recorded),
  2. a full scan of the example-mailbox cache (inbox/sent/archive copies).
Matching by internet-message-id, else subject+sender within 5 minutes
(timezone-aware). Re-runnable; never overwrites a non-empty to_cc.
"""
import json
import os
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from backfill_bodies import BACKUP, collect_cache_index, pdate
from schema import connect as db_connect


def main():
    db = db_connect(os.environ.get('MAILSTORE_DB',
                                    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'mailstore.db')))
    rows = db.execute(
        "SELECT id, folder, message_id, subject, from_addr, received "
        "FROM messages WHERE to_cc = ''").fetchall()
    print(f'rows with empty to_cc: {len(rows)}')

    # pass 1: archive backup
    cache = [json.loads(line) for line in open(BACKUP, encoding='utf-8')]
    by_iid = {c['internet_message_id']: c for c in cache if c['internet_message_id']}
    by_env = {}
    for c in cache:
        key = ((c.get('subject') or '').strip(), (c.get('from_addr') or '').lower())
        by_env.setdefault(key, []).append(c)

    # pass 2: full example cache
    print('scanning full example cache...')
    all_iid, all_env = collect_cache_index()
    print(f'cache index: {len(all_iid)} by iid, '
          f'{sum(len(v) for v in all_env.values())} by envelope')

    def match(cands_iid, cands_env, r, rd):
        if r['message_id'] and r['message_id'] in cands_iid:
            return cands_iid[r['message_id']]
        key = ((r['subject'] or '').strip(), (r['from_addr'] or '').lower())
        for cand in cands_env.get(key, []):
            cd = pdate(cand.get('date') or cand.get('date_received')
                       or cand.get('date_sent'))
            if rd and cd and abs((rd - cd).total_seconds()) <= 300:
                return cand
        return None

    filled = unmatched = 0
    for r in rows:
        rd = pdate(r['received'])
        c = match(by_iid, by_env, r, rd)
        if c is None:
            c = match(all_iid, all_env, r, rd)
        to = (c.get('display_to') or '').strip() if c else ''
        if not to:
            unmatched += 1
            continue
        db.execute("UPDATE messages SET to_cc = ? WHERE id = ?", (to, r['id']))
        filled += 1
    db.commit()
    print(f'to_cc backfilled: {filled}, no cache match: {unmatched}')
    left = db.execute("SELECT COUNT(*) FROM messages WHERE to_cc = ''").fetchone()[0]
    print(f'rows still without to_cc: {left}')


if __name__ == '__main__':
    main()