#!/usr/bin/env python3
"""Compare the 484 example archive messages from the cache against the app DB.
How many are new vs duplicates (by internet_message_id, then subject+date)?"""
import os, sys, sqlite3, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files, read_varint, snappy_decompress_fast
from record_parse import parse_message, get_str, read_string, parse_body, marker

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

def load_record(v):
    try:
        _, p = read_varint(v, 0)
    except IndexError:
        return None
    mk = v[p:p + 3]
    if mk == b'\xff\x15\xfe':
        return v[p:]
    if mk == b'\xff\x11\x02':
        try:
            return snappy_decompress_fast(v[p + 3:])
        except Exception:
            return None
    return None

# example Archives + Archive folder ids (from census3)
ARCHIVES_ID = 'AQMkAGM4YzkwMAItOTU3NwAtOTFjNS0wMAItMDAKAC4AAAMriMVZQ1hmQ6bXlfd0xmOKAQDzNWR7L6AsR7HlOqESvWPeAAAARNY/ogAAAA=='
ARCHIVE_ID = 'AQMkAGM4YzkwMAItOTU3NwAtOTFjNS0wMAItMDAKAC4AAAMriMVZQ1hmQ6bXlfd0xmOKAQDzNWR7L6AsR7HlOqESvWPeAAACAS8AAAA='

msgs = {}
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        if b'Message' not in v[:200]:
            continue
        rec = load_record(v)
        if rec is None:
            continue
        m = parse_message(rec)
        if m is None:
            continue
        pid = m.get('parent_folder_id')
        if pid not in (ARCHIVES_ID, ARCHIVE_ID):
            continue
        key = m.get('internet_message_id') or m.get('item_id')
        if not key:
            continue
        body, kind = parse_body(rec)
        has_body = body is not None and len(body) > 0
        old = msgs.get(key)
        if old is None or (has_body and not old[1]):
            msgs[key] = (m, has_body, pid)

print(f'cache archive messages: {len(msgs)}')

conn = sqlite3.connect(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'mailstore.db'))
conn.row_factory = sqlite3.Row
db_by_iid = {}
db_by_subj_date = {}
for r in conn.execute("SELECT id, folder, message_id, subject, received, status FROM messages"):
    if r['message_id']:
        db_by_iid.setdefault(r['message_id'], []).append(dict(r))
    sd = (r['subject'] or '').strip(), (r['received'] or '')[:16]
    db_by_subj_date.setdefault(sd, []).append(dict(r))

dup_iid = 0
dup_sd = 0
new = 0
new_list = []
from datetime import datetime, timedelta

def pdate(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace('Z', '+00:00'))
        return d.replace(tzinfo=None)  # naive for comparison
    except ValueError:
        return None

# index app rows by (subject, from_addr) for fuzzy-date matching
db_by_subj_from = collections.defaultdict(list)
for r in conn.execute("SELECT id, folder, message_id, subject, received, status, from_addr FROM messages"):
    db_by_subj_from[((r['subject'] or '').strip(), (r['from_addr'] or '').lower())].append(
        (r['id'], pdate(r['received']), r['status'], r['folder']))

for key, (m, has_body, pid) in msgs.items():
    iid = m.get('internet_message_id') or ''
    if iid and iid in db_by_iid:
        dup_iid += 1
        continue
    sub = (m.get('subject') or '').strip()
    fa = (m.get('from_addr') or '').lower()
    md = pdate(m.get('date_received') or m.get('date_sent'))
    hit = False
    for (rid, rd, st, fo) in db_by_subj_from.get((sub, fa), []):
        if md and rd and abs((md - rd).total_seconds()) <= 300:
            hit = True
            break
    if hit:
        dup_sd += 1
        continue
    new += 1
    new_list.append(m)

print(f'dup by internet_message_id: {dup_iid}')
print(f'dup by subject+date (no iid match): {dup_sd}')
print(f'genuinely NEW (not in app DB): {new}')

# sample of new
print('\n=== sample of NEW messages ===')
for m in sorted(new_list, key=lambda x: x.get('date_received') or '')[:10]:
    print(f'  {m.get("date_received","?")[:19]} | {(m.get("from_addr") or "?")[:32]:32} | {(m.get("subject") or "")[:60]}')
print('...')
for m in sorted(new_list, key=lambda x: x.get('date_received') or '')[-5:]:
    print(f'  {m.get("date_received","?")[:19]} | {(m.get("from_addr") or "?")[:32]:32} | {(m.get("subject") or "")[:60]}')

# date range of all archive msgs
dates = sorted((m.get('date_received') or m.get('date_sent') or '?')[:10] for (m, b, p) in msgs.values())
print(f'\ndate range: {dates[0]} .. {dates[-1]}')
yr = collections.Counter(d[:4] for d in dates if d != '?')
print(f'by year: {dict(sorted(yr.items()))}')