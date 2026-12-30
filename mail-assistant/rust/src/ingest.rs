use crate::config::Config;
use crate::db;
use crate::imap::{self, Conn};
use crate::text;
use chrono::{DateTime, Datelike, Duration, NaiveDate, Utc};
use mailparse::{parse_mail, MailHeaderMap, ParsedMail};
use rusqlite::{params, Connection};
use std::collections::{HashMap, HashSet};

#[derive(Debug, Clone)]
pub struct AttachmentMeta {
    pub part_key: String,
    pub filename: String,
    pub content_type: String,
    pub size: i64,
    pub encoding: String,
}

#[derive(Debug, Clone)]
pub struct ParsedMsg {
    pub subject: String,
    pub from_name: String,
    pub from_addr: String,
    pub body: String,
    pub received: Option<String>,
    pub message_id: String,
    pub attachments: Vec<AttachmentMeta>,
    pub to_cc: String,
    pub to_h: String,
    pub cc_h: String,
}

fn header_value(mail: &ParsedMail, name: &str) -> String {
    mail.headers.get_first_value(name).unwrap_or_default()
}

fn clean_angle(s: &str) -> String {
    s.trim().trim_matches('"').trim().to_string()
}

fn parse_from(from_h: &str) -> (String, String) {
    if let (Some(l), Some(r)) = (from_h.find('<'), from_h.rfind('>')) {
        if l < r {
            let addr_start = from_h.rfind('<').map(|i| i + 1).unwrap_or(l + 1);
            return (clean_angle(&from_h[..l]), from_h[addr_start..r].trim().to_string());
        }
    }
    (String::new(), from_h.to_string())
}

fn walk_parts<'a>(mail: &'a ParsedMail<'a>, prefix: &str, out: &mut Vec<(String, &'a ParsedMail<'a>)>) {
    if !mail.subparts.is_empty() {
        for (i, sub) in mail.subparts.iter().enumerate() {
            let key = if prefix.is_empty() { (i + 1).to_string() } else { format!("{prefix}.{}", i + 1) };
            walk_parts(sub, &key, out);
        }
    } else {
        out.push((if prefix.is_empty() { "1".to_string() } else { prefix.to_string() }, mail));
    }
}

fn part_filename(part: &ParsedMail) -> Option<String> {
    let disp = part.get_content_disposition();
    if let Some(f) = disp.params.get("filename") {
        if !f.is_empty() { return Some(f.clone()); }
    }
    part.ctype.params.get("name").cloned()
}

fn disposition_string(part: &ParsedMail) -> String {
    use mailparse::DispositionType;
    match part.get_content_disposition().disposition {
        DispositionType::Attachment => "attachment".to_string(),
        DispositionType::Inline => "inline".to_string(),
        DispositionType::FormData => "form-data".to_string(),
        DispositionType::Extension(s) => s.to_lowercase(),
    }
}

pub fn parse_msg(raw: &[u8]) -> ParsedMsg {
    let mail = match parse_mail(raw) {
        Ok(m) => m,
        Err(_) => {
            return ParsedMsg {
                subject: String::new(), from_name: String::new(), from_addr: String::new(),
                body: String::new(), received: None, message_id: String::new(),
                attachments: vec![], to_cc: String::new(), to_h: String::new(), cc_h: String::new(),
            };
        }
    };
    let subject = header_value(&mail, "Subject").trim().to_string();
    let from_h = header_value(&mail, "From");
    let (from_name, from_addr) = parse_from(&from_h);
    let to_h = header_value(&mail, "To");
    let cc_h = header_value(&mail, "Cc");
    let to_cc = [to_h.trim(), cc_h.trim()].iter().filter(|s| !s.is_empty()).cloned().collect::<Vec<_>>().join("; ");
    let received = {
        let dh = header_value(&mail, "Date");
        DateTime::parse_from_rfc2822(dh.trim()).ok().map(|d| d.to_rfc3339())
            .or_else(|| DateTime::parse_from_rfc3339(dh.trim()).ok().map(|d| d.to_rfc3339()))
    };
    let mut body = String::new();
    let mut leaves = Vec::new();
    walk_parts(&mail, "", &mut leaves);
    // Python email.walk() is pre-order over all parts including containers.
    let mut all_parts: Vec<&ParsedMail> = Vec::new();
    fn collect<'a>(m: &'a ParsedMail<'a>, out: &mut Vec<&'a ParsedMail<'a>>) {
        out.push(m);
        for s in m.subparts.iter() { collect(s, out); }
    }
    collect(&mail, &mut all_parts);
    for part in all_parts {
        let ct = part.ctype.mimetype.as_str();
        let disp = disposition_string(part);
        if ct == "text/plain" && !disp.starts_with("attachment") {
            if let Ok(b) = part.get_body() {
                body = b;
                break;
            }
        }
    }
    let mut attachments = Vec::new();
    for (key, part) in leaves {
        let filename = part_filename(part);
        let disp = disposition_string(part);
        if filename.as_deref().unwrap_or("").is_empty() && !disp.starts_with("attachment") {
            continue;
        }
        let payload = part.get_body_raw();
        let size = match &payload {
            Ok(p) => p.len() as i64,
            Err(_) => part.raw_bytes.len() as i64,
        };
        let enc = header_value(part, "Content-Transfer-Encoding").trim().to_lowercase();
        attachments.push(AttachmentMeta {
            part_key: key.clone(),
            filename: filename.filter(|f| !f.is_empty()).unwrap_or_else(|| format!("attachment-{key}")),
            content_type: part.ctype.mimetype.clone(),
            size,
            encoding: enc,
        });
    }
    let message_id = header_value(&mail, "Message-ID").trim().to_string();
    ParsedMsg { subject, from_name, from_addr, body, received, message_id, attachments, to_cc, to_h, cc_h }
}

