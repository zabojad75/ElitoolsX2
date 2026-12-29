#!/usr/bin/env python3
"""Inspect Message records where ParentFolderId parse fails.
What do they look like? Dump head of a few + field presence census."""
import os, sys, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files
from record_parse import parse_message, get_str, find_field

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

def hexdump(v, start, length=192, label=''):
    print(f'--- {label} [{start}] ---')
    for off in range(start, min(start + length, len(v)), 32):
        b = v[off:off + 32]
        hexs = ' '.join(f'{x:02x}' for x in b)
        asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
        print(f'{off:6d}  {hexs:<96}  {asc}')

fails = []
total = 0
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        m = parse_message(v)
        if m is None:
            continue
        total += 1
        if not m.get('parent_folder_id'):
            fails.append((fn, k, v, m))
        if len(fails) >= 400:
            break
    if len(fails) >= 400:
        break

print(f'{total} parsed, {len(fails)} without parent (sampled {len(fails)})')

# field presence census among fails
names = ['ParentFolderId', 'DateTimeReceived', 'DateTimeSent', 'Subject',
         'InternetMessageId', 'ItemId', 'Sender', 'MetaData', 'NormalizedBody',
         'UniqueBody', 'ToRecipients', 'DisplayTo', 'Id']
for nm in names:
    cnt = sum(1 for (fn, k, v, m) in fails if v.find(bytes([0x22, len(nm)]) + nm.encode()) >= 0)
    print(f'  {nm:22} present in {cnt}/{len(fails)} fails')

# dump the first two failing records: head + ParentFolderId region if any
for fn, k, v, m in fails[:2]:
    print(f'\n=== fail record {os.path.basename(fn)} size={len(v)} key={k.hex()[:60]} ===')
    hexdump(v, 0, 256, 'head')
    i = v.find(b'ParentFolderId')
    if i >= 0:
        hexdump(v, i - 4, 160, 'around ParentFolderId')
    print(f'  parsed: subject={m.get("subject")!r:.80} iid={m.get("internet_message_id")!r}')