"""Hexdump Value-marker regions in several records to pin down body framing."""
import os
import sys, os, re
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

# find specific records: 40152B, 65533B, and one small with NormalizedBody
targets = {}
for fn, k, v in msgs:
    if len(v) == 40152 and 'a' not in targets:
        targets['a'] = (fn, k, v)
    if len(v) == 65533 and 'b' not in targets:
        targets['b'] = (fn, k, v)
    if len(v) < 6000 and b'\x0eNormalizedBody' in v and 'c' not in targets:
        targets['c'] = (fn, k, v)

def dump(v, start, length, label):
    print(f'--- {label} ---')
    ctx = v[start:start + length]
    for off in range(0, len(ctx), 32):
        b = ctx[off:off + 32]
        hexs = ' '.join(f'{x:02x}' for x in b)
        asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
        print(f'  {hexs:<96}  {asc}')
    print()

for label, (fn, k, v) in targets.items():
    print(f'===== record {label}: {os.path.basename(fn)} size={len(v)} =====')
    for m in re.finditer(rb'\x22\x05Value', v):
        i = m.end()
        dump(v, i - 8, 96, f'Value@{m.start()}')
        break  # first Value only
    # also dump around NormalizedBody marker
    nb = v.find(b'\x0eNormalizedBody')
    if nb >= 0:
        dump(v, nb - 8, 128, f'NormalizedBody@{nb}')
    print()