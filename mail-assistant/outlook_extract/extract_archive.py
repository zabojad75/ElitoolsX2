#!/usr/bin/env python3
"""Extract the locally-archived Outlook emails (example Archives/Archive
folders) from the IndexedDB snapshot and import the ones not already in
mailstore.db as folder 'LOCAL/Archives'.

Rows are inserted with status='archived' (searchable via ask/search, kept out
of the dashboard TODO/judge views) and are never touched by ingest.py's
reconcile_folder()/refresh_flags() because those only query their own IMAP
folders.

Also writes a full JSONL backup (every archive message with the complete HTML
body) to archive_backup.jsonl — the Outlook cache is the only copy of some of
these mails, so this file is the durable safety net.

Re-runnable: already-imported or already-known messages are skipped.
"""
import difflib
import json
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from leveldb_read import SSTable, iter_ldb_files, read_varint, snappy_decompress_fast
from record_parse import parse_message, get_str, read_string, parse_body, html_to_text, marker
from schema import connect as db_connect
import mailutil

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')
WAL = D + '/123356.log'
BACKUP = os.path.join(HERE, 'archive_backup.jsonl')
LOCAL_FOLDER = 'LOCAL/Archives'
MAILBOX = os.environ.get('MAILBOX', 'you@example.com')
FOLDER_NAMES = ('Archives', 'Archive')   # custom + distinguished archive


def load_record(v):
    """Clean record bytes for a raw IDB value (handles the snappy wrapper)."""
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


def decode_wal_entries(data):
    """Decode raw LevelDB WAL bytes into complete logical write batches.

    FULL records are complete on their own; FIRST/MIDDLE/LAST fragments are
    joined. Incomplete trailing fragments are dropped (fail closed).
    """
    pos, recs = 0, []
    while pos + 7 <= len(data):
        ln = int.from_bytes(data[pos + 4:pos + 6], 'little')
        typ = data[pos + 6]
        if ln == 0 and typ == 0:
            pos += 1
            continue
        if pos + 7 + ln > len(data):
            break
        recs.append((typ, data[pos + 7:pos + 7 + ln]))
        pos += 7 + ln
    entries, cur = [], None
    for typ, p in recs:
        if typ == 1:  # FULL: standalone complete record
            cur = None
            entries.append(p)
        elif typ == 2:  # FIRST: start of a fragmented record
            cur = bytearray(p)
        elif typ == 3:  # MIDDLE: continuation of a fragmented record
            if cur is not None:
                cur += p
        elif typ == 4:  # LAST: end of a fragmented record
            if cur is not None:
                cur += p
                entries.append(bytes(cur))
            cur = None
    # Any remaining cur is a FIRST/MIDDLE without LAST: incomplete, ignored.
    return entries


def parse_wal_entry_puts(entries):
    """Extract (key, value) puts from decoded WAL write-batch entries."""
    puts = []
    for e in entries:
        if len(e) < 12:
            continue
        cnt = int.from_bytes(e[8:12], 'little')
        p = 12
        try:
            for _ in range(cnt + 8):
                if p >= len(e):
                    break
                t = e[p]; p += 1
                klen, p = read_varint(e, p)
                key = e[p:p + klen]; p += klen
                if t == 1:
                    vlen, p = read_varint(e, p)
                    puts.append((key, e[p:p + vlen])); p += vlen
                elif t == 4:
                    dlen, p = read_varint(e, p)
                    p += dlen
                elif t in (0, 2):
                    pass
                else:
                    break
        except Exception:
            pass
    return puts


def wal_puts_from_data(data):
    """All (key, value) puts from raw WAL bytes."""
    return parse_wal_entry_puts(decode_wal_entries(data))


def wal_puts():
    """All (key, value) puts from the WAL log."""
    with open(WAL, 'rb') as fh:
        return wal_puts_from_data(fh.read())


def find_archive_folders():
    """Folder records -> ids of the example mailbox's archive folders."""
    targets = {}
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
            name = get_str(rec, 'displayName')
            if not fid or not name:
                continue
            m = rec.find(marker('mailboxSmtpAddress'))
            mbox = ''
            if m >= 0:
                s, _ = read_string(rec, m + 2 + len('mailboxSmtpAddress'))
                if s:
                    mbox = s
            if mbox == MAILBOX and name in FOLDER_NAMES:
                targets[fid] = name
    return targets


