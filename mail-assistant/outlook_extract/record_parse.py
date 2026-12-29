#!/usr/bin/env python3
"""Shared primitives for parsing Outlook IndexedDB record values.

Value encoding (verified empirically):
  field  = 0x22 varint(name_len) name_bytes
  values (immediately after name):
    0x22 varint(len) bytes        -> narrow string, cp1252 (fallback latin-1)
    0x00 0x63 varint(len) bytes   -> wide string, UTF-16LE
    0x63 varint(len) bytes        -> wide string (no prefix; defensive)
    0x6f 'o'                      -> object (fields follow)
    0x41 'A' varint(n)            -> array of n values
    0x46 'F' / 0x54 'T'           -> bool false / true
    0x49 'I' varint(n)            -> int
    0x5f '_'                      -> null
  objects close with 0x7b '{' varint(field_count)  (not needed for marker scan)

Record header: 18 bytes, then payload starting with 'o'.
"""
import os, re, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from leveldb_read import read_varint

HDR = 18  # binary header size; payload starts here

def marker(name):
    return bytes([0x22, len(name)]) + name.encode('ascii')

def find_field(v, name, start=0):
    """Index just past the field-name marker, or -1."""
    i = v.find(marker(name), start)
    return i + len(marker(name)) if i >= 0 else -1

def read_string(v, i):
    """Read a tagged string at value position i.
    Returns (text, next_i) or (None, i) if not a string."""
    if i >= len(v):
        return None, i
    b = v[i]
    if b == 0x22:
        try:
            ln, j = read_varint(v, i + 1)
        except IndexError:
            return None, i
        if j + ln > len(v) or ln > 50_000_000:
            return None, i
        raw = v[j:j + ln]
        try:
            return raw.decode('cp1252'), j + ln
        except UnicodeDecodeError:
            return raw.decode('latin-1'), j + ln
    if b == 0x00 and i + 1 < len(v) and v[i + 1] == 0x63:
        try:
            ln, j = read_varint(v, i + 2)
        except IndexError:
            return None, i
        if j + ln > len(v) or ln > 100_000_000:
            return None, i
        return v[j:j + ln].decode('utf-16-le', 'replace'), j + ln
    if b == 0x63:  # defensive: bare wide tag
        try:
            ln, j = read_varint(v, i + 1)
        except IndexError:
            return None, i
        if j + ln > len(v) or ln > 100_000_000:
            return None, i
        return v[j:j + ln].decode('utf-16-le', 'replace'), j + ln
    return None, i

def get_str(v, name, start=0):
    """Value of a simple string field, or None."""
    k = find_field(v, name, start)
    if k < 0:
        return None
    s, _ = read_string(v, k)
    return s

def get_bool(v, name, start=0):
    k = find_field(v, name, start)
    if k < 0:
        return None
    if k < len(v) and v[k] == 0x54:  # T
        return True
    if k < len(v) and v[k] == 0x46:  # F
        return False
    return None

def get_int(v, name, start=0):
    k = find_field(v, name, start)
    if k < 0 or k >= len(v):
        return None
    if v[k] == 0x49:  # 'I' integer type tag
        k += 1
    try:
        n, _ = read_varint(v, k)
        return n
    except IndexError:
        return None

def parse_message(v):
    """Extract the fields we need from a Message record payload.
    Returns dict or None if it doesn't look like a Message."""
    if b'"\x07Message' not in v[:100]:
        return None
    m = {
        'subject': get_str(v, 'Subject'),
        'item_class': get_str(v, 'ItemClass'),
        'internet_message_id': get_str(v, 'InternetMessageId'),
        'date_sent': get_str(v, 'DateTimeSent'),
        'date_received': get_str(v, 'DateTimeReceived'),
        'date_created': get_str(v, 'DateTimeCreated'),
        'has_attachments': get_bool(v, 'HasAttachments'),
        'display_to': get_str(v, 'DisplayTo'),
        'size': get_int(v, 'Size'),
        'is_read': get_bool(v, 'IsRead'),
        'flag_status': get_str(v, 'FlagStatus'),
    }
    # Sender: Sender -> Mailbox -> Name / EmailAddress
    k = find_field(v, 'Sender')
    if k >= 0:
        m['from_name'] = get_str(v, 'Name', k)
        m['from_addr'] = get_str(v, 'EmailAddress', k)
    # ParentFolderId -> Id
    k = find_field(v, 'ParentFolderId')
    if k >= 0:
        m['parent_folder_id'] = get_str(v, 'Id', k)
    # ItemId -> Id
    k = find_field(v, 'ItemId')
    if k >= 0:
        m['item_id'] = get_str(v, 'Id', k)
    # ConversationId (may be nested)
    m['conversation_id'] = get_str(v, 'ConversationId')
    return m

def parse_body(v):
    """Extract the best body text from a Message record.
    Tries NormalizedBody -> Value, then UniqueBody, then longest HTML scan.
    Returns (text, kind) where kind in {'normalized','unique','scan',None}."""
    # 1. NormalizedBody -> Value
    i = find_field(v, 'NormalizedBody')
    if i >= 0:
        j = find_field(v, 'Value', i)
        if j >= 0:
            s, nxt = read_string(v, j)
            if s:
                return s, 'normalized'
    # 2. UniqueBody
    i = find_field(v, 'UniqueBody')
    if i >= 0:
        s, _ = read_string(v, i)
        if s:
            return s, 'unique'
    # 3. heuristic: longest HTML-looking string (wide or narrow)
    best = None
    best_len = 0
    for m in re.finditer(rb'\x22', v):
        i = m.start()
        s, _ = read_string(v, i)
        if s and len(s) > best_len and ('<html' in s.lower() or '<body' in s.lower()
                                        or '<div' in s.lower() or '<p' in s.lower()):
            best, best_len = s, len(s)
    return (best, 'scan') if best else (None, None)

def html_to_text(html):
    """Crude HTML -> text for preview/validation."""
    t = re.sub(r'<style[^>]*>.*?</style>', ' ', html, flags=re.S | re.I)
    t = re.sub(r'<script[^>]*>.*?</script>', ' ', t, flags=re.S | re.I)
    t = re.sub(r'<br[^>]*>', '\n', t, flags=re.I)
    t = re.sub(r'</(p|div|tr|li|h[1-6])>', '\n', t, flags=re.I)
    t = re.sub(r'<[^>]+>', '', t)
    t = (t.replace('&nbsp;', ' ').replace('&amp;', '&')
          .replace('&lt;', '<').replace('&gt;', '>').replace('&quot;', '"')
          .replace('&#39;', "'"))
    # numeric entities: BOM/ZWSP/bullet and any remaining decimal codepoint
    t = re.sub(r'&#(?:65279|8203|8234|8235|8236);', '', t)
    t = re.sub(r'&#(\d+);', lambda m: chr(int(m.group(1))), t)
    t = re.sub(r'[ \t]+', ' ', t)
    t = re.sub(r'\n\s*\n+', '\n\n', t)
    return t.strip()