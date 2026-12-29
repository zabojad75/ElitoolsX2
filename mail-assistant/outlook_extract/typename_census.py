"""Census of __typename values across ALL records in the snapshot.
Goal: find Folder records to map ParentFolderId -> folder name."""
import os
import sys, os, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files, read_varint

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

TYPES = ('__typename',)
census = collections.Counter()
folder_examples = {}
total = 0
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception as e:
        print(f'SKIP {os.path.basename(fn)}: {e}')
        continue
    for k, v in t.entries():
        total += 1
        # find all __typename strings:  22 0a __typename 22 <varint> <name>
        i = 0
        first = None
        while True:
            i = v.find(b'\x22\x0a__typename\x22', i)
            if i < 0:
                break
            try:
                ln, j = read_varint(v, i + 13)
                name = v[j:j + ln]
                try:
                    name = name.decode('utf-8')
                except UnicodeDecodeError:
                    name = name.hex()
                census[name] += 1
                if first is None:
                    first = name
                if 'older' in name and name not in folder_examples:
                    folder_examples[name] = (os.path.basename(fn), k, v)
            except Exception:
                pass
            i += 13

print(f'{total} records scanned')
print(f'\n=== __typename census (top 60) ===')
for name, c in census.most_common(60):
    print(f'  {c:7d}  {name}')

print(f'\n=== Folder-like examples ===')
for name, (fn, k, v) in folder_examples.items():
    print(f'\n--- {name}: {fn} key={k.hex()[:60]} size={len(v)} ---')
    print(repr(v[:600]))