"""Classify all records: typename counts, IPM.Note locations, Body field hunt."""
import os
import sys, os, collections, re
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

typename_re = re.compile(rb'"\n__typename"(.{1,40}?)["\x00]')

per_file = {}
tn_counts = collections.Counter()
ipmnote_files = collections.Counter()
body_hits = collections.Counter()
total = 0
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception as e:
        per_file[os.path.basename(fn)] = f'ERROR {e}'
        continue
    n = 0
    has_ipm = 0
    for k, v in t.entries():
        n += 1
        total += 1
        m = typename_re.search(v[:200])
        if m:
            tn_counts[m.group(1)[:30]] += 1
        if b'IPM.Note' in v:
            has_ipm += 1
            ipmnote_files[os.path.basename(fn)] += 1
        for field in (rb'\x22\x0aUniqueBody', rb'\x22\x0bBodyContent',
                      rb'\x22\x04Body', rb'\x22\x0eUniqueBodyContent',
                      rb'\x04Body"'):
            if field in v:
                body_hits[field.decode('latin1')] += 1
    per_file[os.path.basename(fn)] = n
    if has_ipm:
        print(f'{os.path.basename(fn)}: {n} entries, {has_ipm} with IPM.Note')

print(f'\nTOTAL: {total}')
print('\n=== typename distribution ===')
for tn, c in tn_counts.most_common(30):
    print(f'  {c:8d}  {tn!r}')
print('\n=== body field hits ===')
for f, c in body_hits.most_common():
    print(f'  {c:8d}  {f}')
print('\n=== zero-entry files ===')
for fn, n in sorted(per_file.items()):
    if n == 0 or isinstance(n, str):
        sz = os.path.getsize(os.path.join(D, fn))
        print(f'  {fn}: {n} (size {sz})')