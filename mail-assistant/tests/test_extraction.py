#!/usr/bin/env python3
"""Synthetic offline tests for Outlook extraction safety fixes.

Run with: PYTHONDONTWRITEBYTECODE=1 python3 tests/test_extraction.py
No real Outlook snapshot, archive backup, or mailstore DB is accessed.
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXTRACT = os.path.join(ROOT, 'outlook_extract')
if EXTRACT not in sys.path:
    sys.path.insert(0, EXTRACT)

import cleanup_tz_dups
import extract_archive
import record_parse


def enc_varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def wal_phys(payload, typ, crc=b'\x00\x00\x00\x00'):
    return crc + len(payload).to_bytes(2, 'little') + bytes([typ]) + payload


def write_batch(puts, count=None):
    body = bytearray()
    for key, value in puts:
        body.append(1)  # put
        body += enc_varint(len(key)) + key
        body += enc_varint(len(value)) + value
    cnt = len(puts) if count is None else count
    return b'\x00' * 8 + cnt.to_bytes(4, 'little') + bytes(body)


class WalDecodeTests(unittest.TestCase):
    def test_single_full_record_and_puts(self):
        batch = write_batch([(b'k1', b'v1')])
        data = wal_phys(batch, 1)
        self.assertEqual(extract_archive.decode_wal_entries(data), [batch])
        self.assertEqual(extract_archive.wal_puts_from_data(data),
                         [(b'k1', b'v1')])

    def test_ending_full_records_not_dropped(self):
        b1 = write_batch([(b'k1', b'v1')])
        b2 = write_batch([(b'k2', b'v2')])
        data = wal_phys(b1, 1) + wal_phys(b2, 1)
        self.assertEqual(extract_archive.decode_wal_entries(data), [b1, b2])
        self.assertEqual(extract_archive.wal_puts_from_data(data),
                         [(b'k1', b'v1'), (b'k2', b'v2')])

    def test_fragmented_first_middle_last(self):
        batch = write_batch([(b'key', b'value')])
        a = len(batch) // 3
        data = (wal_phys(batch[:a], 2)
                + wal_phys(batch[a:2 * a], 3)
                + wal_phys(batch[2 * a:], 4))
        self.assertEqual(extract_archive.decode_wal_entries(data), [batch])
        self.assertEqual(extract_archive.wal_puts_from_data(data),
                         [(b'key', b'value')])

    def test_mixed_full_and_fragmented_records(self):
        full1 = write_batch([(b'a', b'1')])
        frag = write_batch([(b'b', b'2')])
        full2 = write_batch([(b'c', b'3')])
        cut = len(frag) // 2
        data = (wal_phys(full1, 1)
                + wal_phys(frag[:cut], 2)
                + wal_phys(frag[cut:], 4)
                + wal_phys(full2, 1))
        self.assertEqual(
            extract_archive.wal_puts_from_data(data),
            [(b'a', b'1'), (b'b', b'2'), (b'c', b'3')])

    def test_incomplete_trailing_fragment_is_dropped(self):
        batch = write_batch([(b'k', b'v')])
        data = wal_phys(batch, 2)
        self.assertEqual(extract_archive.decode_wal_entries(data), [])
        # Truncated physical record is also ignored without crashing.
        trunc = wal_phys(batch, 1)[:-1]
        self.assertEqual(extract_archive.decode_wal_entries(trunc), [])

    def test_trailing_garbage_after_full_keeps_valid_record(self):
        batch = write_batch([(b'k', b'v')])
        data = wal_phys(batch, 1) + b'\x00\x00\x00\x00\x05\x00\x01xx'
        self.assertEqual(extract_archive.decode_wal_entries(data), [batch])


class BackupTests(unittest.TestCase):
    def test_atomic_write_and_replace(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'backup.jsonl')
            n = extract_archive.write_backup_safely(
                path, [{'subject': 'one', 'body_text': 'a'}])
            self.assertEqual(n, 1)
            with open(path, encoding='utf-8') as fh:
                lines = [json.loads(line) for line in fh]
            self.assertEqual(lines, [{'subject': 'one', 'body_text': 'a'}])
            self.assertEqual(
                [f for f in os.listdir(d) if f.endswith('.tmp')], [])

    def test_empty_extraction_preserves_prior_backup_by_default(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'backup.jsonl')
            original = '{"subject": "keep"}\n'
            with open(path, 'w', encoding='utf-8') as fh:
                fh.write(original)
            with self.assertRaises(RuntimeError):
                extract_archive.write_backup_safely(path, [])
            with open(path, encoding='utf-8') as fh:
                self.assertEqual(fh.read(), original)
            self.assertEqual(
                [f for f in os.listdir(d) if f.endswith('.tmp')], [])

    def test_empty_override_replaces_backup_explicitly(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'backup.jsonl')
            with open(path, 'w', encoding='utf-8') as fh:
                fh.write('{"old": true}\n')
            n = extract_archive.write_backup_safely(
                path, [], allow_empty_replace=True)
            self.assertEqual(n, 0)
            with open(path, encoding='utf-8') as fh:
                self.assertEqual(fh.read(), '')

    def test_failed_serialization_preserves_prior_backup(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'backup.jsonl')
            original = '{"subject": "old"}\n'
            with open(path, 'w', encoding='utf-8') as fh:
                fh.write(original)
            with self.assertRaises(TypeError):
                extract_archive.write_backup_safely(
                    path, [{'bad': object()}])
            with open(path, encoding='utf-8') as fh:
                self.assertEqual(fh.read(), original)
            self.assertEqual(
                [f for f in os.listdir(d) if f.endswith('.tmp')], [])

    def test_failed_generator_preserves_prior_backup(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'backup.jsonl')
            original = '{"subject": "old"}\n'
            with open(path, 'w', encoding='utf-8') as fh:
                fh.write(original)

            def broken():
                yield {'subject': 'partial'}
                raise ValueError('synthetic extraction failure')

            with self.assertRaises(ValueError):
                extract_archive.write_backup_safely(path, broken())
            with open(path, encoding='utf-8') as fh:
                self.assertEqual(fh.read(), original)

    def test_empty_extraction_without_existing_backup_allowed(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'new-backup.jsonl')
            self.assertEqual(
                extract_archive.write_backup_safely(path, []), 0)
            with open(path, encoding='utf-8') as fh:
                self.assertEqual(fh.read(), '')


class DupFallbackTests(unittest.TestCase):
    def _m(self, **kw):
        m = {'internet_message_id': '', 'subject': 'Subj',
             'from_addr': 'A@Example.com', 'date_received': None,
             'date_sent': None}
        m.update(kw)
        return m

    def test_exact_iid_always_dedups(self):
        self.assertEqual(
            extract_archive.is_dup({'iid-1'}, {}, self._m(
                internet_message_id='iid-1'), ''), 'iid')

    def test_missing_cache_date_not_envelope_dup(self):
        env = {('Subj', 'a@example.com'): [
            (extract_archive.pdate('2026-01-01T10:00:00+00:00'), 'hi')]}
        self.assertIsNone(extract_archive.is_dup(
            set(), env, self._m(), 'hi'))

    def test_missing_db_date_not_envelope_dup(self):
        env = {('Subj', 'a@example.com'): [(None, 'hi')]}
        self.assertIsNone(extract_archive.is_dup(
            set(), env,
            self._m(date_received='2026-01-01T10:00:00+00:00'), 'hi'))

    def test_short_body_requires_exact_match(self):
        env = {('Subj', 'a@example.com'): [
            (extract_archive.pdate('2026-01-01T10:00:00+00:00'), 'short')]}
        m = self._m(date_received='2026-01-01T10:01:00+00:00')
        self.assertEqual(extract_archive.is_dup(set(), env, m, 'short'),
                         'envelope')
        self.assertIsNone(extract_archive.is_dup(set(), env, m, 'other'))

    def test_long_body_similarity_and_date_window(self):
        body = 'the quick brown fox jumps over the lazy dog'
        env = {('Subj', 'a@example.com'): [
            (extract_archive.pdate('2026-01-01T10:00:00+00:00'), body)]}
        m_ok = self._m(date_received='2026-01-01T12:04:00+02:00')
        self.assertEqual(extract_archive.is_dup(set(), env, m_ok, body),
                         'envelope+body')
        self.assertIsNone(extract_archive.is_dup(
            set(), env, m_ok, 'completely different body text here'))
        m_old = self._m(date_received='2026-01-01T12:06:00+02:00')
        self.assertIsNone(extract_archive.is_dup(set(), env, m_old, body))

    def test_invalid_date_not_envelope_dup(self):
        env = {('Subj', 'a@example.com'): [
            (extract_archive.pdate('2026-01-01T10:00:00+00:00'), 'hi')]}
        self.assertIsNone(extract_archive.is_dup(
            set(), env, self._m(date_received='not-a-date'), 'hi'))


class UidAllocationTests(unittest.TestCase):
    def test_next_uid_from_max_not_count(self):
        self.assertEqual(extract_archive.next_local_uid([]), 900000)
        self.assertEqual(
            extract_archive.next_local_uid([900000, 900001]), 900002)
        # Gap after deletion: COUNT=2 would reuse 900002 or collide.
        self.assertEqual(
            extract_archive.next_local_uid([900000, 900003]), 900004)
        self.assertEqual(extract_archive.next_local_uid([None, 5]), 900000)

    def test_allocate_local_uid_queries_only_local_folder(self):
        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, "
                   "folder TEXT, uid INTEGER, UNIQUE(folder, uid))")
        db.executemany(
            "INSERT INTO messages (folder, uid) VALUES (?, ?)",
            [('INBOX', 999999), ('LOCAL/Archives', 900000),
             ('LOCAL/Archives', 900005)])
        self.assertEqual(
            extract_archive.allocate_local_uid(db, 'LOCAL/Archives'),
            900006)
        # Repeated allocation + insert must never collide.
        uid = extract_archive.allocate_local_uid(db, 'LOCAL/Archives')
        db.execute(
            "INSERT INTO messages (folder, uid) VALUES (?, ?)",
            ('LOCAL/Archives', uid))
        self.assertEqual(
            extract_archive.allocate_local_uid(db, 'LOCAL/Archives'),
            900007)
        db.close()


def row(id, message_id='', subject='Subj', from_addr='a@example.com',
        received=None, body_text=''):
    return {'id': id, 'message_id': message_id, 'subject': subject,
            'from_addr': from_addr, 'received': received,
            'body_text': body_text}


class CleanupSafetyTests(unittest.TestCase):
    def test_iid_delete_only_when_survivor_body_at_least_as_complete(self):
        local = row(1, message_id='mid', body_text='rich local body')
        shorter = row(2, message_id='mid', body_text='short')
        self.assertEqual(
            cleanup_tz_dups.plan_cleanup([local], [shorter]), [])
        richer = row(3, message_id='mid',
                     body_text='much richer surviving body text')
        self.assertEqual(
            cleanup_tz_dups.plan_cleanup([local], [richer]),
            [(1, 'iid')])

    def test_iid_never_deletes_richer_local_body(self):
        local = row(1, message_id='mid', body_text='the full body')
        empty = row(2, message_id='mid', body_text='')
        self.assertEqual(
            cleanup_tz_dups.plan_cleanup([local], [empty]), [])

    def test_envelope_requires_valid_dates_on_both_sides(self):
        body = 'the quick brown fox jumps over the lazy dog'
        local_no_date = row(1, received=None, body_text=body)
        survivor = row(2, received='2026-01-01T10:00:00+00:00',
                       body_text=body)
        self.assertEqual(
            cleanup_tz_dups.plan_cleanup([local_no_date], [survivor]), [])
        local_dated = row(1, received='2026-01-01T10:00:00+00:00',
                          body_text=body)
        survivor_no_date = row(2, received=None, body_text=body)
        self.assertEqual(
            cleanup_tz_dups.plan_cleanup([local_dated], [survivor_no_date]),
            [])

    def test_envelope_delete_requires_survivor_as_complete(self):
        body = 'the quick brown fox jumps over the lazy dog'
        local = row(1, received='2026-01-01T12:00:00+02:00',
                    body_text=body)
        same = row(2, received='2026-01-01T10:00:00+00:00',
                   body_text=body)
        self.assertEqual(
            cleanup_tz_dups.plan_cleanup([local], [same]),
            [(1, 'envelope+body')])
        shorter = row(2, received='2026-01-01T10:00:00+00:00',
                      body_text='the quick brown fox')
        self.assertEqual(
            cleanup_tz_dups.plan_cleanup([local], [shorter]), [])

    def test_envelope_short_bodies_must_match_exactly(self):
        local = row(1, received='2026-01-01T10:00:00+00:00', body_text='ok')
        different = row(2, received='2026-01-01T10:01:00+00:00',
                        body_text='no')
        self.assertEqual(
            cleanup_tz_dups.plan_cleanup([local], [different]), [])
        same = row(2, received='2026-01-01T10:01:00+00:00', body_text='ok')
        self.assertEqual(
            cleanup_tz_dups.plan_cleanup([local], [same]),
            [(1, 'envelope+body')])

    def test_envelope_outside_date_window_not_deleted(self):
        body = 'the quick brown fox jumps over the lazy dog'
        local = row(1, received='2026-01-01T10:00:00+00:00', body_text=body)
        survivor = row(2, received='2026-01-01T10:06:00+00:00',
                       body_text=body)
        self.assertEqual(
            cleanup_tz_dups.plan_cleanup([local], [survivor]), [])

    def test_html_body_normalization_for_length_comparison(self):
        local = row(1, message_id='mid',
                    body_text='<p>Hello there world</p>')
        survivor = row(2, message_id='mid', body_text='Hello there world')
        self.assertEqual(
            cleanup_tz_dups.plan_cleanup([local], [survivor]),
            [(1, 'iid')])


def field(name):
    return bytes([0x22, len(name)]) + name.encode('ascii')


def narrow(s):
    b = s.encode('cp1252')
    return b'\x22' + enc_varint(len(b)) + b


def wide(s):
    b = s.encode('utf-16-le')
    return b'\x00\x63' + enc_varint(len(b)) + b


def tagged_int(n):
    return b'\x49' + enc_varint(n)


class RecordParseTests(unittest.TestCase):
    def test_get_int_steps_past_tag_and_decodes_varint(self):
        payload = field('Size') + tagged_int(123456) + field('Other')
        self.assertEqual(record_parse.get_int(payload, 'Size'), 123456)
        self.assertEqual(
            record_parse.get_int(field('Zero') + tagged_int(0), 'Zero'), 0)
        self.assertIsNone(record_parse.get_int(payload, 'Missing'))
        self.assertIsNone(
            record_parse.get_int(field('Bad') + b'\x49\x80', 'Bad'))

    def test_parse_message_decodes_strings_and_int(self):
        payload = (b'prefix' + field('Message')
                   + field('Subject') + narrow('Hello')
                   + field('InternetMessageId') + narrow('<id@example>')
                   + field('DateTimeReceived') + narrow(
                       '2026-01-01T10:00:00+00:00')
                   + field('Size') + tagged_int(4096)
                   + field('Sender') + b'o'
                   + field('Name') + narrow('Alice')
                   + field('EmailAddress') + narrow('alice@example.com')
                   + field('ParentFolderId') + b'o'
                   + field('Id') + narrow('folder-1')
                   + field('ItemId') + b'o'
                   + field('Id') + narrow('item-1'))
        m = record_parse.parse_message(payload)
        self.assertIsNotNone(m)
        self.assertEqual(m['subject'], 'Hello')
        self.assertEqual(m['internet_message_id'], '<id@example>')
        self.assertEqual(m['size'], 4096)
        self.assertEqual(m['from_name'], 'Alice')
        self.assertEqual(m['from_addr'], 'alice@example.com')
        self.assertEqual(m['parent_folder_id'], 'folder-1')
        self.assertEqual(m['item_id'], 'item-1')

    def test_parse_body_normalized_and_unique_still_work(self):
        norm = (b'prefix' + field('Message')
                + field('NormalizedBody') + b'o'
                + field('Value') + narrow('<p>Normalized</p>')
                + field('UniqueBody') + narrow('<p>Unique</p>'))
        self.assertEqual(record_parse.parse_body(norm),
                         ('<p>Normalized</p>', 'normalized'))
        uniq = (b'prefix' + field('Message')
                + field('UniqueBody') + narrow('<p>Unique</p>'))
        self.assertEqual(record_parse.parse_body(uniq),
                         ('<p>Unique</p>', 'unique'))

    def test_parse_body_heuristic_scan_finds_narrow_html_string(self):
        payload = (b'prefix' + field('Message')
                   + field('Other') + narrow('not html')
                   + field('Body') + narrow('<html><body>scan me</body></html>'))
        self.assertEqual(
            record_parse.parse_body(payload),
            ('<html><body>scan me</body></html>', 'scan'))

    def test_wide_strings_still_parse(self):
        payload = field('Subject') + wide('Wide subject')
        self.assertEqual(record_parse.get_str(payload, 'Subject'),
                         'Wide subject')


if __name__ == '__main__':
    unittest.main(verbosity=2)