def collect_messages(targets):
    """All archive-folder messages from SSTs + WAL, deduped by iid."""
    best = {}   # iid/itemid -> (fields, body_html, body_text, folder_name)
    for source in ('sst', 'wal'):
        if source == 'sst':
            vals = []
            for fn in iter_ldb_files(D):
                try:
                    t = SSTable(fn)
                except Exception:
                    continue
                for k, v in t.entries():
                    vals.append(v)
        else:
            vals = [v for k, v in wal_puts()]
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
            if pid not in targets:
                continue
            iid = m.get('internet_message_id') or m.get('item_id')
            if not iid:
                continue
            body_html, kind = parse_body(rec)
            body_text = html_to_text(body_html) if body_html else ''
            has_body = bool(body_html)
            old = best.get(iid)
            if old is None or (has_body and not old[3]):
                best[iid] = (m, body_html or '', body_text, has_body,
                            targets[pid])
    return best


def pdate(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace('Z', '+00:00'))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _norm_body(s):
    """Compare bodies fairly: the app sometimes stores raw HTML as body_text
    (text/html-only mails), while cache bodies arrive pre-stripped."""
    if s and '<' in s and '>' in s:
        s = html_to_text(s)
    return re.sub(r'\s+', ' ', (s or '').lower()).strip()


def known_in_db(db):
    """Index existing rows for dedup: iid set + (subject, from) envelope index."""
    by_iid = set()
    by_env = {}
    for r in db.execute(
            "SELECT id, message_id, subject, from_addr, received, body_text FROM messages"):
        if r['message_id']:
            by_iid.add(r['message_id'])
        key = ((r['subject'] or '').strip(), (r['from_addr'] or '').lower())
        by_env.setdefault(key, []).append(
            (pdate(r['received']), _norm_body(r['body_text'])[:400]))
    return by_iid, by_env


def is_dup(db_iid, db_env, m, body_text):
    """Is this cache message already stored (iid, or envelope + body match)?

    Envelope fallback is fail-closed: both parsed dates must exist within
    300 seconds, and the body must either match exactly when short or be
    similar otherwise.
    """
    iid = m.get('internet_message_id') or ''
    if iid and iid in db_iid:
        return 'iid'
    sub = (m.get('subject') or '').strip()
    fa = (m.get('from_addr') or '').lower()
    md = pdate(m.get('date_received') or m.get('date_sent'))
    if md is None:
        return None
    cache_body = _norm_body(body_text)[:400]
    for (rd, rb) in db_env.get((sub, fa), []):
        if rd is None:
            continue
        if abs((md - rd).total_seconds()) > 300:
            continue
        # same envelope within 5 min: confirm with the body
        if len(cache_body) < 20 or len(rb) < 20:
            if cache_body == rb:
                return 'envelope'   # short bodies must match exactly
            continue
        if difflib.SequenceMatcher(None, cache_body, rb).ratio() >= 0.6:
            return 'envelope+body'
    return None


def backup_record(m, body_html, body_text, folder_name):
    """One JSONL backup record for an archive message."""
    return {
        'internet_message_id': m.get('internet_message_id'),
        'item_id': m.get('item_id'),
        'folder': folder_name,
        'subject': m.get('subject'),
        'from_name': m.get('from_name'),
        'from_addr': m.get('from_addr'),
        'display_to': m.get('display_to'),
        'date_sent': m.get('date_sent'),
        'date_received': m.get('date_received'),
        'has_attachments': m.get('has_attachments'),
        'body_html': body_html,
        'body_text': body_text,
    }


def write_backup_safely(path, records, allow_empty_replace=False):
    """Atomically write JSONL backup records; never destroy an old backup.

    Writes/fsyncs/validates a temp file in the same directory, then
    os.replace()s the target. Refuses by default to replace a non-empty
    existing backup with zero records.
    """
    records = list(records)
    if (not records and os.path.exists(path) and os.path.getsize(path) > 0
            and not allow_empty_replace):
        raise RuntimeError(
            f'refusing to replace non-empty backup {path} with zero messages '
            '(pass allow_empty_replace=True to override)')
    directory = os.path.dirname(os.path.abspath(path)) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.' + os.path.basename(path) + '.',
                               suffix='.tmp', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            for rec in records:
                line = json.dumps(rec, ensure_ascii=False)
                if not isinstance(json.loads(line), dict):
                    raise ValueError('backup record is not a JSON object')
                fh.write(line + '\n')
            fh.flush()
            os.fsync(fh.fileno())
        # Re-read the complete temp file to validate before replacing.
        seen = 0
        with open(tmp, 'r', encoding='utf-8') as vh:
            for line in vh:
                if not isinstance(json.loads(line), dict):
                    raise ValueError('invalid backup JSONL line')
                seen += 1
        if seen != len(records):
            raise ValueError(
                f'backup validation failed: wrote {len(records)} records, '
                f'read back {seen}')
        os.replace(tmp, path)
        tmp = None
        try:
            dfd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
        return len(records)
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def next_local_uid(existing_uids, base_uid=900000):
    """Next unused LOCAL UID from MAX+1 (never reuses gaps/collides)."""
    nums = [u for u in existing_uids if u is not None]
    if not nums:
        return base_uid
    return max(base_uid, max(nums) + 1)


