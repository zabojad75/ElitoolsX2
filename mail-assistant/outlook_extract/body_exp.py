"""Body encoding experiments: is the body compressed, clean UTF-16LE, or absent?"""
import os
import sys, os, re, zlib, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files, snappy_decompress_fast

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

# 1) HTML-marker prevalence across all records
markers = [b'<html', b'<!DOCTYPE', b'<body', b'<div', b'<style', b'<table', b'<p ']
mc = collections.Counter()
for fn, k, v in msgs:
    for m in markers:
        if m.lower() in v.lower():
            mc[m] += 1
print('\nHTML markers present (any position):')
for m in markers:
    print(f'  {mc[m]:5d}  {m!r}')

# 2) pick records of different sizes
small = min(msgs, key=lambda m: len(m[2]))
big = max(msgs, key=lambda m: len(m[2]))
medium = min((m for m in msgs if 11000 < len(m[2]) < 13000), key=lambda m: len(m[2]), default=None)

def analyze(rec, label):
    fn, k, v = rec
    print(f'\n===== {label}: {os.path.basename(fn)} size={len(v)} =====')
    # does it contain the Value/HTML body structure?
    iv = v.find(b'\x22\x05Value')
    ih = v.find(b'\x22\x04HTML')
    print(f'  "HTML" marker at {ih},  "Value" marker at {iv}')
    if iv < 0:
        # no body structure; check for clean utf16 runs
        # find longest printable-utf16 run
        best = (0, 0)
        i = 0
        n = len(v)
        while i < n - 1:
            if v[i+1] == 0 and 32 <= v[i] < 127:
                j = i
                run = 0
                while j < n - 1 and v[j+1] == 0 and 32 <= v[j] < 127:
                    run += 1
                    j += 2
                if run > best[0]:
                    best = (run, i)
                i = j + 2 if j > i else i + 2
            else:
                i += 1
        print(f'  longest printable UTF-16LE run: {best[0]*2} chars at {best[1]}')
        if best[0] > 20:
            s = v[best[1]:best[1] + best[0]*2].decode('utf-16-le', 'replace')
            print(f'  run text: {s[:200]!r}')
        return
    # body region after Value tag
    for skip in range(0, 12):
        region = v[iv + 7 + skip:]
        if not region:
            continue
        results = []
        # a) raw utf-16le
        try:
            dec = region.decode('utf-16-le', 'strict')
            pr = sum(1 for c in dec if c.isprintable() or c in '\r\n\t') / max(1, len(dec))
            results.append(f'utf16le-strict: OK printable={pr:.2%} head={dec[:80]!r}')
        except Exception as e:
            results.append(f'utf16le-strict: FAIL {e}')
        # b) utf-8
        try:
            dec = region.decode('utf-8', 'strict')
            pr = sum(1 for c in dec if c.isprintable() or c in '\r\n\t') / max(1, len(dec))
            results.append(f'utf8-strict:    OK printable={pr:.2%} head={dec[:80]!r}')
        except Exception as e:
            results.append(f'utf8-strict:    FAIL {str(e)[:60]}')
        # c) zlib
        for wb in (-15, 15, 31, 47):
            try:
                dec = zlib.decompress(region, wb)
                results.append(f'zlib(wbits={wb}): OK {len(dec)}B head={dec[:60]!r}')
            except Exception:
                pass
        # d) snappy
        try:
            dec = snappy_decompress_fast(region)
            results.append(f'snappy: OK {len(dec)}B head={dec[:60]!r}')
        except Exception as e:
            results.append(f'snappy: FAIL {str(e)[:60]}')
        print(f'  --- skip={skip} (bytes before: {v[iv+7:iv+7+skip].hex()}) ---')
        for r in results:
            print(f'    {r}')

analyze(small, 'SMALL')
if medium: analyze(medium, 'MEDIUM')
analyze(big, 'BIG')