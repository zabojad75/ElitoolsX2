#!/usr/bin/env python3
"""Decompress `ff 11 02` records (snappy after [prefix varint][marker][ulen varint])
and re-run the per-folder message census."""
import os, sys, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files, read_varint, snappy_decompress_fast
from record_parse import parse_message, get_str

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

def load_record(v):
    """Return the clean record bytes for a value (handles both forms)."""
    try:
        _, p = read_varint(v, 0)  # prefix varint
    except IndexError:
        return None
    if v[p:p + 3] == b'\xff\x15\xfe':
        return v[p:]
    if v[p:p + 3] == b'\xff\x11\x02':
        # compressed: ulen varint then snappy ops
        try:
            return snappy_decompress_fast(v[p + 3:])
        except Exception:
            return None
    return None

def main():
    folders = {}
    msgs = []
    seen = set()
    marker_hist = collections.Counter()
    decompress_fail = 0

    for fn in iter_ldb_files(D):
        try:
            t = SSTable(fn)
        except Exception:
            continue
        for k, v in t.entries():
            if b'MailFolder' in v[:400] and b'displayName' in v:
                rec = load_record(v)
                if rec is None:
                    rec = v
                fid = get_str(rec, 'id')
                if fid:
                    m = rec.find(b'\x22\x12mailboxSmtpAddress\x22')
                    from record_parse import read_string
                    mbox = ''
                    if m >= 0:
                        s, _ = read_string(rec, m + 20)
                        if s:
                            mbox = s
                    folders[fid] = (get_str(rec, 'displayName') or '?',
                                    get_str(rec, 'distinguishedFolderType') or '', mbox)
                continue
            if b'Message' not in v[:200]:
                continue
            # census marker type
            try:
                _, p = read_varint(v, 0)
                marker_hist[v[p:p + 3].hex()] += 1
            except Exception:
                pass
            rec = load_record(v)
            if rec is None:
                decompress_fail += 1
                continue
            m = parse_message(rec)
            if m is None:
                continue
            iid = m.get('internet_message_id') or m.get('item_id')
            if iid and iid in seen:
                continue
            if iid:
                seen.add(iid)
            msgs.append(m)

    print(f'marker census: {dict(marker_hist)}')
    print(f'decompress failures: {decompress_fail}')
    print(f'{len(folders)} folders, {len(msgs)} unique messages\n')

    by_parent = collections.defaultdict(list)
    for m in msgs:
        by_parent[m.get('parent_folder_id')].append(m)

    rows = sorted(by_parent.items(), key=lambda kv: -len(kv[1]))
    for pid, lst in rows:
        name, dist, mbox = folders.get(pid, ('<unknown>', '', ''))
        subj = sum(1 for m in lst if m.get('subject'))
        dated = sum(1 for m in lst if m.get('date_received') or m.get('date_sent'))
        iid_ok = sum(1 for m in lst if m.get('internet_message_id'))
        print(f'{len(lst):5d} msgs (subj {subj:5d}, dated {dated:5d}, iid {iid_ok:5d}) | '
              f'{name[:26]:26} | dist={dist or "-":18} | {mbox[:35]}')

if __name__ == '__main__':
    main()