"""Dump Body-area bytes of small + big records; check 65533 truncation cap."""
import os
import sys, os, re, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

msgs = []
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        if b'"\x07Message' in v[:100]:
            msgs.append((fn, k, v))

# size histogram near the top
sizes = collections.Counter(len(v) for _, _, v in msgs)
top = sizes.most_common(12)
print('most common sizes:', top)
exact = sum(1 for s in sizes.elements() if s >= 65530)
print(f'records >= 65530 bytes: {exact}')
print(f'records in [65000,65533]: {sum(c for s,c in sizes.items() if 65000<=s<=65533)}')

# pick small and big
small = min(msgs, key=lambda m: len(m[2]))
big = max(msgs, key=lambda m: len(m[2]))

def dump_area(rec, marker, before, after, label):
    fn, k, v = rec
    i = v.find(marker)
    if i < 0:
        print(f'{label}: marker {marker!r} NOT FOUND')
        return
    start = max(0, i - before)
    ctx = v[start:i + after]
    print(f'=== {label}: {os.path.basename(fn)} size={len(v)}, {marker!r} at {i} ===')
    for off in range(0, len(ctx), 32):
        b = ctx[off:off+32]
        hexs = ' '.join(f'{x:02x}' for x in b)
        asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
        print(f'  {start+off:7d}  {hexs:<96}  {asc}')
    print()

dump_area(small, b'\x22\x04Body', 40, 500, 'SMALL Body area')
dump_area(big, b'\x22\x04Body', 80, 400, 'BIG Body area')
dump_area(big, b'\x04HTML', 120, 200, 'BIG HTML marker area')
dump_area(big, b'LastModifiedTime', 20, 300, 'BIG after LastModifiedTime')

# tail of small record (where does the body end?)
fn, k, v = small
print(f'=== SMALL tail (last 120 of {len(v)}) ===')
ctx = v[-120:]
for off in range(0, len(ctx), 32):
    b = ctx[off:off+32]
    hexs = ' '.join(f'{x:02x}' for x in b)
    asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
    print(f'  {len(v)-120+off:7d}  {hexs:<96}  {asc}')