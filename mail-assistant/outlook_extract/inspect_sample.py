"""Inspect the sample Message record: field map + BodyContent encoding."""
import re

v = open('/tmp/opencode/msg_sample.bin', 'rb').read()
print(f'record size: {len(v)}')
print(f'first 40 bytes: {v[:40].hex()}')

# locate payload start
p = v.find(b'o\x22\x0a__typename')
print(f'payload (o"\\n__typename") starts at: {p}')

# scan all field-name markers: 0x22 + len + name, from payload start
field_re = re.compile(rb'\x22([\x01-\x7f])([A-Za-z_][A-Za-z0-9_]{0,30})')
print('\n=== field markers (offset, len, name) — first 120 ===')
cnt = 0
for m in field_re.finditer(v, p):
    ln = m.group(1)[0]
    name = m.group(2)
    if len(name) == ln:
        print(f'  {m.start():7d}  {ln:3d}  {name.decode()}')
        cnt += 1
        if cnt >= 120:
            break

# find BodyContent and dump context
i = v.find(b'\x22\x0bBodyContent')
print(f'\nBodyContent field at: {i}')
if i >= 0:
    ctx = v[i:i+400]
    print('context hex+ascii:')
    for off in range(0, min(400, len(ctx)), 32):
        b = ctx[off:off+32]
        hexs = ' '.join(f'{x:02x}' for x in b)
        asc = ''.join(chr(x) if 32 <= x < 127 else '.' for x in b)
        print(f'  {i+off:7d}  {hexs:<96}  {asc}')