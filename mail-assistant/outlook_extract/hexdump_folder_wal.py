"""Hexdump: one MailFolder record (full) + first WAL entries raw."""
import os
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

def dump(v, label, start=0, length=None):
    length = length or len(v)
    print(f'--- {label} [{start}..{start+length}] ---')
    for off in range(start, min(start + length, len(v)), 32):
        b = v[off:off + 32]
        hexs = ' '.join(f'{x:02x}' for x in b)
        asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
        print(f'{off:6d}  {hexs:<96}  {asc}')
    print()

# --- one MailFolder record ---
found = 0
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        if b'MailFolder' in v[:200]:
            dump(v, f'MailFolder {os.path.basename(fn)} key={k.hex()[:40]} size={len(v)}')
            found += 1
            if found >= 2:
                break
    if found >= 2:
        break

# --- WAL entries raw ---
WAL = D + '/123356.log'
data = open(WAL, 'rb').read()
pos = 0
n = 0
while pos + 7 <= len(data) and n < 6:
    ln = int.from_bytes(data[pos + 4:pos + 6], 'little')
    typ = data[pos + 6]
    if ln == 0 and typ == 0:
        pos += 1
        continue
    payload = data[pos + 7:pos + 7 + ln]
    dump(payload, f'WAL rec#{n} type={typ} len={ln}', 0, 96)
    pos += 7 + ln
    n += 1