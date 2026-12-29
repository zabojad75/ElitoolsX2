"""Hermetic regression tests for the core ingestion, server, and TLS fixes."""
import sqlite3
import ssl
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import backfill2
import backfill_attachments
import fetch_imap
import ingest
import schema
import server


def raw_message(mid="<msg@example.com>", subject="Project", body="project body",
                date="Mon, 28 Dec 2026 10:00:00 +0000",
                to="Me <me@example.com>", cc=""):
    lines = [
        f"Message-ID: {mid}",
        "From: Sender <sender@example.com>",
        f"To: {to}",
    ]
    if cc:
        lines.append(f"Cc: {cc}")
    lines += [f"Subject: {subject}", f"Date: {date}", "", body]
    return "\n".join(lines).encode("utf-8")


def memory_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    schema.init_db(db)
    return db


class TestImapTls(unittest.TestCase):
    def test_verified_tls_is_default(self):
        ctx = fetch_imap._ssl_context({})
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_legacy_opt_out_requires_explicit_false(self):
        with self.assertLogs("mail-digest.imap", level="WARNING"):
            ctx = fetch_imap._ssl_context({"tls_verify": False})
        self.assertEqual(ctx.verify_mode, ssl.CERT_NONE)
        self.assertFalse(ctx.check_hostname)

    def test_dry_run_does_not_create_or_clean_export_directory(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "export"

            class FakeImap:
                def select(self, folder, readonly=False):
                    return "OK", [b"1"]

                def search(self, *args):
                    return "OK", [b"1"]

                def fetch(self, uid, query):
                    return "OK", [(b"meta", raw_message())]

                def logout(self):
                    pass

            cfg = {"imap": {"folders": ["INBOX"], "username": "me@example.com",
                            "password_file": "unused"}}
            argv = ["fetch_imap.py", "--config", "unused", "--out", str(out_dir),
                    "--dry-run"]
            with patch.object(sys, "argv", argv), \
                    patch.object(fetch_imap, "load_config", return_value=cfg), \
                    patch.object(fetch_imap, "read_password", return_value="x"), \
                    patch.object(fetch_imap, "connect", return_value=FakeImap()), \
                    patch.object(fetch_imap, "cleanup_old") as cleanup:
                self.assertEqual(fetch_imap.main(), 0)
            cleanup.assert_not_called()
            self.assertFalse(out_dir.exists())

    def test_exported_eml_is_private(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)

            class FakeImap:
                def select(self, folder, readonly=False):
                    return "OK", [b"1"]

                def search(self, *args):
                    return "OK", [b"1"]

                def fetch(self, uid, query):
                    return "OK", [(b"meta", raw_message())]

            exported, skipped = fetch_imap.fetch_folder(
                FakeImap(), "INBOX", "1-Jan-2026", out_dir, 0, False)
            self.assertEqual((exported, skipped), (1, 0))
            files = list(out_dir.glob("*.eml"))
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)


class TestIngest(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()

    def tearDown(self):
        self.db.close()

    def test_message_id_dedup_is_scoped_to_folder(self):
        raw = raw_message("<same@example.com>")
        self.assertTrue(ingest.store(self.db, "INBOX", 1, raw))
        # The same message may legitimately exist in Sent (or move folders).
        self.assertTrue(ingest.store(self.db, "INBOX/Sent", 1, raw))
        # A duplicate within one folder is still rejected.
        self.assertFalse(ingest.store(self.db, "INBOX", 2, raw))
        count = self.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        self.assertEqual(count, 2)

    def test_failed_legacy_migration_does_not_publish_watermark(self):
        self.db.execute(
            "INSERT INTO messages(folder, uid, message_id, received) VALUES (?,?,?,?)",
            ("INBOX", 1, "<legacy@example.com>", "2026-12-28T10:00:00+00:00"))
        self.db.commit()
        new_raw = raw_message("<new@example.com>")

        class FakeImap:
            def status(self, folder, items):
                return "OK", [b'"INBOX" (UIDVALIDITY 7 UIDNEXT 4)']

            def select(self, folder, readonly=False):
                return "OK", [b"1"]

            def uid(self, command, *args):
                if command == "SEARCH":
                    return "OK", [b"2 3"]
                if command == "FETCH" and args[0] == "2":
                    return "OK", [(b"FLAGS ()", new_raw)]
                if command == "FETCH":
                    return "NO", []
                raise AssertionError(command)

        with self.assertRaises(RuntimeError):
            ingest.sync_folder(FakeImap(), self.db, "INBOX", 0, False)
        state = self.db.execute(
            "SELECT * FROM sync_state WHERE folder = 'INBOX'").fetchone()
        self.assertIsNone(state)
        # Successfully fetched messages are retained; the failed UID is retried.
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 2)


