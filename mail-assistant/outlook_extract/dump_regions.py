"""Dump regions of the sample record."""
v = open('/tmp/opencode/msg_sample.bin', 'rb').read()

def dump(start, length, label):
    print(f'=== {label} (offset {start}, {length}B) ===')
    ctx = v[start:start+length]
    for off in range(0, len(ctx), 32):
        b = ctx[off:off+32]
        hexs = ' '.join(f'{x:02x}' for x in b)
        asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
        print(f'  {start+off:7d}  {hexs:<96}  {asc}')
    print()

dump(560, 160, 'Subject + Sensitivity/Importance area')
dump(660, 200, 'From area')
dump(1180, 160, 'DisplayTo area')
dump(1520, 220, 'after LastModifiedTime (the big gap?)')
dump(22400, 200, 'gap end / B marker area')
dump(31500, 200, 'nested __typename area')
dump(32400, 300, 'HTML body start')
dump(63400, 300, 'body end area')