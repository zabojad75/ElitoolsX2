#!/usr/bin/env python3
"""Hexdump around ParentFolderId / ItemId / InternetMessageId in one Message
record to pin down the exact structure."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

found = 0
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        if b'"\x07Message' not in v[:100]:
            continue
        print(f'=== record {os.path.basename(fn)} size={len(v)} ===')
        for field in (b'ParentFolderId', b'InternetMessageId', b'ItemId',
                      b'HasAttachments', b'Subject'):
            marker = bytes([0x22, len(field)]) + field
            i = v.find(marker)
            print(f'\n--- {field.decode()} @ {i} ---')
            if i < 0:
                continue
            start = i
            for off in range(start, min(start + 160, len(v)), 32):
                b = v[off:off + 32]
                hexs = ' '.join(f'{x:02x}' for x in b)
                asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
                print(f'{off:6d}  {hexs:<96}  {asc}')
        found += 1
        if found >= 1:
            sys.exit(0)