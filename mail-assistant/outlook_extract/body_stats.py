"""Full extraction stats: how many Message records have a cleanly extractable body?

Body strings are `"`+varint+UTF8 starting with '<' (HTML) or `c`+varint+UTF16LE
starting with '<'. Scan every record for such strings, keep the longest.
"""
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

def extract_html_strings(v):
    """Yield (offset, text) for every `"`+varint+HTML-ish string and `c`+varint+utf16 HTML."""
    out = []
    n = len(v)
    i = 0
    while i < n:
        b = v[i]
        if b == 0x22 or b == 0x63:  # " or c tag
            try:
                ln, j = read_varint(v, i + 1)
            except IndexError:
                i += 1
                continue
            if ln == 0 or j + ln > n + 50000:  # length sanity
                i += 1
                continue
            data = v[j:j + ln]
            truncated = j + ln > n
            if b == 0x22:
                # ASCII/UTF8: must start with '<'
                if data[:1] == b'<' and len(data) > 20:
                    try:
                        txt = data.decode('utf-8', 'strict')
                    except UnicodeDecodeError:
                        txt = data.decode('utf-8', 'replace')
                    if txt.count('<') > 3:  # looks like markup
                        out.append((i, txt, ln, truncated))
            else:
                # utf16le: must start with 3c 00
                if data[:2] == b'\x3c\x00' and len(data) > 40:
                    txt = data.decode('utf-16-le', 'replace')
                    if txt.count('<') > 3:
                        out.append((i, txt, ln, truncated))
            i = j + max(ln, 1)
        else:
            i += 1
    return out

stats = collections.Counter()
body_sizes = []
no_body_examples = []
trunc_examples = []
for idx, (fn, k, v) in enumerate(msgs):
    cands = extract_html_strings(v)
    if not cands:
        stats['no_html_string'] += 1
        if len(no_body_examples) < 5:
            no_body_examples.append((fn, k, v))
        continue
    # longest wins; prefer non-truncated
    best = max(cands, key=lambda c: (not c[3], len(c[1])))
    txt, ln, truncated = best[1], best[2], best[3]
    body_sizes.append(len(txt))
    if truncated:
        stats['truncated'] += 1
        if len(trunc_examples) < 3:
            trunc_examples.append((fn, k, ln, len(v), txt[:100]))
    else:
        stats['clean'] += 1
    # quick content check
    low = txt.lower()
    if '<html' in low or '<body' in low or '<div' in low or '<table' in low:
        stats['real_html'] += 1
    else:
        stats['html_like_but_not_html'] += 1

print(f'\n=== body extraction stats ===')
for k2, c in stats.most_common():
    print(f'  {c:5d}  {k2}')
if body_sizes:
    bs = sorted(body_sizes)
    print(f'\nbody text sizes: min={bs[0]} median={bs[len(bs)//2]} max={bs[-1]}')
    buck = collections.Counter()
    for s in bs:
        if s < 500: buck['<500'] += 1
        elif s < 2000: buck['0.5-2KB'] += 1
        elif s < 10000: buck['2-10KB'] += 1
        elif s < 50000: buck['10-50KB'] += 1
        else: buck['>50KB'] += 1
    print(f'buckets: {dict(buck)}')

for fn, k, ln, vsz, head in trunc_examples:
    print(f'\nTRUNCATED: {os.path.basename(fn)} claims {ln}B, record is {vsz}B')
    print(f'  head: {head!r}')

# what do no-body records look like? check for NormalizedBody / Preview / subject
print('\n=== no-body records: structure check ===')
for fn, k, v in no_body_examples:
    has_nb = v.find(b'\x0eNormalizedBody')
    has_prev = v.find(b'\x07Preview')
    has_subj = v.find(b'\x07Subject')
    print(f'{os.path.basename(fn)} size={len(v)}: NormalizedBody@{has_nb} Preview@{has_prev} Subject@{has_subj}')
    # find the Value markers and what follows
    for m in re.finditer(rb'\x22\x05Value', v):
        i = m.end()
        print(f'   Value@{m.start()}: next bytes {v[i:i+8].hex()}')