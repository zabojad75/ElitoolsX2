#!/usr/bin/env python3
"""Size distribution of clean vs mangled; find the smallest mangled record
and fully dump it for codec analysis."""
import os, sys, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files
from record_parse import parse_message

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

mang, clen = [], []
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        if b'Message' not in v[:120]:
            continue
        m = parse_message(v)
        if m is None:
            continue
        (mang if not m.get('parent_folder_id') else clen).append((len(v), fn, k, v))

print(f'clean: {len(clen)}, mangled: {len(mang)}')
for label, lst in (('clean', clen), ('mangled', mang)):
    sizes = sorted(s for s, *_ in lst)
    n = len(sizes)
    print(f'{label}: min={sizes[0]} p25={sizes[n//4]} med={sizes[n//2]} p75={sizes[3*n//4]} max={sizes[-1]}')

# smallest mangled records
mang.sort()
print('\n=== 3 smallest mangled ===')
for s, fn, k, v in mang[:3]:
    print(f'\n--- {os.path.basename(fn)} size={s} key={k.hex()} ---')
    for off in range(0, min(len(v), 640), 32):
        b = v[off:off + 32]
        hexs = ' '.join(f'{x:02x}' for x in b)
        asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
        print(f'{off:6d}  {hexs:<96}  {asc}')