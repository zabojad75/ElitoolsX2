"""Pure-Python LevelDB reader for .ldb (SSTable) files.

Handles the block-based table format used by Chromium's IndexedDB leveldb:
- footer (48 bytes): metaindex handle, index handle, magic
- metaindex/index/data blocks: prefix-compressed entries + restart points
- optional snappy compression (raw format, varint uncompressed-length prefix)

No external dependencies. Used to extract Outlook web-mail cache records.
"""
import struct

MAGIC = b'\x57\xfb\x80\x8b\x24\x75\x47\xdb'


def read_varint(buf, i):
    result = 0
    shift = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, i
        shift += 7


# ---------------------------------------------------------------- snappy ----

def snappy_decompress_fast(data):
    """Decompress raw snappy (LevelDB block format), overlap-safe."""
    ulen, pos = read_varint(data, 0)
    out = bytearray()
    n = len(data)
    while pos < n:
        tag = data[pos]
        pos += 1
        t = tag & 0x03
        if t == 0:  # literal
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
                raise ValueError(f'bad snappy offset {offset} (out len {len(out)})')
            src = len(out) - offset
            if offset >= length:
                out += out[src:src + length]
            else:  # overlapping copy: extend by repeats
                chunk = bytes(out[src:])
                reps = (length + len(chunk) - 1) // len(chunk)
                out += (chunk * reps)[:length]
    return bytes(out)


# ------------------------------------------------------------- sstable ------

def parse_block(buf):
    """Parse a block-based-table block -> list[(key, value)].

    Layout: [entries][restart array: num_restarts x uint32][num_restarts: uint32]
    Entries occupy every byte before the restart array.
    """
    n = len(buf)
    if n < 8:
        return []
    num_restarts = struct.unpack_from('<I', buf, n - 4)[0]
    if 4 * (num_restarts + 1) > n:
        raise ValueError(f'implausible num_restarts {num_restarts} for block size {n}')
    end_of_entries = n - 4 - 4 * num_restarts
    entries = []
    i = 0
    prev_key = b''
    while i < end_of_entries:
        shared, i = read_varint(buf, i)
        non_shared, i = read_varint(buf, i)
        vlen, i = read_varint(buf, i)
        key = prev_key[:shared] + buf[i:i + non_shared]
        i += non_shared
        value = buf[i:i + vlen]
        i += vlen
        prev_key = key
        entries.append((key, value))
    return entries


class SSTable:
    def __init__(self, path):
        with open(path, 'rb') as f:
            self.data = f.read()
        self.path = path
        footer = self.data[-48:]
        if footer[40:48] != MAGIC:
            raise ValueError(f'{path}: not a leveldb SSTable (bad magic)')
        mi_off, i = read_varint(footer, 0)
        mi_size, i = read_varint(footer, i)
        ix_off, i = read_varint(footer, i)
        ix_size, i = read_varint(footer, i)
        self.mi_off, self.mi_size = mi_off, mi_size
        self.ix_off, self.ix_size = ix_off, ix_size

    def _read_block(self, off, size):
        buf = self.data[off:off + size]
        # The first entry of any block-based-table block always has
        # shared-key length 0, so an UNCOMPRESSED block starts with 0x00.
        # A snappy block starts with the varint uncompressed length (> 0 for
        # non-empty blocks), so its first byte is never 0x00.
        if size == 0:
            return []
        if buf[0] == 0x00:
            return parse_block(buf)
        try:
            dec = snappy_decompress_fast(buf)
            return parse_block(dec)
        except (ValueError, IndexError, struct.error) as e:
            raise ValueError(f'block decompress/parse failed at {off}+{size}: {e}')

    def entries(self):
        """Yield (key, value) for every entry in every data block, in order."""
        idx = self._read_block(self.ix_off, self.ix_size)
        for ik, iv in idx:
            # index value = BlockHandle: varint offset, varint size
            off, j = read_varint(iv, 0)
            size, j = read_varint(iv, j)
            for k, v in self._read_block(off, size):
                yield k, v

    def metaindex(self):
        return self._read_block(self.mi_off, self.mi_size)


def iter_ldb_files(directory):
    import glob, os
    for fn in sorted(glob.glob(os.path.join(directory, '*.ldb'))):
        yield fn


if __name__ == '__main__':
    import sys
    d = sys.argv[1] if len(sys.argv) > 1 else '.'
    total = 0
    for fn in iter_ldb_files(d):
        try:
            t = SSTable(fn)
            n = 0
            sample = None
            for k, v in t.entries():
                n += 1
                if sample is None and b'IPM.Note' in v:
                    sample = (k[:60], v[:120])
            total += n
            print(f'{fn}: {n} entries')
            if sample:
                print(f'   sample key:   {sample[0]!r}')
                print(f'   sample value: {sample[1]!r}')
        except Exception as e:
            print(f'{fn}: ERROR {e}')
    print(f'TOTAL entries: {total}')