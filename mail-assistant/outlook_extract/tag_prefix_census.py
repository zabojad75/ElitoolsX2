#!/usr/bin/env python3
"""Census: for every "\x07Subject and "\x05Value occurrence, histogram the
first two bytes after the name to determine value-tag encoding."""
import os, sys, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

def census(marker, label, limit=200000):
    hist = collections.Counter()
    examples = {}
    n = 0
    for fn in iter_ldb_files(D):
        try:
            t = SSTable(fn)
        except Exception:
            continue
        for k, v in t.entries():
            i = 0
            while True:
                i = v.find(marker, i)
                if i < 0:
                    break
                p = i + len(marker)
                if p + 2 <= len(v):
                    key = (v[p], v[p + 1])
                    hist[key] += 1
                    if key not in examples:
                        examples[key] = (os.path.basename(fn), i, v[p:p + 24])
                i += len(marker)
                n += 1
                if n > limit:
                    break
            if n > limit:
                break
        if n > limit:
            break
    print(f'=== {label}: {n} occurrences ===')
    for (b1, b2), cnt in hist.most_common(15):
        fn, i, ctx = examples[(b1, b2)]
        hexs = ' '.join(f'{x:02x}' for x in ctx)
        asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in ctx)
        print(f'  {cnt:6d}  [{b1:02x} {b2:02x}]  {hexs}  |{asc}|  ({fn}@{i})')

census(b'\x22\x07Subject', 'Subject')
census(b'\x22\x05Value', 'Value')