class TestBackfills(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()

    def tearDown(self):
        self.db.close()

    def test_attachment_backfill_reads_attachments_field(self):
        self.db.execute(
            "INSERT INTO messages(folder, uid, subject, attach_checked) VALUES (?,?,?,0)",
            ("INBOX", 5, "hello"))
        self.db.commit()
        msg_id = self.db.execute("SELECT id FROM messages").fetchone()[0]
        attachment = {"part_key": "2", "filename": "report.pdf",
                      "content_type": "application/pdf", "size": 12,
                      "encoding": "base64"}
        parsed = ("hello", "S", "s@example.com", "body", "2026-12-28", "<x>",
                  [attachment], "me@example.com", "me@example.com", "someone@example.com")

        class FakeImap:
            def select(self, folder, readonly=False):
                return "OK", [b"1"]

            def uid(self, command, uid, query):
                return "OK", [(b"meta", raw_message())]

        with patch.object(backfill_attachments, "parse_msg", return_value=parsed):
            done = backfill_attachments.backfill_folder(FakeImap(), self.db, "INBOX")
        self.assertEqual(done, 1)
        row = self.db.execute("SELECT * FROM attachments").fetchone()
        self.assertEqual((row["msg_rowid"], row["filename"]), (msg_id, "report.pdf"))
        checked = self.db.execute(
            "SELECT attach_checked FROM messages WHERE id = ?", (msg_id,)).fetchone()[0]
        self.assertEqual(checked, 1)

    def test_body_backfill_uses_uid_fetch(self):
        self.db.execute(
            "INSERT INTO messages(folder, uid, subject, body_text) VALUES (?,?,?,?)",
            ("INBOX", 7, "long", "x" * 5000))
        self.db.commit()

        class FakeImap:
            def __init__(self):
                self.calls = []

            def select(self, folder, readonly=False):
                return "OK", [b"1"]

            def uid(self, command, *args):
                self.calls.append(("uid", command, args))
                return "OK", [(b"meta", raw_message(body="FULL BODY"))]

            def fetch(self, *args):
                raise AssertionError("sequence-number FETCH must not be used")

        conn = FakeImap()
        self.assertEqual(backfill2.backfill_folder(conn, self.db, "INBOX"), 1)
        self.assertEqual(conn.calls[0][:2], ("uid", "FETCH"))
        body = self.db.execute("SELECT body_text FROM messages").fetchone()[0]
        self.assertEqual(body, "FULL BODY")


class FixedDateTime:
    @classmethod
    def now(cls):
        return datetime(2026, 12, 29, 12, 0, 0)


class TestServerSafety(unittest.TestCase):
    def test_temporal_window_has_start_and_exclusive_end(self):
        with patch.object(server, "datetime", FixedDateTime):
            self.assertEqual(server._temporal_window("emails received today"),
                             ("2026-12-29", "2026-12-30"))
            self.assertEqual(server._temporal_window("emails from yesterday"),
                             ("2026-12-28", "2026-12-29"))
            self.assertIsNone(server._temporal_window("what should I do today?"))

    def test_yesterday_search_excludes_today(self):
        db = memory_db()
        try:
            rows = [
                ("yesterday", "2026-12-28T09:00:00+00:00", "project yesterday"),
                ("today", "2026-12-29T09:00:00+00:00", "project today"),
            ]
            for name, received, body in rows:
                db.execute(
                    """INSERT INTO messages(folder, uid, message_id, received,
                                            subject, body_text)
                       VALUES ('INBOX', ?, ?, ?, 'project', ?)""",
                    (1 if name == "yesterday" else 2, f"<{name}@example.com>",
                     received, body))
            db.commit()
            with patch.object(server, "datetime", FixedDateTime):
                window = server._temporal_window(
                    "emails from yesterday about project")
                found = server._fts_rows(
                    db, "emails from yesterday about project", window)
            self.assertEqual([r["received"][:10] for r in found], ["2026-12-28"])
        finally:
            db.close()

    def test_count_facts_respects_date_window(self):
        db = memory_db()
        try:
            records = [
                ("INBOX/Sent", "d@example.com", "David <d@example.com>",
                 "2026-12-28T09:00:00+00:00", "y1"),
                ("INBOX/Sent", "d@example.com", "David <d@example.com>",
                 "2026-12-29T09:00:00+00:00", "t1"),
                ("INBOX", "d@example.com", "me@example.com",
                 "2026-12-28T10:00:00+00:00", "y2"),
                ("INBOX", "d@example.com", "me@example.com",
                 "2026-12-29T10:00:00+00:00", "t2"),
            ]
            for i, (folder, from_addr, to_cc, received, thread) in enumerate(records, 1):
                db.execute(
                    """INSERT INTO messages(folder, uid, message_id, from_addr,
                                            to_cc, received, thread_key, subject)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'hello')""",
                    (folder, i, f"<{thread}@example.com>", from_addr, to_cc,
                     received, thread))
            db.commit()
            facts, _ = server._count_facts(
                db, "how many emails from David yesterday",
                ["d@example.com"], ["david"], ("2026-12-28", "2026-12-29"))
            self.assertIn("you sent 1 indexed email", facts)
            self.assertIn("1 indexed email(s) were received", facts)
        finally:
            db.close()

    def test_attachment_subject_fallback_does_not_claim_filename_match(self):
        db = memory_db()
        try:
            db.execute(
                """INSERT INTO messages(folder, uid, message_id, received,
                                        subject, body_text)
                   VALUES ('INBOX', 1, '<a@example.com>',
                           '2026-12-28T09:00:00+00:00', 'project status', 'body')""")
            msg_id = db.execute("SELECT id FROM messages").fetchone()[0]
            db.execute(
                """INSERT INTO attachments(msg_rowid, part_key, filename, size)
                   VALUES (?, '2', 'other.pdf', 1)""", (msg_id,))
            db.commit()
            facts, rows = server._attachment_facts(
                db, "emails with an attachment about project", ["project"], None)
            self.assertEqual(len(rows), 1)
            self.assertIn("match is in the subject", facts)
            self.assertNotIn("filename contains project", facts)
        finally:
            db.close()

    def test_dismiss_proposal_without_classify_row(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "test.db"
            db = schema.connect(path)
            schema.init_db(db)
            db.execute(
                "INSERT INTO messages(folder, uid, message_id) VALUES ('INBOX',1,'<x>')")
            db.commit()
            msg_id = db.execute("SELECT id FROM messages").fetchone()[0]
            db.close()
            with patch.object(server, "db_connect", side_effect=lambda: schema.connect(path)):
                result = server.dismiss_proposals([msg_id])
            self.assertEqual(result, {"dismissed": 1})
            db = schema.connect(path)
            try:
                dismissed = db.execute(
                    "SELECT dismissed FROM classify WHERE msg_rowid = ?", (msg_id,)).fetchone()[0]
                self.assertEqual(dismissed, 1)
            finally:
                db.close()

    def test_api_host_and_origin_protection(self):
        handler = object.__new__(server.Handler)
        handler.headers = {"Host": "localhost:8090"}
        self.assertTrue(handler._api_request_allowed())
        handler.headers = {"Host": "evil.example:8090"}
        self.assertFalse(handler._api_request_allowed())
        handler.headers = {"Host": "localhost:8090",
                           "Origin": "http://evil.example"}
        self.assertFalse(handler._api_request_allowed())
        handler.headers = {"Host": "localhost:8090",
                           "Origin": "http://localhost:8090"}
        self.assertTrue(handler._api_request_allowed())
        handler.headers = {"Host": "localhost:8090",
                           "Sec-Fetch-Site": "cross-site"}
        self.assertFalse(handler._api_request_allowed())

    def test_dashboard_escapes_folder_labels(self):
        html = Path(server.STATIC / "index.html").read_text(encoding="utf-8")
        self.assertIn("esc(f.folder)", html)
        self.assertNotIn("${f.folder}", html)


if __name__ == "__main__":
    unittest.main()
