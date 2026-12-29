"""Scan the LevelDB WAL (123356.log): reassemble fragmented entries,
decode WriteBatch structure, find Message records."""
import os
import sys, os, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import read_varint

WAL = os.environ.get('OUTLOOK_SNAPSHOT', 'outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb') + '/123356.log'

data = open(WAL, 'rb').read()
print(f'WAL size: {len(data)}')

# --- parse log records: [crc32c LE 4B][length LE 2B][type 1B][payload] ---
pos = 0
records = []  # (type, payload)
type_hist = collections.Counter()
while pos + 7 <= len(data):
    ln = int.from_bytes(data[pos + 4:pos + 6], 'little')
    typ = data[pos + 6]
    if ln == 0 and typ == 0:
        pos += 1  # zero padding
        continue
    if ln > 65535 or pos + 7 + ln > len(data):
        print(f'bad record at {pos}: len={ln} type={typ}')
        break
    payload = data[pos + 7:pos + 7 + ln]
    records.append((typ, payload))
    type_hist[typ] += 1
    pos += 7 + ln
print(f'parsed {len(records)} log records; type histogram: {dict(type_hist)}')
print(f'unconsumed tail: {len(data) - pos} bytes')

# --- reassemble fragmented entries (types: 1=full,2=first,3=middle,4=last) ---
entries = []
cur = None
for typ, payload in records:
    if typ == 1:
        if cur is not None:
            entries.append(cur)
        cur = payload
    elif typ == 2:
        if cur is not None:
            entries.append(cur)
        cur = payload
    elif typ == 3:
        if cur is not None:
            cur += payload
        else:
            cur = bytearray(payload)
    elif typ == 4:
        if cur is not None:
            cur += payload
            entries.append(bytes(cur))
            cur = None
    else:
        pass  # unknown type
if cur is not None:
    entries.append(bytes(cur))
print(f'\nreassembled {len(entries)} entries')

# --- decode WriteBatch: [seq 8B LE][count 4B LE] then entries ---
# entry: [type 1B] put=1: varint klen, key, varint vlen, value | delete=2: varint klen, key
# also possibly logdata=4: varint len, data
pairs = []
decode_fail = 0
for e in entries:
    if len(e) < 12:
        decode_fail += 1
        continue
    seq = int.from_bytes(e[0:8], 'little')
    cnt = int.from_bytes(e[8:12], 'little')
    p = 12
    try:
        for _ in range(cnt):
            t = e[p]; p += 1
            if t == 1:  # put (kTypeValue)
                klen, p = read_varint(e, p)
                key = e[p:p + klen]; p += klen
                vlen, p = read_varint(e, p)
                val = e[p:p + vlen]; p += vlen
                pairs.append((seq, key, val))
            elif t == 0:  # delete (kTypeDeletion)
                klen, p = read_varint(e, p)
                key = e[p:p + klen]; p += klen
                pairs.append((seq, key, None))
            elif t == 2:  # merge (unused, skip payload)
                klen, p = read_varint(e, p)
                p += klen
                vlen, p = read_varint(e, p)
                p += vlen
                pairs.append((seq, key, None))
            elif t == 4:  # log data
                dlen, p = read_varint(e, p)
                p += dlen
            else:
                raise ValueError(f'unknown batch entry type {t} at {p-1}')
    except Exception as ex:
        decode_fail += 1
        print(f'batch decode fail: {ex} (entry {len(e)}B, seq={seq}, cnt={cnt})')

print(f'decoded {len(pairs)} batch ops, {decode_fail} failed entries')
puts = [(k, v) for (s, k, v) in pairs if v is not None]
dels = [k for (s, k, v) in pairs if v is None]
print(f'puts: {len(puts)}, deletes: {len(dels)}')

# key format sample
print('\n=== key samples (first 10 puts) ===')
for k, v in puts[:10]:
    print(f'  key={k.hex()} ({len(k)}B) val_len={len(v)} val_head={v[:40].hex()}')

# Message records in WAL
msgs = [(k, v) for k, v in puts if b'"\x07Message' in v[:100]]
print(f'\n=== {len(msgs)} Message records in WAL ===')
for k, v in msgs[:20]:
    print(f'  key={k.hex()[:60]} size={len(v)}')

# what are the non-Message values? size distribution + head bytes
print('\n=== non-Message value heads (first 15) ===')
n = 0
for k, v in puts:
    if b'"\x07Message' not in v[:100]:
        print(f'  key={k.hex()[:40]} size={len(v)} head={v[:48].hex()}')
        n += 1
        if n >= 15:
            break