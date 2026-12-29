"""Does the WAL contain the same serialization as the SSTs?
Search raw WAL for __typename / ff 15 fe / Message markers; dump context."""
import os
import sys, os, re
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

WAL = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb') + '/123356.log'
data = open(WAL, 'rb').read()
print(f'WAL size {len(data)}')

for pat, label in [(b'__typename', '__typename'), (b'\xff\x15\xfe', 'ff15fe header'),
                   (b'"\x07Message', '"Message'), (b'\x22\x0a__typename', '"__typename')]:
    idxs = [m.start() for m in re.finditer(re.escape(pat), data)]
    print(f'{label}: {len(idxs)} hits', idxs[:10])

# dump context around first __typename hit
i = data.find(b'__typename')
if i >= 0:
    print(f'\n--- context around __typename@{i} ---')
    for off in range(max(0, i - 96), min(len(data), i + 160), 32):
        b = data[off:off + 32]
        hexs = ' '.join(f'{x:02x}' for x in b)
        asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
        print(f'{off:8d}  {hexs:<96}  {asc}')

# Also: how do SST keys look exactly? dump a few raw keys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files
D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')
print('\n=== SST key samples ===')
n = 0
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        print(f'  {fn.split("/")[-1]}: key[{len(k)}]={k.hex()}')
        print(f'      key ascii-ish: {"".join(chr(int(k[j:j+2].hex(),16)) if 32 <= int(k[j:j+2].hex(),16) < 127 else "." for j in range(0, min(len(k), 60), 2))}')
        n += 1
        if n >= 8:
            break
    if n >= 8:
        break