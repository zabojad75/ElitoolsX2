#!/usr/bin/env python3
"""Inspect the ~21 odd-marker records and 19 decompress failures."""
import os, sys, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files, read_varint, snappy_decompress_fast

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

def load_record(v):
    try:
        _, p = read_varint(v, 0)
    except IndexError:
        return None, 'noprefix'
    mk = v[p:p + 3]
    if mk == b'\xff\x15\xfe':
        return v[p:], 'clean'
    if mk == b'\xff\x11\x02':
        try:
            return snappy_decompress_fast(v[p + 3:]), 'compressed'
        except Exception as ex:
            return None, f'fail:{ex}'
    return None, f'marker:{mk.hex()}'

odd = []
fails = []
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        try:
            _, p = read_varint(v, 0)
        except IndexError:
            continue
        mk = v[p:p + 3]
        if mk not in (b'\xff\x15\xfe', b'\xff\x11\x02'):
            if len(odd) < 30:
                odd.append((fn, k, v, mk.hex()))
            continue
        if mk == b'\xff\x11\x02':
            try:
                snappy_decompress_fast(v[p + 3:])
            except Exception as ex:
                if len(fails) < 30:
                    fails.append((fn, k, v, str(ex)))

print(f'odd markers: {len(odd)} sampled, decompress fails: {len(fails)} sampled\n')
print('=== odd markers ===')
for fn, k, v, mk in odd[:8]:
    print(f'  {os.path.basename(fn)} marker={mk} size={len(v)} key[0:10]={k.hex()[:20]}')
    print(f'    head: {v[:48].hex()}')
    asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in v[:64])
    print(f'    asc:  {asc}')

print('\n=== decompress failures ===')
for fn, k, v, err in fails[:6]:
    print(f'  {os.path.basename(fn)} size={len(v)} err={err[:70]}')
    print(f'    head: {v[:48].hex()}')