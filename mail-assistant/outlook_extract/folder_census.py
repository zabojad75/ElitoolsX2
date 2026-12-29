#!/usr/bin/env python3
"""Extract all MailFolder records: folder id -> name, parent, distinguished type."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files, read_varint

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

def parse_object(v, start):
    """Minimal: read id, displayName, parentFolderId, distinguishedFolderType,
    mailboxInfo.mailboxSmtpAddress from a MailFolder record payload."""
    out = {}
    i = start
    n = len(v)
    depth = 0
    # flat scan for field markers (top-level fields of the folder object)
    while i < n:
        c = v[i]
        if c == 0x22:  # " fieldname
            try:
                ln, j = read_varint(v, i + 1)
                name = v[j:j + ln].decode('utf-8', 'replace')
                if name in ('id', 'displayName', 'parentFolderId',
                            'distinguishedFolderType', 'mailboxInfo',
                            'totalCount', 'unreadCount', 'folderClass'):
                    # value follows at j+ln
                    k = j + ln
                    if k < n and v[k] == 0x22:
                        ln2, k2 = read_varint(v, k + 1)
                        out[name] = v[k2:k2 + ln2].decode('utf-8', 'replace')
                    elif k < n and v[k] == 0x6f:  # o
                        # nested object: for mailboxInfo scan its fields
                        if name == 'mailboxInfo':
                            # find mailboxSmtpAddress inside
                            m = v.find(b'\x22\x12mailboxSmtpAddress\x22', k)
                            if 0 <= m < n:
                                ln3, m3 = read_varint(v, m + 21)
                                out['mailboxSmtpAddress'] = v[m3:m3 + ln3].decode('utf-8', 'replace')
                i = j + ln
                continue
            except Exception:
                pass
        i += 1
    return out

def main():
    folders = {}
    for fn in iter_ldb_files(D):
        try:
            t = SSTable(fn)
        except Exception:
            continue
        for k, v in t.entries():
            if b'MailFolder' not in v[:300]:
                continue
            # locate payload: after ff 15 fe header + 6f + field count
            info = parse_object(v, 18)
            if 'id' in info:
                folders[info['id']] = info
    print(f'{len(folders)} unique folders\n')
    for fid, info in sorted(folders.items()):
        name = info.get('displayName', '?')
        dist = info.get('distinguishedFolderType', '')
        mbox = info.get('mailboxSmtpAddress', '?')
        tc = info.get('totalCount', '')
        print(f'{fid[:24]}... | {name[:30]:30} | dist={dist or "-":20} | mbox={mbox[:30]} | total={tc}')

if __name__ == '__main__':
    main()