"""Hexdump MailFolder records fully to pin down the id->displayName format."""
import os
import sys, os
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
        if b'MailFolder' in v[:400] and b'displayName' in v:
            print(f'=== MailFolder {os.path.basename(fn)} key={k.hex()} size={len(v)} ===')
            for off in range(0, len(v), 32):
                b = v[off:off + 32]
                hexs = ' '.join(f'{x:02x}' for x in b)
                asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
                print(f'{off:6d}  {hexs:<96}  {asc}')
            found += 1
            if found >= 1:
                sys.exit(0)