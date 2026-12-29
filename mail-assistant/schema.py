#!/usr/bin/env python3
"""mail-assistant database schema.

Tables:
  messages     one row per indexed email (folder, uid, parsed fields)
  classify     judge verdicts (needs_reply, due, urgency, reason, todos)
  attachments  attachment metadata per message (filename, type, size, part)
FTS5 index over from/subject/body lives in msg_fts.
"""
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "mailstore.db"


def connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS messages (
        id        INTEGER PRIMARY KEY,
        folder    TEXT NOT NULL,
        uid       INTEGER NOT NULL,
        message_id TEXT,
        from_name TEXT DEFAULT '',
        from_addr TEXT DEFAULT '',
        subject   TEXT DEFAULT '',
        body_text TEXT DEFAULT '',
        received  TEXT,
        flags     TEXT DEFAULT '',
        thread_key TEXT,          -- normalized subject for reply detection
        asks_question INTEGER NOT NULL DEFAULT 0,  -- own text contains '?'
        fetched_at TEXT DEFAULT (datetime('now')),
        UNIQUE(folder, uid)
    );
    CREATE INDEX IF NOT EXISTS idx_msg_received ON messages(received);
    CREATE INDEX IF NOT EXISTS idx_msg_folder_mid
        ON messages(folder, message_id);

    CREATE TABLE IF NOT EXISTS classify (
        msg_rowid  INTEGER PRIMARY KEY REFERENCES messages(id),
        needs_reply INTEGER,
        due        TEXT,          -- today | week | none
        urgency    TEXT,          -- hi | md | lo
        reason     TEXT,
        todos      TEXT,          -- JSON list
        summary    TEXT,          -- one-sentence LLM summary (on demand)
        judged_by  TEXT,
        judged_at  TEXT DEFAULT (datetime('now')),
        dismissed  INTEGER NOT NULL DEFAULT 0   -- proposal removed by the user
    );

    -- One row per (message, target language): CZ/PL/EN translations cache.
    CREATE TABLE IF NOT EXISTS translations (
        msg_rowid  INTEGER NOT NULL REFERENCES messages(id),
        lang       TEXT NOT NULL,          -- en | pl | cs
        subject    TEXT, body TEXT,
        created_at TEXT DEFAULT (datetime('now')),
        PRIMARY KEY (msg_rowid, lang)
    );

    -- Attachment metadata. part_key is the IMAP MIME part path ('1.2'),
    -- used to fetch the bytes back on demand; raw mail is not stored.
    CREATE TABLE IF NOT EXISTS attachments (
        id           INTEGER PRIMARY KEY,
        msg_rowid    INTEGER NOT NULL REFERENCES messages(id),
        part_key     TEXT NOT NULL,
        filename     TEXT DEFAULT '',
        content_type TEXT DEFAULT '',
        size         INTEGER DEFAULT 0,
        encoding     TEXT DEFAULT '',   -- base64 | quoted-printable | ''
        UNIQUE(msg_rowid, part_key)
    );
    CREATE INDEX IF NOT EXISTS idx_attach_msg ON attachments(msg_rowid);

    -- Per-folder incremental sync watermark for ingest.py.
    CREATE TABLE IF NOT EXISTS sync_state (
        folder      TEXT PRIMARY KEY,
        uidvalidity INTEGER,
        last_uid    INTEGER DEFAULT 0,
        updated_at  TEXT DEFAULT (datetime('now'))
    );

    CREATE VIRTUAL TABLE IF NOT EXISTS msg_fts USING fts5(
        subject, from_name, to_cc, body_text,
        content='messages', content_rowid='id'
    );

    -- Keep the external-content FTS index in sync with messages. The
    -- original index had no to_cc column; when upgrading, the triggers and
    -- the table are rebuilt so recipient names become searchable too
    -- ("mail I sent to David Philipp" lives in to_cc, not in the body).
    CREATE TRIGGER IF NOT EXISTS msg_fts_ai AFTER INSERT ON messages BEGIN
      INSERT INTO msg_fts(rowid, subject, from_name, to_cc, body_text)
      VALUES (new.id, new.subject, new.from_name, new.to_cc, new.body_text);
    END;
    CREATE TRIGGER IF NOT EXISTS msg_fts_ad AFTER DELETE ON messages BEGIN
      INSERT INTO msg_fts(msg_fts, rowid, subject, from_name, to_cc, body_text)
      VALUES ('delete', old.id, old.subject, old.from_name, old.to_cc, old.body_text);
    END;
    CREATE TRIGGER IF NOT EXISTS msg_fts_au AFTER UPDATE ON messages BEGIN
      INSERT INTO msg_fts(msg_fts, rowid, subject, from_name, to_cc, body_text)
      VALUES ('delete', old.id, old.subject, old.from_name, old.to_cc, old.body_text);
      INSERT INTO msg_fts(rowid, subject, from_name, to_cc, body_text)
      VALUES (new.id, new.subject, new.from_name, new.to_cc, new.body_text);
    END;
    """)
    # Migration: track mail that left its server folder (archive/delete).
    # Reconcile sets status='archived' instead of deleting the row.
    cols = [r[1] for r in conn.execute("PRAGMA table_info(messages)")]
    if "status" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
    # Display name/address of the main recipient(s). Filled where a copy is
    # known (Outlook cache backfill; LOCAL imports); empty when unknown.
    # Lets ask/search tell "who was addressed" apart from "who sent".
    if "to_cc" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN to_cc TEXT NOT NULL DEFAULT ''")
    # Whether attachment metadata has been extracted (new mail: at ingest;
    # older mail: by backfill_attachments.py).
    if "attach_checked" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN attach_checked INTEGER NOT NULL DEFAULT 0")
    # Thread key + question marker power the "already replied" detection.
    if "thread_key" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN thread_key TEXT")
    if "asks_question" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN asks_question INTEGER NOT NULL DEFAULT 0")
    # Where the user's own address sits in the recipient headers: 'to'
    # (addressed directly, possibly also Cc), 'cc' (only in Cc), 'neither'
    # (not found: Bcc, mailing list, server-expanded group) or '' unknown
    # (mail that left the server; treated like 'to'). Proposals exclude 'cc';
    # the judge is told when the user is only in Cc. See mailutil.my_role_for.
    if "my_role" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN my_role TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_thread ON messages(thread_key)")
    # Transfer encoding of each attachment part, needed to decode downloads.
    att_cols = [r[1] for r in conn.execute("PRAGMA table_info(attachments)")]
    if "encoding" not in att_cols:
        conn.execute("ALTER TABLE attachments ADD COLUMN encoding TEXT DEFAULT ''")
    # Whether the user removed this mail from the "proposed for TODO" list.
    cls_cols = [r[1] for r in conn.execute("PRAGMA table_info(classify)")]
    if "dismissed" not in cls_cols:
        conn.execute("ALTER TABLE classify ADD COLUMN dismissed INTEGER NOT NULL DEFAULT 0")
    if "summary" not in cls_cols:
        conn.execute("ALTER TABLE classify ADD COLUMN summary TEXT")
    # Upgrade pre-to_cc FTS indexes: drop old table + triggers, recreate with
    # to_cc (definitions above), reindex from messages.
    fts_cols = [r[1] for r in conn.execute("PRAGMA table_info(msg_fts)")]
    if fts_cols and "to_cc" not in fts_cols:
        conn.executescript("""
        DROP TRIGGER IF EXISTS msg_fts_ai;
        DROP TRIGGER IF EXISTS msg_fts_ad;
        DROP TRIGGER IF EXISTS msg_fts_au;
        DROP TABLE msg_fts;
        """)
        conn.executescript("""
        CREATE VIRTUAL TABLE msg_fts USING fts5(
            subject, from_name, to_cc, body_text,
            content='messages', content_rowid='id'
        );
        CREATE TRIGGER msg_fts_ai AFTER INSERT ON messages BEGIN
          INSERT INTO msg_fts(rowid, subject, from_name, to_cc, body_text)
          VALUES (new.id, new.subject, new.from_name, new.to_cc, new.body_text);
        END;
        CREATE TRIGGER msg_fts_ad AFTER DELETE ON messages BEGIN
          INSERT INTO msg_fts(msg_fts, rowid, subject, from_name, to_cc, body_text)
          VALUES ('delete', old.id, old.subject, old.from_name, old.to_cc, old.body_text);
        END;
        CREATE TRIGGER msg_fts_au AFTER UPDATE ON messages BEGIN
          INSERT INTO msg_fts(msg_fts, rowid, subject, from_name, to_cc, body_text)
          VALUES ('delete', old.id, old.subject, old.from_name, old.to_cc, old.body_text);
          INSERT INTO msg_fts(rowid, subject, from_name, to_cc, body_text)
          VALUES (new.id, new.subject, new.from_name, new.to_cc, new.body_text);
        END;
        INSERT INTO msg_fts(rowid, subject, from_name, to_cc, body_text)
        SELECT id, subject, from_name, to_cc, body_text FROM messages;
        """)
    conn.commit()


if __name__ == "__main__":
    c = connect()
    init_db(c)
    print("schema ready:", DB_PATH)