def allocate_local_uid(db, folder=LOCAL_FOLDER, base_uid=900000):
    row = db.execute(
        "SELECT MAX(uid) AS m FROM messages WHERE folder = ?",
        (folder,)).fetchone()
    max_uid = row['m'] if row is not None else None
    return next_local_uid([] if max_uid is None else [max_uid], base_uid)


def main(allow_empty_backup=False):
    db_path = os.environ.get('MAILSTORE_DB', os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'mailstore.db'))
    targets = find_archive_folders()
    print(f'archive folders: { {v: k[:40] for k, v in targets.items()} }')
    best = collect_messages(targets)
    print(f'unique archive messages in cache: {len(best)}')

    # 1. full JSONL backup of every archive message
    records = (backup_record(m, body_html, body_text, folder_name)
               for _iid, (m, body_html, body_text, _has_body, folder_name)
               in best.items())
    n_backup = write_backup_safely(
        BACKUP, records, allow_empty_replace=allow_empty_backup)
    print(f'backup written: {BACKUP} ({n_backup} messages)')

    # 2. dedup against the app DB
    db = db_connect(db_path)
    db_iid, db_env = known_in_db(db)
    stats = {'iid': 0, 'envelope': 0, 'envelope+body': 0, 'new': 0}
    to_import = []
    for iid, (m, body_html, body_text, has_body, folder_name) in best.items():
        why = is_dup(db_iid, db_env, m, body_text)
        if why:
            stats[why] += 1
        else:
            stats['new'] += 1
            to_import.append((m, body_text))
    print(f'dedup: {stats}')

    # 3. insert the new ones under LOCAL/Archives
    uid = allocate_local_uid(db, LOCAL_FOLDER, base_uid=900000)
    inserted = 0
    for m, body_text in sorted(to_import, key=lambda x: x[0].get('date_received') or ''):
        received = (m.get('date_received') or m.get('date_sent')
                    or m.get('date_created') or '')
        cur = db.execute(
            """INSERT INTO messages
               (folder, uid, message_id, from_name, from_addr, subject, body_text,
                received, flags, attach_checked, thread_key, asks_question, status,
                to_cc)
               VALUES (?,?,?,?,?,?,?,?,?,1,?,0,'archived',?)""",
            (LOCAL_FOLDER, uid, m.get('internet_message_id') or '',
             m.get('from_name') or '', m.get('from_addr') or '',
             m.get('subject') or '', body_text[:5000], received, '',
             mailutil.thread_key(m.get('subject') or ''),
             (m.get('display_to') or '')))
        if cur.rowcount != 1:
            raise RuntimeError(
                f'failed to insert LOCAL row uid={uid} (rowcount={cur.rowcount})')
        inserted += 1
        uid += 1
    db.commit()

    # 4. verify
    total = db.execute("SELECT COUNT(*) c FROM messages WHERE folder = ?",
                       (LOCAL_FOLDER,)).fetchone()['c']
    print(f'inserted: {inserted}; {LOCAL_FOLDER} now has {total} rows')

    fts = db.execute(
        "SELECT COUNT(*) c FROM msg_fts JOIN messages m ON m.id = msg_fts.rowid "
        "WHERE m.folder = ?", (LOCAL_FOLDER,)).fetchone()['c']
    print(f'FTS rows for {LOCAL_FOLDER}: {fts}')

    # validation: known threads must be retrievable
    for probe in ('example-subject', 'colleague@example.com'):
        rows = db.execute(
            "SELECT m.received, m.from_addr, m.subject FROM msg_fts "
            "JOIN messages m ON m.id = msg_fts.rowid "
            f"WHERE msg_fts MATCH ? ORDER BY m.received DESC LIMIT 3",
            ('"' + probe.replace('"', '""') + '"',)).fetchall()
        print(f'probe "{probe}": {len(rows)} hit(s)')
        for r in rows:
            print(f'   {r["received"][:19]} {r["from_addr"][:34]:34} {(r["subject"] or "")[:56]}')

    db.close()
    print('DONE')


if __name__ == '__main__':
    main()