"""Test: are the 'truncated'/garbled bodies snappy-compressed?

Re-scan for HTML string candidates; for each, try literal UTF-8 decode AND
best-effort raw-snappy decompress. Keep whichever yields better HTML.
"""
import os
import sys, os, re, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files, read_varint

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

def snappy_best_effort(data):
    """Raw snappy stream (no varint prefix). Returns (bytes, error|None) with
    partial output on error."""
    out = bytearray()
    n = len(data)
    pos = 0
    try:
        while pos < n:
            tag = data[pos]
            pos += 1
            t = tag & 0x03
            if t == 0:
                length = tag >> 2
                if length < 60:
                    length += 1
                else:
                    extra = length - 59
                    length = int.from_bytes(data[pos:pos + extra], 'little') + 1
                    pos += extra
                out += data[pos:pos + length]
                pos += length
            else:
                if t == 1:
                    length = 4 + ((tag >> 2) & 0x07)
                    offset = ((tag >> 5) << 8) | data[pos]
                    pos += 1
                elif t == 2:
                    length = (tag >> 2) + 1
                    offset = int.from_bytes(data[pos:pos + 2], 'little')
                    pos += 2
                else:
                    length = (tag >> 2) + 1
                    offset = int.from_bytes(data[pos:pos + 4], 'little')
                    pos += 4
                if offset <= 0 or offset > len(out):
                    return bytes(out), f'bad offset {offset} at {pos} (out {len(out)})'
                src = len(out) - offset
                if offset >= length:
                    out += out[src:src + length]
                else:
                    chunk = bytes(out[src:])
                    reps = (length + len(chunk) - 1) // len(chunk)
                    out += (chunk * reps)[:length]
    except IndexError as e:
        return bytes(out), f'IndexError at {pos}'
    return bytes(out), None

def html_score(txt):
    low = txt.lower()
    s = 0
    for m in ('<div', '<html', '<body', '<table', '<br', '<p ', '<span', '<style'):
        if m in low:
            s += 1
    # printable ratio
    pr = sum(1 for c in txt if c.isprintable() or c in '\r\n\t') / max(1, len(txt))
    return s, pr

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

stats = collections.Counter()
results = {}  # idx -> (text, how)
for idx, (fn, k, v) in enumerate(msgs):
    best = None  # (score, pr, text, how)
    n = len(v)
    i = 0
    while i < n:
        b = v[i]
        if b in (0x22, 0x63):
            try:
                ln, j = read_varint(v, i + 1)
            except IndexError:
                i += 1
                continue
            if ln == 0 or ln > 5_000_000 or j >= n:
                i += 1
                continue
            data = v[j:j + ln]
            # literal candidate
            if b == 0x22 and data[:1] == b'<' and len(data) > 20:
                try:
                    txt = data.decode('utf-8', 'strict')
                    s, pr = html_score(txt)
                    if s >= 2:
                        cand = (s, pr, txt, 'literal')
                        if best is None or cand[:2] > best[:2]:
                            best = cand
                except UnicodeDecodeError:
                    pass
            # snappy candidate (body stream starts at j)
            if len(data) > 100:
                dec, err = snappy_best_effort(data)
                if len(dec) > 200:
                    try:
                        txt = dec.decode('utf-8', 'strict')
                        s, pr = html_score(txt)
                        if s >= 2:
                            cand = (s, pr, txt, 'snappy')
                            if best is None or cand[:2] > best[:2]:
                                best = cand
                    except UnicodeDecodeError:
                        # try utf-16le
                        try:
                            txt = dec.decode('utf-16-le', 'strict')
                            s, pr = html_score(txt)
                            if s >= 2:
                                cand = (s, pr, txt, 'snappy16')
                                if best is None or cand[:2] > best[:2]:
                                    best = cand
                        except UnicodeDecodeError:
                            pass
            i = j + max(ln, 1)
        else:
            i += 1
    if best is None:
        stats['none'] += 1
    else:
        s, pr, txt, how = best
        results[idx] = (txt, how)
        stats[how] += 1
        if how == 'literal' and pr > 0.95:
            stats['literal_clean'] += 1

print('\n=== extraction results ===')
for k2, c in stats.most_common():
    print(f'  {c:5d}  {k2}')

# sample a few snappy-recovered bodies
shown = 0
for idx, (txt, how) in results.items():
    if how in ('snappy', 'snappy16') and shown < 3:
        fn, k, v = msgs[idx]
        print(f'\n--- {how} recovery from {os.path.basename(fn)} ({len(v)}B) -> {len(txt)} chars ---')
        print(txt[:400].replace('\r', ''))
        shown += 1

# save all extracted bodies for later import
import json
os.makedirs('/tmp/opencode/olkbodies', exist_ok=True)
with open('/tmp/opencode/olkbodies/index.json', 'w') as f:
    meta = []
    for idx, (txt, how) in results.items():
        fn, k, v = msgs[idx]
        meta.append({'idx': idx, 'file': os.path.basename(fn), 'key': k.hex(),
                     'size': len(v), 'how': how, 'body_len': len(txt)})
    json.dump(meta, f)
print(f'\nsaved index of {len(results)} bodies')