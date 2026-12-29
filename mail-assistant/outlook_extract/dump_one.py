"""Dump one complete IPM.Note ItemRow record to map all fields."""
import os
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

# Find the largest IPM.Note record (most likely to have full Body)
best = None
count = 0
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        if b'IPM.Note' in v:
            count += 1
            if best is None or len(v) > len(best[1]):
                best = (fn, k, v)
print(f'IPM.Note records found: {count}')
fn, k, v = best
print(f'largest: {os.path.basename(fn)} key={len(k)}B value={len(v)}B')
print()
# dump field-name occurrences in order: scan for 0x22 + short-name pattern
import re
# print the whole value in chunks with offsets, marking 0x22 positions
text = v
print(repr(text[:4000]))
print('...')
print(repr(text[-800:]))