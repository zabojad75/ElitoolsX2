"""Hexdump the framing + snappy output for the recovered records."""
import os
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files, read_varint

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

def snappy_best_effort(data):
    out = bytearray()
    n = len(data)
    pos = 0
    try:
        while pos < n:
            tag = data[pos]; pos += 1
            t = tag & 0x03
            if t == 0:
                length = tag >> 2
                if length < 60:
                    length += 1
                else:
                    extra = length - 59
                    length = int.from_bytes(data[pos:pos + extra], 'little') + 1
                    pos += extra
                out += data[pos:pos + length]; pos += length
            else:
                if t == 1:
                    length = 4 + ((tag >> 2) & 0x07)
                    offset = ((tag >> 5) << 8) | data[pos]; pos += 1
                elif t == 2:
                    length = (tag >> 2) + 1
                    offset = int.from_bytes(data[pos:pos + 2], 'little'); pos += 2
                else:
                    length = (tag >> 2) + 1
                    offset = int.from_bytes(data[pos:pos + 4], 'little'); pos += 4
                if offset <= 0 or offset > len(out):
                    return bytes(out), f'bad offset {offset} at pos {pos} out {len(out)}'
                src = len(out) - offset
                if offset >= length:
                    out += out[src:src + length]
                else:
                    chunk = bytes(out[src:])
                    reps = (length + len(chunk) - 1) // len(chunk)
                    out += (chunk * reps)[:length]
    except IndexError:
        return bytes(out), 'IndexError'
    return bytes(out), None

# find the 65356B record in 117147.ldb
target = None
for fn in iter_ldb_files(D):
    if not fn.endswith('117147.ldb'):
        continue
    t = SSTable(fn)
    for k, v in t.entries():
        if b'"\x07Message' in v[:100] and len(v) == 65356:
            target = (fn, k, v)
            break
    if target:
        break

fn, k, v = target
print(f'record: {fn} size={len(v)}')

# find where the previous script's scan landed: search for '<' followed by 'div' etc.
# Instead: scan like before and report the winning candidate with framing bytes
n = len(v)
best = None
i = 0
while i < n:
    b = v[i]
    if b in (0x22, 0x63):
        try:
            ln, j = read_varint(v, i + 1)
        except IndexError:
            i += 1; continue
        if ln == 0 or ln > 5_000_000 or j >= n:
            i += 1; continue
        data = v[j:j + ln]
        if len(data) > 100:
            dec, err = snappy_best_effort(data)
            if len(dec) > 200 and (b'<' in dec[:100]):
                cand = (len(dec), i, j, ln, dec, err)
                if best is None or cand[0] > best[0]:
                    best = cand
        i = j + max(ln, 1)
    else:
        i += 1

ulen, off, ln, dec, err = best[1], best[2], best[3], best[4], best[5]
print(f'\nframing: tag byte at {best[1]} = {v[best[1]]:#x}, varint at +1, data starts {off}, claimed len {ln}')
print(f'bytes before stream (16): {v[max(0,best[1]-16):best[1]].hex()}')
print(f'first 48 stream bytes:    {v[off:off+48].hex()}')
print(f'\nsnappy output: {len(dec)} bytes, err={err}')
print('first 160 output bytes hex:')
for o in range(0, 160, 32):
    ch = dec[o:o+32]
    hexs = ' '.join(f'{x:02x}' for x in ch)
    asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in ch)
    print(f'  {hexs:<96}  {asc}')
print('\noutput as utf-16le (first 120 chars):')
print(repr(dec[:240].decode('utf-16-le', 'replace')))
print('\noutput as utf-8 (first 120 chars):')
print(repr(dec[:120].decode('utf-8', 'replace')))