pub fn already_stored(conn: &Connection, folder: &str, message_id: &str, received: &Option<String>, subject: &str, from_addr: &str) -> rusqlite::Result<bool> {
    if !message_id.is_empty() {
        let found: Option<i64> = conn.query_row(
            "SELECT 1 FROM messages WHERE folder = ?1 AND message_id = ?2 LIMIT 1",
            params![folder, message_id], |r| r.get(0)).ok();
        if found.is_some() { return Ok(true); }
    }
    let found: Option<i64> = conn.query_row(
        "SELECT 1 FROM messages WHERE folder = ?1 AND received = ?2 AND subject = ?3 AND from_addr = ?4 LIMIT 1",
        params![folder, received, subject, from_addr], |r| r.get(0)).ok();
    Ok(found.is_some())
}

pub fn save_attachments(conn: &Connection, msg_rowid: i64, attachments: &[AttachmentMeta]) -> rusqlite::Result<()> {
    conn.execute("DELETE FROM attachments WHERE msg_rowid = ?1", params![msg_rowid])?;
    for a in attachments {
        conn.execute(
            "INSERT OR IGNORE INTO attachments (msg_rowid, part_key, filename, content_type, size, encoding) VALUES (?,?,?,?,?,?)",
            params![msg_rowid, a.part_key, a.filename, a.content_type, a.size, a.encoding],
        )?;
    }
    Ok(())
}

pub fn store(conn: &Connection, folder: &str, uid: u32, raw: &[u8], flags: &str, me: &str, my_names: &[String]) -> rusqlite::Result<bool> {
    let msg = parse_msg(raw);
    if already_stored(conn, folder, &msg.message_id, &msg.received, &msg.subject, &msg.from_addr)? {
        return Ok(false);
    }
    let my_role = text::my_role_for(&msg.to_h, &msg.cc_h, me, my_names);
    let body_store = text::truncate_chars(&msg.body, 5000);
    let tkey = text::thread_key(&msg.subject);
    let asks = if folder == "INBOX/Sent" { text::asks_question(&msg.body) } else { 0 };
    let cur = conn.execute(
        "INSERT OR IGNORE INTO messages
         (folder, uid, message_id, from_name, from_addr, subject, body_text,
          received, flags, attach_checked, thread_key, asks_question, to_cc, my_role)
         VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,1,?10,?11,?12,?13)",
        params![folder, uid, msg.message_id, msg.from_name, msg.from_addr, msg.subject,
                body_store, msg.received, flags, tkey, asks, msg.to_cc, my_role],
    )?;
    if cur > 0 {
        save_attachments(conn, conn.last_insert_rowid(), &msg.attachments)?;
    }
    Ok(cur > 0)
}

