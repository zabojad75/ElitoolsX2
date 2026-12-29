"""Compare record shapes: small vs large Message, and BodyContent-bearing records."""
import os
import sys, os, re
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

small = None
medium = None
body_rec = None
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        if b'"\x07Message' not in v[:100]:
            continue
        if b'\x22\x0bBodyContent' in v and body_rec is None:
            body_rec = (fn, k, v)
        if small is None and len(v) < 6000:
            small = (fn, k, v)
        if medium is None and 8000 < len(v) < 12000:
            medium = (fn, k, v)

def show(rec, label, nbytes=1200):
    fn, k, v = rec
    print(f'=== {label}: {os.path.basename(fn)} size={len(v)} ===')
    print(f'header: {v[:24].hex()}')
    print(repr(v[18:18+nbytes]))
    print()

if small: show(small, 'SMALL message')
if medium: show(medium, 'MEDIUM message')
if body_rec:
    fn, k, v = body_rec
    i = v.find(b'\x22\x0bBodyContent')
    print(f'=== BODYCONTENT record: {os.path.basename(fn)} size={len(v)}, BodyContent at {i} ===')
    print('header:', v[:24].hex())
    ctx = v[max(18, i-60):i+800]
    for off in range(0, len(ctx), 32):
        b = ctx[off:off+32]
        hexs = ' '.join(f'{x:02x}' for x in b)
        asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
        print(f'  {max(18,i-60)+off:7d}  {hexs:<96}  {asc}')