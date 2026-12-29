"""Census: for every `"\x05Value` marker in Message records, what tag byte
follows, and does the data look like HTML? Also full dump of small record c."""
import os
import sys, os, re, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files, read_varint

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

msgs = []
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        if b'"\x07Message' in v[:100]:
            msgs.append((fn, k, v))
print(f'{len(msgs)} Message records')

hist = collections.Counter()
examples = {}
for fn, k, v in msgs:
    for m in re.finditer(rb'\x22\x05Value', v):
        i = m.end()
        if i >= len(v):
            hist['<eof>'] += 1
            continue
        tag = v[i]
        # peek at data after tag: try varint then check first bytes
        desc = f'{tag:#04x}'
        try:
            ln, j = read_varint(v, i + 1)
            data = v[j:j + 16]
            if data[:1] == b'<' or data[:2] == b'\x3c\x00' or data[:4] == b'<di':
                desc += '+html'
            elif data[:1] == b'<' :
                desc += '+lt'
            else:
                desc += '+other'
        except Exception:
            desc += '+varint_err'
        hist[desc] += 1
        if desc not in examples:
            examples[desc] = (os.path.basename(fn), m.start(), v[i:i+24])

print('\n=== tag histogram (tag + data flavor) ===')
for d, c in hist.most_common(40):
    print(f'  {c:5d}  {d}')

print('\n=== examples ===')
for d, (fn, off, ctx) in sorted(examples.items()):
    print(f'  {d}: {fn}@{off} {ctx.hex()}')

# Full dump of the small record c (118652.ldb 4907B) to parse manually
print('\n===== FULL DUMP record 118652.ldb (4907B) =====')
for fn, k, v in msgs:
    if os.path.basename(fn) == '118652.ldb' and len(v) == 4907:
        for off in range(0, len(v), 32):
            b = v[off:off + 32]
            hexs = ' '.join(f'{x:02x}' for x in b)
            asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
            print(f'{off:6d}  {hexs:<96}  {asc}')
        break