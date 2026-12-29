"""Dump complete Message-type records; hunt for the body field."""
import os
import sys, os, re, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

msgs = []
seen_keys = set()
dup = 0
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        if k in seen_keys:
            dup += 1
            continue
        seen_keys.add(k)
        if b'"\x07Message' in v[:100]:
            msgs.append((fn, k, v))

print(f'unique keys: {len(seen_keys)}, duplicate entries skipped: {dup}')
print(f'Message records: {len(msgs)}')
sizes = sorted(len(v) for _, _, v in msgs)
print(f'size distribution: min={sizes[0]} median={sizes[len(sizes)//2]} max={sizes[-1]}')
# bucket sizes
buck = collections.Counter()
for s in sizes:
    if s < 1000: buck['<1KB'] += 1
    elif s < 5000: buck['1-5KB'] += 1
    elif s < 20000: buck['5-20KB'] += 1
    elif s < 100000: buck['20-100KB'] += 1
    else: buck['>100KB'] += 1
print(f'size buckets: {dict(buck)}')

# dump the largest message record fully to a file for inspection
biggest = max(msgs, key=lambda m: len(m[2]))
fn, k, v = biggest
print(f'\nlargest Message: {os.path.basename(fn)} key={k.hex()[:60]}... value={len(v)}B')
out = '/tmp/opencode/msg_sample.bin'
os.makedirs('/tmp/opencode', exist_ok=True)
with open(out, 'wb') as f:
    f.write(v)
print(f'saved to {out}')

# Also: scan ALL message records for field-name-like tokens to build schema
field_re = re.compile(rb'\x22([\x01-\x7f])([A-Za-z_][A-Za-z0-9_]{0,30})')
fields = collections.Counter()
for fn2, k2, v2 in msgs:
    for m in field_re.finditer(v2[:4000]):
        ln = m.group(1)[0]
        name = m.group(2)
        if len(name) == ln:
            fields[name] += 1
print('\n=== field names seen in Message records (top 60) ===')
for name, c in fields.most_common(60):
    print(f'  {c:5d}  {name!r}')