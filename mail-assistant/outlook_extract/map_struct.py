"""Map remaining structures: From region, To/CC region, Value encodings, tail."""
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

# pick 3 records: one with NormalizedBody, one without
recs = []
for m in msgs:
    if b'\x0eNormalizedBody' in m[2] and len(recs) < 2:
        recs.append(m)
    elif b'\x0eNormalizedBody' not in m[2] and len(recs) < 4:
        recs.append(m)
    if len(recs) >= 4:
        break

for fn, k, v in recs:
    print(f'\n########## {os.path.basename(fn)} size={len(v)} NormalizedBody@{v.find(b"\x0eNormalizedBody")} ##########')
    # (a) payload start (From structure)
    print('--- payload start (18..400) ---')
    print(repr(v[18:400]))
    # (b) all Value markers + next 8 bytes
    print('--- Value markers ---')
    for m in re.finditer(rb'\x22\x05Value', v):
        i = m.end()
        print(f'  @{m.start()}: {v[i:i+8].hex()}')
    # (c) To/CC/sender markers
    for marker in (b'\x22\x02to', b'\x22\x02cc', b'\x22\x06sender', b'\x22\x04from',
                   b'\x22\x02To', b'\x22\x02Cc', b'\x22\x04From', b'\x22\x07DisplayTo',
                   b'\x22\x0eNormalizedBody', b'\x22\x07Preview', b'\x0eparentFolderId'):
        idxs = [m.start() for m in re.finditer(re.escape(marker), v)]
        if idxs:
            print(f'  marker {marker!r}: {idxs[:8]}')
    # (d) tail 400 bytes
    print('--- tail 400 ---')
    print(repr(v[-400:]))