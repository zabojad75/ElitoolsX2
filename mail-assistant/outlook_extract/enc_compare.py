#!/usr/bin/env python3
"""Compare value encodings: Subject (non-ASCII), Sensitivity (ASCII),
Sender.Name, NormalizedBody->Value. Find the exact byte pattern."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

def dump_region(v, i, n=48, label=''):
    if i < 0:
        print(f'  {label}: NOT FOUND')
        return
    print(f'  {label} @ {i}:')
    for off in range(i, min(i + n, len(v)), 32):
        b = v[off:off + 32]
        hexs = ' '.join(f'{x:02x}' for x in b)
        asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
        print(f'    {off:6d}  {hexs:<96}  {asc}')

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
        # all Subject occurrences
        i = 0
        n = 0
        while n < 3:
            i = v.find(b'\x22\x07Subject', i)
            if i < 0:
                break
            dump_region(v, i + 9, 48, 'Subject+9')
            i += 9
            n += 1
        # Sender.Name
        i = v.find(b'\x22\x06Sender')
        if i >= 0:
            dump_region(v, i, 128, 'Sender')
        # NormalizedBody -> Value
        i = v.find(b'\x22\x0eNormalizedBody')
        if i >= 0:
            dump_region(v, i, 128, 'NormalizedBody')
            j = v.find(b'\x22\x05Value', i)
            if j >= 0:
                dump_region(v, j, 64, 'Value')
        # a couple more string fields: DisplayTo, DateTimeReceived
        for nm in (b'DisplayTo', b'DateTimeReceived', b'ConversationId', b'ItemClass'):
            i = v.find(bytes([0x22, len(nm)]) + nm)
            if i >= 0:
                dump_region(v, i + len(nm) + 2, 48, nm.decode() + '+after')
        found += 1
        if found >= 2:
            sys.exit(0)