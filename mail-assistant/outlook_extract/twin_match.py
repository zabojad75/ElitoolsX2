#!/usr/bin/env python3
"""Keys are clean even for mangled records. Extract ItemId from keys,
find clean/mangled twin pairs for a known-plaintext attack on the codec."""
import os, sys, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files
from record_parse import parse_message

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

def parse_key(k):
    """key = [5B prefix][UTF-16LE base64 id][suffix]. Return (prefix, id, suffix)."""
    if len(k) < 7:
        return None, None, None
    prefix = k[:5]
    # find the UTF-16LE region: starts at 5, ends where '==' UTF-16LE appears
    # ids end with '=' (0x3d) 0x00 '3d' 0x00 or similar
    i = 5
    # scan for the last non-zero even-aligned pair
    # simpler: UTF-16LE means every odd byte is 0x00 for ASCII
    j = 5
    while j + 1 < len(k) and k[j + 1] == 0x00:
        j += 2
    # handle possible trailing '==' without 00 pairs after
    ident = k[5:j].decode('utf-16-le', 'replace')
    suffix = k[j:]
    return prefix, ident, suffix

records = []  # (prefix, id, suffix, mangled, fn, value)
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        if b'"\x07Message' not in v[:200] and b'Message' not in v[:200]:
            # cheap prefilter: message records have __typename Message near start
            if b'__typename' not in v[:60] or b'Message' not in v[:80]:
                continue
        m = parse_message(v)
        if m is None:
            continue
        prefix, ident, suffix = parse_key(k)
        mangled = not m.get('parent_folder_id')
        records.append((prefix, ident, suffix, mangled, fn, v))

print(f'total message-shaped records: {len(records)}')
clean = {r[1]: r for r in records if not r[3] and r[1]}
twins = [r for r in records if r[3] and r[1] in clean]
print(f'clean: {len(clean)}, mangled: {sum(1 for r in records if r[3])}')
print(f'mangled records with a clean twin (same key id): {len(twins)}')

# key prefix census
pref = collections.Counter((r[0].hex(), r[3]) for r in records)
print('\nkey prefix x mangled:')
for (p, mg), c in pref.most_common(10):
    print(f'  {p} mangled={mg}: {c}')

# suffix structure examples
print('\nsuffix examples:')
seen_sfx = set()
for r in records[:20000]:
    sfx = r[2].hex()
    if sfx not in seen_sfx and len(seen_sfx) < 8:
        seen_sfx.add(sfx)
        print(f'  prefix={r[0].hex()} id={r[1][:24]}... suffix={sfx} mangled={r[3]}')

# dump a twin pair for the plaintext attack
if twins:
    r = twins[0]
    c = clean[r[1]]
    print(f'\n=== TWIN PAIR id={r[1][:40]}... ===')
    print(f'mangled: {os.path.basename(r[4])} size={len(r[5])} key={r[0].hex()} sfx={r[2].hex()}')
    print(f'clean:   {os.path.basename(c[5][0]) if False else os.path.basename(c[4])} size={len(c[5])}')
    print(f'mangled head: {r[5][:64].hex()}')
    print(f'clean head:   {c[5][:64].hex()}')