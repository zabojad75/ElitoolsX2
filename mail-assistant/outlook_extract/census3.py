#!/usr/bin/env python3
"""Final pre-extraction census:
- per-folder counts WITHOUT cross-folder dedup (dedup only within folder)
- merge WAL puts with SSTables (newest wins)
- example Archives/Archive detail: how many have bodies, dates, iids"""
import os, sys, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files, read_varint, snappy_decompress_fast
from record_parse import parse_message, get_str, read_string, find_field, parse_body, marker

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')
MAILBOX = os.environ.get('MAILBOX', 'you@example.com')
WAL = D + '/123356.log'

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

def parse_key_id(k):
    """Extract UTF-16LE item id from an IDB key (id ends at last 0x00-odd pair)."""
    j = 5
    while j + 1 < len(k) and k[j + 1] == 0x00:
        j += 2
    return k[5:j].decode('utf-16-le', 'replace'), k[:5], k[j:]

def wal_puts():
    """Yield (key, value) from the WAL."""
    data = open(WAL, 'rb').read()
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
        if typ == 1:
            if cur is not None:
                entries.append(cur)
            cur = p
        elif typ == 2:
            if cur is not None:
                entries.append(cur)
            cur = p
        elif typ == 3:
            cur = (cur or bytearray()) + p
        elif typ == 4:
            cur = (cur or bytearray()) + p
            entries.append(bytes(cur))
            cur = None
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
                    val = e[p:p + vlen]; p += vlen
                    puts.append((key, val))
                elif t in (0, 2):
                    puts.append((key, None))
                elif t == 4:
                    dlen, p = read_varint(e, p)
                    p += dlen
                else:
                    break
        except Exception:
            pass
    return puts

def main():
    folders = {}
    # key-id -> best record (prefer one with body), per parent folder
    by_folder = collections.defaultdict(dict)  # parent -> iid/itemid -> (record, has_body)

    def ingest(v, source):
        if b'MailFolder' in v[:400] and b'displayName' in v:
            rec = load_record(v) or v
            fid = get_str(rec, 'id')
            if fid:
                m = rec.find(marker('mailboxSmtpAddress'))
                mbox = ''
                if m >= 0:
                    s, _ = read_string(rec, m + 2 + len('mailboxSmtpAddress'))
                    if s:
                        mbox = s
                folders[fid] = (get_str(rec, 'displayName') or '?',
                                get_str(rec, 'distinguishedFolderType') or '', mbox)
            return
        if b'Message' not in v[:200]:
            return
        rec = load_record(v)
        if rec is None:
            return
        msg = parse_message(rec)
        if msg is None:
            return
        pid = msg.get('parent_folder_id')
        if not pid:
            return
        key = msg.get('internet_message_id') or msg.get('item_id')
        body, kind = parse_body(rec)
        has_body = body is not None and len(body) > 0
        bucket = by_folder[pid]
        old = bucket.get(key)
        if old is None or (has_body and not old[1]):
            bucket[key] = (msg, has_body, body, kind, source)

    for fn in iter_ldb_files(D):
        try:
            t = SSTable(fn)
        except Exception:
            continue
        for k, v in t.entries():
            ingest(v, 'sst')

    wal_new = 0
    for k, v in wal_puts():
        if v is None:
            continue
        if b'Message' not in v[:200] and not (b'MailFolder' in v[:400] and b'displayName' in v):
            continue
        ingest(v, 'wal')
        wal_new += 1
    print(f'WAL message/folder puts ingested: {wal_new}')
    print(f'{len(folders)} folders\n')

    print('=== per-folder unique message counts (folder-local dedup) ===')
    rows = sorted(by_folder.items(), key=lambda kv: -len(kv[1]))
    for pid, bucket in rows:
        name, dist, mbox = folders.get(pid, ('<unknown>', '', ''))
        n = len(bucket)
        bodies = sum(1 for x in bucket.values() if x[1])
        dated = sum(1 for x in bucket.values() if x[0].get('date_received') or x[0].get('date_sent'))
        print(f'{n:5d} uniq ({bodies:5d} bodies, {dated:5d} dated) | {name[:26]:26} | dist={dist or "-":18} | {mbox[:32]}')

    # overlap between example Archives and Archive
    reg_archives = [pid for pid, f in folders.items()
                    if f[2] == MAILBOX and f[0] == 'Archives']
    reg_archive = [pid for pid, f in folders.items()
                   if f[2] == MAILBOX and f[0] == 'Archive' and f[1] == 'archive']
    if reg_archives and reg_archive:
        a = set(by_folder.get(reg_archives[0], {}))
        b = set(by_folder.get(reg_archive[0], {}))
        print(f'\nArchives={len(a)}, Archive={len(b)}, overlap={len(a & b)}, union={len(a | b)}')

if __name__ == '__main__':
    main()