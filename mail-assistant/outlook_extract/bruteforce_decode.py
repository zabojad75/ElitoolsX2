#!/usr/bin/env python3
"""Brute-force decode mangled records: try snappy op-decoding from every
possible start offset, requiring full-input consumption and valid references.
Also inspect block-level compression flags of the SST files."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, iter_ldb_files, read_varint, snappy_decompress_fast
from record_parse import parse_message

D = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb')

def snappy_decode_from(data, pos):
    """Decode snappy ops from pos (no ulen prefix). Return decompressed or raise."""
    out = bytearray()
    n = len(data)
    while pos < n:
        tag = data[pos]; pos += 1
        t = tag & 3
        if t == 0:  # literal
            ln = tag >> 2
            if ln >= 60:
                extra = ln - 59  # 60->1, 61->2, 62->3, 63->4
                ln = int.from_bytes(data[pos:pos + extra], 'little')
                pos += extra
            ln += 1
            if pos + ln > n:
                raise ValueError('literal overruns input')
            out += data[pos:pos + ln]
            pos += ln
        else:
            if t == 1:
                ln = 4 + (tag >> 2)
                off = data[pos]; pos += 1
            elif t == 2:
                ln = (tag >> 2) + 1
                off = int.from_bytes(data[pos:pos + 2], 'little')
                pos += 2
            else:
                ln = (tag >> 2) + 1
                off = int.from_bytes(data[pos:pos + 4], 'little')
                pos += 4
            if off == 0 or off > len(out):
                raise ValueError(f'bad copy offset {off} > out {len(out)}')
            for _ in range(ln):
                out.append(out[-off])
    return bytes(out)

# grab a failing record
fails = []
for fn in iter_ldb_files(D):
    try:
        t = SSTable(fn)
    except Exception:
        continue
    for k, v in t.entries():
        m = parse_message(v)
        if m is not None and not m.get('parent_folder_id'):
            fails.append((fn, k, v))
        if len(fails) >= 3:
            break
    if len(fails) >= 3:
        break

fn, k, v = fails[0]
print(f'fail record: {os.path.basename(fn)} size={len(v)}')
print(f'head: {v[:40].hex()}')

hits = 0
for start in range(0, 32):
    try:
        out = snappy_decode_from(v, start)
    except Exception as ex:
        continue
    # validate
    if b'ParentFolderId' in out and b'__typename' in out:
        print(f'*** START={start}: VALID! out_len={len(out)}')
        print(f'    head: {out[:32].hex()}')
        print(f'    ascii: {"".join(chr(x) if 32<=x<127 else "." for x in out[:64])}')
        hits += 1
        if hits >= 2:
            break
    else:
        print(f'    start={start}: decoded {len(out)}B but no markers (head {out[:16].hex()})')
if not hits:
    print('no snappy start found; trying with 3-byte varint as ulen...')
    ulen, p = read_varint(v, 0)
    print(f'  varint@0 = {ulen}, ops would start at {p}')