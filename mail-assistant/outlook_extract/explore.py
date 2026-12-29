"""Explore extracted records: classify value types, dump samples."""
import os
import sys, os, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

stats = collections.Counter()
msg_samples = []
folder_samples = []
n = 0
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        n += 1
        if b'IPM.Note' in v and len(msg_samples) < 3:
            msg_samples.append((fn, k, v))
        elif b'IPM.Note' in v:
            stats['ipm_note'] += 1
        if b'FolderId' in v or b'DisplayName' in v:
            if len(folder_samples) < 3:
                folder_samples.append((fn, k, v))
            stats['folderish'] += 1

print(f'total entries scanned: {n}')
print(f'stats: {dict(stats)}')
print()
for fn, k, v in msg_samples[:2]:
    print('=' * 80)
    print(f'FILE: {os.path.basename(fn)}')
    print(f'KEY ({len(k)} bytes): {k[:80]!r}...')
    print(f'VALUE ({len(v)} bytes), first 1500:')
    print(repr(v[:1500]))
    print()
for fn, k, v in folder_samples[:2]:
    print('=' * 80)
    print(f'FOLDERISH FILE: {os.path.basename(fn)} KEY ({len(k)}): {k[:60]!r}')
    print(f'VALUE ({len(v)}), first 600: {v[:600]!r}')