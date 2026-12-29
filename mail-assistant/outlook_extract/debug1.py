"""Debug why large .ldb files yield 0 entries."""
import os
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import SSTable, read_varint, parse_block, snappy_decompress_fast, MAGIC

fn = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb') + '/117147.ldb'
data = open(fn, 'rb').read()
print(f'file size: {len(data)}')

footer = data[-48:]
print(f'magic ok: {footer[40:48] == MAGIC}')
mi_off, i = read_varint(footer, 0)
mi_size, i = read_varint(footer, i)
ix_off, i = read_varint(footer, i)
ix_size, i = read_varint(footer, i)
print(f'metaindex: off={mi_off} size={mi_size}')
print(f'index:     off={ix_off} size={ix_size}')
print(f'magic pos check: metaindex+size={mi_off+mi_size}, index end={ix_off+ix_size}')

# try index block both ways
idx_raw = data[ix_off:ix_off + ix_size]
print(f'\nindex raw first 16 bytes: {idx_raw[:16].hex()}')
try:
    dec = snappy_decompress_fast(idx_raw)
    print(f'snappy index decompressed: {len(dec)} bytes')
    print(f'dec first 32 bytes: {dec[:32].hex()}')
    ent = parse_block(dec)
    print(f'index entries after snappy: {len(ent)}')
    for k, v in ent[:3]:
        print(f'  k={k[:30]!r} v={v.hex()[:60]}')
except Exception as e:
    print(f'snappy index FAILED: {e}')

# metaindex
meta_raw = data[mi_off:mi_off + mi_size]
print(f'\nmetaindex raw first 16: {meta_raw[:16].hex()}')
if meta_raw[0] == 0:
    ent = parse_block(meta_raw)
    print(f'metaindex entries: {len(ent)}')
    for k, v in ent:
        print(f'  k={k!r} v={v.hex()}')

# first data block at offset 0: try snappy
print(f'\nfirst block raw first 16: {data[:16].hex()}')
try:
    dec = snappy_decompress_fast(data[:65536])
    print(f'snappy(first 64KB) decompressed: {len(dec)} bytes')
    ent = parse_block(dec)
    print(f'entries: {len(ent)}')
    for k, v in ent[:2]:
        print(f'  k={k[:40]!r}')
        print(f'  v={v[:80]!r}')
except Exception as e:
    print(f'snappy(first block) FAILED: {e}')