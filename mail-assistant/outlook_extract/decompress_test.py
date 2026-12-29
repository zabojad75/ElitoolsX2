#!/usr/bin/env python3
"""Try to decompress the mangled Message records.
Test snappy from various offsets, plus zlib/lzma; validate output."""
import os, sys, zlib, lzma
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files, snappy_decompress_fast
from record_parse import parse_message

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

# collect a few failing + clean records
fails, cleans = [], []
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        m = parse_message(v)
        if m is None:
            continue
        if m.get('parent_folder_id'):
            if len(cleans) < 2:
                cleans.append((fn, k, v))
        else:
            if len(fails) < 5:
                fails.append((fn, k, v))
        if len(fails) >= 5 and len(cleans) >= 2:
            break
    if len(fails) >= 5 and len(cleans) >= 2:
        break

print('=== key prefixes ===')
for label, lst in (('clean', cleans), ('fail', fails)):
    for fn, k, v in lst[:2]:
        print(f'  {label}: key[0:12]={k.hex()[:24]} vsize={len(v)} vhead={v[:8].hex()}')

fn, k, v = fails[0]
print(f'\n=== attempting decompression on fail record size={len(v)} head={v[:16].hex()} ===')
for off in range(0, 5):
    try:
        out = snappy_decompress_fast(v[off:])
        ok = b'ParentFolderId' in out and b'ff' in out[:20]
        print(f'  snappy@{off}: OK! out_len={len(out)} hasParent={b"ParentFolderId" in out} '
              f'hasDate={b"DateTimeReceived" in out} head={out[:24].hex()}')
    except Exception as ex:
        print(f'  snappy@{off}: FAIL {ex}')
    for codec, f in (('zlib', zlib.decompress), ('lzma', lzma.decompress)):
        try:
            out = f(v[off:])
            print(f'  {codec}@{off}: OK! len={len(out)}')
        except Exception as ex:
            print(f'  {codec}@{off}: fail')

# if any snappy offset worked, parse the decompressed record
for off in range(0, 5):
    try:
        out = snappy_decompress_fast(v[off:])
        m = parse_message(out)
        print(f'\n=== parse of snappy@{off} output ===')
        if m:
            for kk, vv in m.items():
                print(f'  {kk}: {str(vv)[:90]}')
        body_ok = b'NormalizedBody' in out
        print(f'  hasNormalizedBody={body_ok}')
        break
    except Exception:
        continue