pub fn refresh_flags(client: &mut Conn, conn: &Connection, folder: &str) -> Result<usize, String> {
    imap::select(client, folder, true)?;
    let uids = imap::uid_search_all(client)?;
    let mut rows: HashMap<u32, (i64, String, String)> = HashMap::new();
    {
        let mut st = conn.prepare("SELECT id, uid, flags, status FROM messages WHERE folder = ?1")
            .map_err(|e| e.to_string())?;
        let mapped = st.query_map(params![folder], |r| {
            Ok((r.get::<_, i64>(0)?, r.get::<_, u32>(1)?, r.get::<_, String>(2)?, r.get::<_, String>(3)?))
        }).map_err(|e| e.to_string())?;
        for item in mapped.flatten() {
            rows.insert(item.1, (item.0, item.2, item.3));
        }
    }
    let mut updated = 0usize;
    for chunk in uids.chunks(200) {
        let fetched = match imap::fetch_flags_batch(client, chunk) {
            Ok(v) => v,
            Err(_) => continue,
        };
        for (uid, flags) in fetched {
            let Some((id, old_flags, old_status)) = rows.get(&uid) else { continue };
            let status = if flags.to_lowercase().contains("\\flagged") && old_status == "archived" {
                "active".to_string()
            } else { old_status.clone() };
            if *old_flags == flags && *old_status == status { continue; }
            conn.execute("UPDATE messages SET flags = ?1, status = ?2 WHERE id = ?3",
                params![flags, status, id]).map_err(|e| e.to_string())?;
            updated += 1;
        }
    }
    println!("{folder}: flag refresh, {updated} changed");
    Ok(updated)
}

pub fn wipe_folder(conn: &Connection, folder: &str) -> rusqlite::Result<usize> {
    let ids: Vec<i64> = {
        let mut st = conn.prepare("SELECT id FROM messages WHERE folder = ?1")?;
        let rows = st.query_map(params![folder], |r| r.get(0))?;
        rows.filter_map(|r| r.ok()).collect()
    };
    if ids.is_empty() { return Ok(0); }
    for id in &ids {
        conn.execute("DELETE FROM classify WHERE msg_rowid = ?1", params![id])?;
        conn.execute("DELETE FROM translations WHERE msg_rowid = ?1", params![id])?;
        conn.execute("DELETE FROM attachments WHERE msg_rowid = ?1", params![id])?;
        conn.execute("DELETE FROM messages WHERE id = ?1", params![id])?;
    }
    Ok(ids.len())
}

fn migrate_legacy(client: &mut Conn, conn: &Connection, folder: &str, uidnext: Option<u32>, me: &str, my_names: &[String]) -> Result<u32, String> {
    let newest: Option<String> = conn.query_row(
        "SELECT MAX(received) FROM messages WHERE folder = ?1", params![folder], |r| r.get(0)).ok().flatten();
    let Some(newest) = newest.filter(|s| !s.is_empty()) else { return Ok(0); };
    let since = NaiveDate::parse_from_str(&newest.chars().take(10).collect::<String>(), "%Y-%m-%d")
        .map(|d| d - Duration::days(3))
        .unwrap_or_else(|_| Utc::now().date_naive());
    let since_s = since.format("%d-%b-%Y").to_string();
    let uids = imap::uid_search_since(client, &since_s).map_err(|e| format!("{folder}: legacy SEARCH failed; watermark not advanced ({e})"))?;
    let mut new = 0;
    for uid in &uids {
        match imap::fetch_raw(client, *uid).map_err(|e| format!("{folder}: legacy FETCH failed for uid {uid}; watermark not advanced ({e})"))? {
            None => {
                return Err(format!("{folder}: legacy FETCH failed for uid {uid}; watermark not advanced"));
            }
            Some((flags, raw)) => {
                if store(conn, folder, *uid, &raw, &flags, me, my_names).map_err(|e| e.to_string())? { new += 1; }
            }
        }
    }
    println!("{folder}: legacy catch-up, {new} new message(s) of {} checked", uids.len());
    Ok(uidnext.map(|u| u.saturating_sub(1)).unwrap_or(0))
}

