#!/usr/bin/env python3
"""Count Message records per ParentFolderId, join with folder names."""
import os, sys, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files
from record_parse import parse_message, get_str, find_field

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

def main():
    folders = {}      # id -> (name, dist, mbox)
    msgs = []         # parsed dicts
    seen = set()

    for fn in iter_ldb_files(D):
        try:
            t = SSTable(fn)
        except Exception:
            continue
        for k, v in t.entries():
            if b'MailFolder' in v[:300]:
                fid = get_str(v, 'id')
                if fid:
                    name = get_str(v, 'displayName') or '?'
                    dist = get_str(v, 'distinguishedFolderType') or ''
                    m = v.find(b'\x22\x12mailboxSmtpAddress\x22')
                    mbox = ''
                    if m >= 0:
                        # value right after marker
                        from record_parse import read_string
                        s, _ = read_string(v, m + 20)
                        if s:
                            mbox = s
                    folders[fid] = (name, dist, mbox)
                continue

            m = parse_message(v)
            if m is None:
                continue
            iid = m.get('internet_message_id') or m.get('item_id')
            if iid and iid in seen:
                continue
            if iid:
                seen.add(iid)
            msgs.append(m)

    print(f'{len(folders)} folders, {len(msgs)} unique messages\n')
    by_parent = collections.defaultdict(list)
    for m in msgs:
        by_parent[m.get('parent_folder_id')].append(m)

    print('=== messages per folder ===')
    rows = sorted(by_parent.items(), key=lambda kv: -len(kv[1]))
    for pid, lst in rows:
        name, dist, mbox = folders.get(pid, ('<unknown>', '', ''))
        bodies = sum(1 for m in lst if m.get('subject') is not None or True)
        subj = sum(1 for m in lst if m.get('subject'))
        dates = sum(1 for m in lst if m.get('date_received') or m.get('date_sent'))
        print(f'{len(lst):5d} msgs (subj {subj:5d}, dated {dates:5d}) | {name[:28]:28} | dist={dist or "-":20} | {mbox[:35]}')
        if len(lst) > 0:
            print(f'         id={pid}')

if __name__ == '__main__':
    main()