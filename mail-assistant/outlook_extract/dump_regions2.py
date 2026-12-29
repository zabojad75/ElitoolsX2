"""Dump regions around Value/HTML markers in small/medium/big records."""
import os
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files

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

small = min(msgs, key=lambda m: len(m[2]))
big = max(msgs, key=lambda m: len(m[2]))
medium = min((m for m in msgs if 11000 < len(m[2]) < 13000), key=lambda m: len(m[2]))

def dump(rec, start, length, label):
    fn, k, v = rec
    ctx = v[start:start+length]
    print(f'--- {label} [{os.path.basename(fn)} {start}..{start+length}] ---')
    for off in range(0, len(ctx), 32):
        b = ctx[off:off+32]
        hexs = ' '.join(f'{x:02x}' for x in b)
        asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
        print(f'  {start+off:7d}  {hexs:<96}  {asc}')
    print()

fn, k, v = medium
iv = v.find(b'\x22\x05Value')
dump(medium, iv - 40, 400, 'MEDIUM Value area')
ih = v.find(b'\x22\x04HTML')
dump(medium, ih - 60, 300, 'MEDIUM HTML marker')
dump(medium, len(v) - 300, 300, 'MEDIUM tail')
# utf16le <html search
u_html = '<html'.encode('utf-16-le')
print(f'MEDIUM: utf16le "<html" at {v.find(u_html)}, ascii "<html" at {v.lower().find(b"<html")}')

dump(small, v.find(b'\x22\x04HTML') - 60, 300, 'SMALL HTML marker')
dump(big, 32530, 200, 'BIG after Value tag')
u_html = '<html'.encode('utf-16-le')
print(f'BIG: utf16le "<html" at {v.find(u_html) if False else big[2].find(u_html)}')
print(f'SMALL: utf16le "<html" at {small[2].find(u_html)}, ascii at {small[2].lower().find(b"<html")}')
print(f'MEDIUM: utf16le "<div" at {medium[2].find("<div".encode("utf-16-le"))}')