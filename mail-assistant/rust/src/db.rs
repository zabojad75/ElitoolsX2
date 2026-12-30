use rusqlite::{Connection, Result};
use std::path::Path;
use std::time::Duration;

pub fn connect(path: &str) -> Result<Connection> {
    let conn = Connection::open(path)?;
    conn.busy_timeout(Duration::from_secs(30))?;
    conn.execute_batch("PRAGMA foreign_keys = ON;")?;
    Ok(conn)
}

pub fn init_db(conn: &Connection) -> Result<()> {
    conn.execute_batch(r#"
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
        thread_key TEXT,
        asks_question INTEGER NOT NULL DEFAULT 0,
        fetched_at TEXT DEFAULT (datetime('now')),
        UNIQUE(folder, uid)
    );
    CREATE INDEX IF NOT EXISTS idx_msg_received ON messages(received);
    CREATE INDEX IF NOT EXISTS idx_msg_folder_mid ON messages(folder, message_id);

    CREATE TABLE IF NOT EXISTS classify (
        msg_rowid  INTEGER PRIMARY KEY REFERENCES messages(id),
        needs_reply INTEGER,
        due        TEXT,
        urgency    TEXT,
        reason     TEXT,
        todos      TEXT,
        summary    TEXT,
        judged_by  TEXT,
        judged_at  TEXT DEFAULT (datetime('now')),
        dismissed  INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS translations (
        msg_rowid  INTEGER NOT NULL REFERENCES messages(id),
        lang       TEXT NOT NULL,
        subject    TEXT, body TEXT,
        created_at TEXT DEFAULT (datetime('now')),
        PRIMARY KEY (msg_rowid, lang)
    );

    CREATE TABLE IF NOT EXISTS attachments (
        id           INTEGER PRIMARY KEY,
        msg_rowid    INTEGER NOT NULL REFERENCES messages(id),
        part_key     TEXT NOT NULL,
        filename     TEXT DEFAULT '',
        content_type TEXT DEFAULT '',
        size         INTEGER DEFAULT 0,
        encoding     TEXT DEFAULT '',
        UNIQUE(msg_rowid, part_key)
    );
    CREATE INDEX IF NOT EXISTS idx_attach_msg ON attachments(msg_rowid);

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
    "#)?;

    let cols: Vec<String> = conn.prepare("PRAGMA table_info(messages)")?
        .query_map([], |r| r.get::<_, String>(1))?
        .filter_map(|r| r.ok()).collect();
    if !cols.contains(&"status".to_string()) {
        conn.execute("ALTER TABLE messages ADD COLUMN status TEXT NOT NULL DEFAULT 'active'", [])?;
    }
    if !cols.contains(&"to_cc".to_string()) {
        conn.execute("ALTER TABLE messages ADD COLUMN to_cc TEXT NOT NULL DEFAULT ''", [])?;
    }
    if !cols.contains(&"attach_checked".to_string()) {
        conn.execute("ALTER TABLE messages ADD COLUMN attach_checked INTEGER NOT NULL DEFAULT 0", [])?;
    }
    if !cols.contains(&"thread_key".to_string()) {
        conn.execute("ALTER TABLE messages ADD COLUMN thread_key TEXT", [])?;
    }
    if !cols.contains(&"asks_question".to_string()) {
        conn.execute("ALTER TABLE messages ADD COLUMN asks_question INTEGER NOT NULL DEFAULT 0", [])?;
    }
    if !cols.contains(&"my_role".to_string()) {
        conn.execute("ALTER TABLE messages ADD COLUMN my_role TEXT NOT NULL DEFAULT ''", [])?;
    }
    conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_thread ON messages(thread_key)", [])?;

    let att_cols: Vec<String> = conn.prepare("PRAGMA table_info(attachments)")?
        .query_map([], |r| r.get::<_, String>(1))?
        .filter_map(|r| r.ok()).collect();
    if !att_cols.contains(&"encoding".to_string()) {
        conn.execute("ALTER TABLE attachments ADD COLUMN encoding TEXT DEFAULT ''", [])?;
    }
    let cls_cols: Vec<String> = conn.prepare("PRAGMA table_info(classify)")?
        .query_map([], |r| r.get::<_, String>(1))?
        .filter_map(|r| r.ok()).collect();
    if !cls_cols.contains(&"dismissed".to_string()) {
        conn.execute("ALTER TABLE classify ADD COLUMN dismissed INTEGER NOT NULL DEFAULT 0", [])?;
    }
    if !cls_cols.contains(&"summary".to_string()) {
        conn.execute("ALTER TABLE classify ADD COLUMN summary TEXT", [])?;
    }
    let fts_cols: Vec<String> = conn.prepare("PRAGMA table_info(msg_fts)")?
        .query_map([], |r| r.get::<_, String>(1))?
        .filter_map(|r| r.ok()).collect();
    if !fts_cols.is_empty() && !fts_cols.contains(&"to_cc".to_string()) {
        conn.execute_batch(r#"
        DROP TRIGGER IF EXISTS msg_fts_ai;
        DROP TRIGGER IF EXISTS msg_fts_ad;
        DROP TRIGGER IF EXISTS msg_fts_au;
        DROP TABLE msg_fts;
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
        "#)?;
    }
    migrate_translations(conn)?;
    Ok(())
}

fn migrate_translations(conn: &Connection) -> Result<()> {
    let cols: Vec<String> = conn.prepare("PRAGMA table_info(translations)")?
        .query_map([], |r| r.get::<_, String>(1))?
        .filter_map(|r| r.ok()).collect();
    if cols.is_empty() {
        conn.execute_batch(r#"
        CREATE TABLE IF NOT EXISTS translations (
            msg_rowid  INTEGER NOT NULL REFERENCES messages(id),
            lang       TEXT NOT NULL,
            subject    TEXT, body TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (msg_rowid, lang)
        );
        "#)?;
        return Ok(());
    }
    if cols.contains(&"lang".to_string()) { return Ok(()); }
    conn.execute_batch(r#"
        ALTER TABLE translations RENAME TO translations_legacy;
        CREATE TABLE translations (
            msg_rowid  INTEGER NOT NULL REFERENCES messages(id),
            lang       TEXT NOT NULL,
            subject    TEXT, body TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (msg_rowid, lang)
        );
        INSERT OR IGNORE INTO translations (msg_rowid, lang, subject, body, created_at)
            SELECT msg_rowid, 'en', subject_en, body_en, created_at FROM translations_legacy;
        DROP TABLE translations_legacy;
    "#)?;
    Ok(())
}

pub fn open_initialized(path: &str) -> Result<Connection> {
    let conn = connect(path)?;
    init_db(&conn)?;
    let _ = Path::new(path);
    Ok(conn)
}