pub fn sync_folder(client: &mut Conn, conn: &Connection, folder: &str, limit: usize, full: bool, me: &str, my_names: &[String]) -> Result<usize, String> {
    let (uidvalidity, uidnext) = imap::status(client, folder)?;
    let Some(uidvalidity) = uidvalidity else {
        println!("SKIP folder {folder} (no UIDVALIDITY)");
        return Ok(0);
    };
    imap::select(client, folder, true)?;

    let state: Option<(u32, u32)> = conn.query_row(
        "SELECT uidvalidity, last_uid FROM sync_state WHERE folder = ?1",
        params![folder], |r| Ok((r.get::<_, Option<u32>>(0)?.unwrap_or(0), r.get::<_, Option<u32>>(1)?.unwrap_or(0)))).ok();
    let mut state = state;
    if let Some((old_val, _)) = state {
        if old_val != uidvalidity {
            let dropped = wipe_folder(conn, folder).map_err(|e| e.to_string())?;
            println!("{folder}: UIDVALIDITY changed ({old_val} -> {uidvalidity}); rebuilt folder, dropped {dropped} stale row(s)");
            state = None;
        }
    }
    let last_uid: u32;
    if full {
        if state.is_some() { wipe_folder(conn, folder).map_err(|e| e.to_string())?; }
        conn.execute("INSERT OR REPLACE INTO sync_state (folder, uidvalidity, last_uid, updated_at) VALUES (?1, ?2, 0, datetime('now'))",
            params![folder, uidvalidity]).map_err(|e| e.to_string())?;
        last_uid = 0;
    } else if state.is_none() {
        last_uid = migrate_legacy(client, conn, folder, uidnext, me, my_names)?;
        conn.execute("INSERT INTO sync_state (folder, uidvalidity, last_uid, updated_at) VALUES (?1, ?2, ?3, datetime('now'))",
            params![folder, uidvalidity, last_uid]).map_err(|e| e.to_string())?;
    } else {
        last_uid = state.unwrap().1;
    }

    let mut uids = if last_uid > 0 {
        client.uid_search(format!("UID {}:*", last_uid + 1))
            .map_err(|e| format!("{folder}: search failed: {e}"))?
            .into_iter().map(|u| u as u32).filter(|u| *u > last_uid).collect::<Vec<_>>()
    } else {
        imap::uid_search_all(client)?
    };
    uids.sort_unstable();
    if limit > 0 { uids.truncate(limit); }
    let mut new = 0;
    let mut synced = last_uid;
    for uid in uids {
        match imap::fetch_raw(client, uid)? {
            None => { println!("{folder}: FETCH failed for uid {uid}; stopping here (retried next run)"); break; }
            Some((flags, raw)) => {
                if store(conn, folder, uid, &raw, &flags, me, my_names).map_err(|e| e.to_string())? { new += 1; }
                synced = uid;
            }
        }
    }
    conn.execute("UPDATE sync_state SET last_uid = ?1, updated_at = datetime('now') WHERE folder = ?2",
        params![synced, folder]).map_err(|e| e.to_string())?;
    println!("{folder}: {new} new message(s) (uid {last_uid} -> {synced})");
    Ok(new)
}

pub fn reconcile_folder(client: &mut Conn, conn: &Connection, folder: &str) -> Result<usize, String> {
    imap::select(client, folder, true)?;
    let live: HashSet<u32> = imap::uid_search_all(client)?.into_iter().collect();
    let rows: Vec<(i64, u32)> = conn.prepare("SELECT id, uid FROM messages WHERE folder = ?1 AND status = 'active'")
        .map_err(|e| e.to_string())?
        .query_map(params![folder], |r| Ok((r.get(0)?, r.get(1)?)))
        .map_err(|e| e.to_string())?.filter_map(|r| r.ok()).collect();
    let mut gone = 0;
    for (id, uid) in rows {
        if !live.contains(&uid) {
            conn.execute("UPDATE messages SET status = 'archived' WHERE id = ?1", params![id]).map_err(|e| e.to_string())?;
            gone += 1;
        }
    }
    println!("{folder}: reconciled, {gone} archived");
    Ok(gone)
}

pub fn run_ingest(config_path: &str, folders_arg: &str, limit: usize, full: bool) -> Result<(), String> {
    let cfg = Config::load(std::path::Path::new(config_path));
    let me = cfg.me();
    let my_names = cfg.imap.my_names.clone();
    let mut client = imap::connect(&cfg)?;
    let conn = db::open_initialized(crate::config::DEFAULT_DB).map_err(|e| e.to_string())?;
    let mut total = 0;
    for folder in folders_arg.split(',').map(|s| s.trim()).filter(|s| !s.is_empty()) {
        let n = sync_folder(&mut client, &conn, folder, limit, full, &me, &my_names)?;
        total += n;
        if !full && limit == 0 {
            reconcile_folder(&mut client, &conn, folder)?;
        }
        refresh_flags(&mut client, &conn, folder)?;
    }
    let _ = client.logout();
    println!("TOTAL: {total}");
    println!("OK");
    Ok(())
}
