use crate::config::{Config, DEFAULT_CONFIG, DEFAULT_DB, DEFAULT_STATIC, GATEWAY};
use crate::db;
use crate::imap;
use crate::judge;
use crate::text;
use axum::body::Body;
use axum::extract::{Query, Request, State};
use axum::http::{header, HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::Router;
use chrono::{Datelike, Duration as ChronoDuration, Local, NaiveDate};
use regex::{Regex, RegexBuilder};
use rusqlite::{params, params_from_iter, Connection};
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const SENT_FOLDER: &str = "INBOX/Sent";
const JUDGE_MODEL: &str = "tev1-4b";
const PROPOSAL_DAYS: i64 = 7;
const PROPOSAL_LIMIT: usize = 50;
const MAX_REQUEST_BYTES: usize = 1024 * 1024;
const MAX_ATTACHMENT_BYTES: usize = 25 * 1024 * 1024;
const JUDGE_BATCH: usize = 100;

fn now_secs() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

fn server_host() -> String {
    std::env::var("MAIL_ASSISTANT_HOST").unwrap_or_else(|_| "127.0.0.1".into())
}
fn allowed_hosts() -> HashSet<String> {
    let mut set: HashSet<String> = ["localhost", "127.0.0.1", "::1"].iter().map(|s| s.to_string()).collect();
    if let Ok(extra) = std::env::var("MAIL_ASSISTANT_ALLOWED_HOSTS") {
        for h in extra.split(',') {
            let h = h.trim().to_lowercase();
            if !h.is_empty() { set.insert(h); }
        }
    }
    let host = server_host();
    if host != "0.0.0.0" && host != "::" { set.insert(host.to_lowercase()); }
    set
}
fn parse_hostname(value: &str) -> String {
    let v = value.trim();
    if let Some(rest) = v.strip_prefix('[') {
        if let Some(end) = rest.find(']') { return rest[..end].to_lowercase(); }
    }
    v.split(':').next().unwrap_or("").to_lowercase()
}
fn api_request_allowed(headers: &HeaderMap) -> bool {
    let hosts = allowed_hosts();
    let host = headers.get(header::HOST).and_then(|v| v.to_str().ok()).unwrap_or("").to_string();
    if !hosts.contains(&parse_hostname(&host)) { return false; }
    if let Some(origin) = headers.get(header::ORIGIN).and_then(|v| v.to_str().ok()) {
        let lower = origin.to_lowercase();
        let rest = if let Some(r) = lower.strip_prefix("http://") { r } else if let Some(r) = lower.strip_prefix("https://") { r } else { return false; };
        let netloc = rest.split('/').next().unwrap_or("");
        if netloc != host.to_lowercase() { return false; }
        if !hosts.contains(&parse_hostname(netloc)) { return false; }
    }
    if let Some(site) = headers.get("sec-fetch-site").and_then(|v| v.to_str().ok()) {
        if site != "same-origin" && site != "none" { return false; }
    }
    true
}

fn json_resp(code: u16, v: &Value) -> Response {
    Response::builder().status(StatusCode::from_u16(code).unwrap_or(StatusCode::OK))
        .header(header::CONTENT_TYPE, "application/json")
        .header(header::CACHE_CONTROL, "no-store")
        .body(Body::from(v.to_string())).unwrap()
}
fn error_json(code: u16, msg: &str) -> Response { json_resp(code, &json!({"error": msg})) }

fn query_collect<P: rusqlite::Params, F>(conn: &Connection, sql: &str, params: P, f: F) -> Vec<Value>
where F: FnMut(&rusqlite::Row<'_>) -> rusqlite::Result<Value> {
    let Ok(mut st) = conn.prepare(sql) else { return vec![] };
    let Ok(rows) = st.query_map(params, f) else { return vec![] };
    rows.filter_map(|r| r.ok()).collect()
}

fn val_str(row: &rusqlite::Row, idx: usize) -> rusqlite::Result<Value> {
    let v: Option<String> = row.get(idx)?;
    Ok(v.map(Value::String).unwrap_or(Value::Null))
}
fn val_i64(row: &rusqlite::Row, idx: usize) -> rusqlite::Result<Value> {
    let v: Option<i64> = row.get(idx)?;
    Ok(v.map(|n| json!(n)).unwrap_or(Value::Null))
}

// ---------------- proposals / threads ----------------
fn proposal_cutoff() -> String {
    (Local::now().date_naive() - ChronoDuration::days(PROPOSAL_DAYS)).format("%Y-%m-%d").to_string()
}

fn proposal_rows(conn: &Connection) -> Vec<Value> {
    let cutoff = proposal_cutoff();
    let base = "m.status = 'active'
        AND m.folder <> ?1
        AND m.received >= ?2
        AND COALESCE(cl.dismissed, 0) = 0
        AND instr(lower(m.flags), '\\flagged') = 0
        AND m.my_role <> 'cc'";
    let cols = "m.id, m.received, m.from_name, m.from_addr, m.subject,
                m.thread_key, cl.needs_reply, cl.due, cl.urgency, cl.reason, cl.summary";
    let map_row = |r: &rusqlite::Row| -> rusqlite::Result<Value> {
        Ok(json!({
            "id": r.get::<_, i64>(0)?,
            "received": r.get::<_, Option<String>>(1)?,
            "from_name": r.get::<_, Option<String>>(2)?.unwrap_or_default(),
            "from_addr": r.get::<_, Option<String>>(3)?.unwrap_or_default(),
            "subject": r.get::<_, Option<String>>(4)?.unwrap_or_default(),
            "thread_key": r.get::<_, Option<String>>(5)?,
            "needs_reply": r.get::<_, Option<i64>>(6)?,
            "due": r.get::<_, Option<String>>(7)?,
            "urgency": r.get::<_, Option<String>>(8)?,
            "reason": r.get::<_, Option<String>>(9)?,
            "summary": r.get::<_, Option<String>>(10)?,
        }))
    };
    let verdict_sql = format!(
        "SELECT {cols} FROM messages m LEFT JOIN classify cl ON cl.msg_rowid = m.id
         WHERE {base} AND cl.needs_reply IS NOT NULL
           AND (cl.needs_reply = 1 OR cl.due = 'today' OR cl.urgency = 'hi')
         ORDER BY CASE cl.urgency WHEN 'hi' THEN 0 WHEN 'md' THEN 1 ELSE 2 END,
                  cl.needs_reply DESC, m.received DESC LIMIT ?3");
    let verdict: Vec<Value> = query_collect(conn, &verdict_sql, params![SENT_FOLDER, cutoff, PROPOSAL_LIMIT as i64], &map_row);
    let pending_sql = format!(
        "SELECT {cols} FROM messages m LEFT JOIN classify cl ON cl.msg_rowid = m.id
         WHERE {base} ORDER BY m.received DESC LIMIT 200");
    let pending: Vec<Value> = query_collect(conn, &pending_sql, params![SENT_FOLDER, cutoff], &map_row);
    let mut out: Vec<Value> = Vec::new();
    let mut seen: HashSet<i64> = HashSet::new();
    for (source, only_awaiting) in [(&verdict, false), (&pending, true)] {
        for m in source {
            let id = m["id"].as_i64().unwrap_or(0);
            if seen.contains(&id) { continue; }
            let subject = m["subject"].as_str().unwrap_or("");
            if text::is_auto_reply(subject) { continue; }
            let tkey = m["thread_key"].as_str().unwrap_or("");
            let received = m["received"].as_str().unwrap_or("");
            let (state, reply) = text::reply_state(conn, tkey, received).unwrap_or(("no_reply".into(), None));
            if only_awaiting && state != "awaiting" { continue; }
            if !only_awaiting && state == "closed" { continue; }
            let mut m = m.clone();
            m["reply_state"] = json!(state);
            m["reply_date"] = reply.map(|r| json!(r.received)).unwrap_or(Value::Null);
            out.push(m);
            seen.insert(id);
            if out.len() >= PROPOSAL_LIMIT { break; }
        }
        if out.len() >= PROPOSAL_LIMIT { break; }
    }
    out.sort_by(|a, b| {
        let ak = (if a["urgency"] == "hi" { 0 } else if a["urgency"] == "md" { 1 } else { 2 }, -(a["needs_reply"].as_i64().unwrap_or(0)));
        let bk = (if b["urgency"] == "hi" { 0 } else if b["urgency"] == "md" { 1 } else { 2 }, -(b["needs_reply"].as_i64().unwrap_or(0)));
        ak.cmp(&bk)
    });
    out.sort_by(|a, b| {
        let ar = a["received"].as_str().unwrap_or("");
        let br = b["received"].as_str().unwrap_or("");
        br.cmp(ar)
    });
    // Stable sorts in Python: newest first, then urgency rank (last sort wins primary).
    out.sort_by(|a, b| {
        let a1 = if a["urgency"] == "hi" { 0 } else if a["urgency"] == "md" { 1 } else { 2 };
        let b1 = if b["urgency"] == "hi" { 0 } else if b["urgency"] == "md" { 1 } else { 2 };
        let a2 = a["needs_reply"].as_i64().unwrap_or(0);
        let b2 = b["needs_reply"].as_i64().unwrap_or(0);
        (a1, -a2).cmp(&(b1, -b2))
    });
    out
}

fn attachments_for(conn: &Connection, msg_id: i64) -> Vec<Value> {
    let mut out = Vec::new();
    if let Ok(mut st) = conn.prepare("SELECT id, msg_rowid, filename, content_type, size FROM attachments WHERE msg_rowid = ?1 ORDER BY id") {
        if let Ok(rows) = st.query_map(params![msg_id], |r| {
            Ok(json!({"id": r.get::<_, i64>(0)?, "msg_rowid": r.get::<_, i64>(1)?,
                "filename": r.get::<_, Option<String>>(2)?.unwrap_or_default(),
                "content_type": r.get::<_, Option<String>>(3)?.unwrap_or_default(),
                "size": r.get::<_, Option<i64>>(4)?.unwrap_or(0)}))
        }) {
            out = rows.filter_map(|r| r.ok()).collect();
        }
    }
    out
}

fn clean_thread_title(subject: &str) -> String {
    let re = Regex::new(r"(?i)^(re|fw|fwd|tr|odp|aw|sv)\s*:\s*").unwrap();
    re.replace(subject.trim(), "").to_string()
}

fn group_threads(mut rows: Vec<Value>) -> Vec<Value> {
    let mut groups: HashMap<String, usize> = HashMap::new();
    let mut order: Vec<String> = Vec::new();
    let mut out: Vec<Value> = Vec::new();
    for r in rows.drain(..) {
        let subject = r["subject"].as_str().unwrap_or("").to_string();
        let key = text::thread_key(&subject);
        let idx = if let Some(&idx) = groups.get(&key) {
            idx
        } else {
            let idx = out.len();
            groups.insert(key.clone(), idx);
            order.push(key.clone());
            out.push(json!({"thread": clean_thread_title(&subject), "count": 0, "messages": []}));
            idx
        };
        out[idx]["count"] = json!(out[idx]["count"].as_i64().unwrap_or(0) + 1);
        if let Some(arr) = out[idx]["messages"].as_array_mut() { arr.push(r); }
    }
    let _ = order;
    out
}

fn get_kpis_sync(conn: &Connection) -> Value {
    let total: i64 = conn.query_row("SELECT COUNT(*) FROM messages WHERE status = 'active'", [], |r| r.get(0)).unwrap_or(0);
    let judged: i64 = conn.query_row(
        "SELECT COUNT(*) FROM messages m JOIN classify cl ON cl.msg_rowid = m.id WHERE m.status = 'active' AND cl.needs_reply IS NOT NULL", [], |r| r.get(0)).unwrap_or(0);
    let needs_reply: i64 = conn.query_row(
        "SELECT COUNT(*) FROM messages m JOIN classify cl ON cl.msg_rowid = m.id WHERE cl.needs_reply = 1 AND m.status = 'active'", [], |r| r.get(0)).unwrap_or(0);
    let flagged: i64 = conn.query_row(
        "SELECT COUNT(*) FROM messages WHERE status = 'active' AND folder <> ?1 AND instr(lower(flags), '\\flagged') > 0",
        params![SENT_FOLDER], |r| r.get(0)).unwrap_or(0);
    let proposals = proposal_rows(conn).len();
    let folders: Vec<Value> = query_collect(conn,
        "SELECT folder, COUNT(*) count FROM messages WHERE status = 'active' GROUP BY folder ORDER BY count DESC", [],
        |r| Ok(json!({"folder": r.get::<_, String>(0)?, "count": r.get::<_, i64>(1)?})));
    let recent: Vec<Value> = query_collect(conn,
        "SELECT m.id, m.received, m.from_name, m.from_addr, m.subject,
                (SELECT needs_reply FROM classify cl WHERE cl.msg_rowid = m.id) needs_reply,
                (SELECT summary FROM classify cl WHERE cl.msg_rowid = m.id) summary
         FROM messages m WHERE m.status = 'active' ORDER BY received DESC LIMIT 60", [],
        |r| Ok(json!({
            "id": r.get::<_, i64>(0)?, "received": r.get::<_, Option<String>>(1)?,
            "from_name": r.get::<_, Option<String>>(2)?.unwrap_or_default(),
            "from_addr": r.get::<_, Option<String>>(3)?.unwrap_or_default(),
            "subject": r.get::<_, Option<String>>(4)?.unwrap_or_default(),
            "needs_reply": r.get::<_, Option<i64>>(5)?,
            "summary": r.get::<_, Option<String>>(6)?,
        })));
    let mut recent = recent;
    for r in recent.iter_mut() {
        let id = r["id"].as_i64().unwrap_or(0);
        r["attachments"] = json!(attachments_for(conn, id));
    }
    json!({"total": total, "judged": judged, "needs_reply": needs_reply, "flagged": flagged,
        "proposed": proposals, "folders": folders, "recent": group_threads(recent)})
}

fn get_todos_sync(conn: &Connection) -> Value {
    let sql = "SELECT m.id, m.received, m.from_name, m.from_addr, m.subject,
                      cl.needs_reply, cl.due, cl.urgency, cl.reason, cl.todos, cl.summary
               FROM messages m LEFT JOIN classify cl ON cl.msg_rowid = m.id
               WHERE m.status = 'active' AND m.folder <> ?1
                 AND instr(lower(m.flags), '\\flagged') > 0
               ORDER BY CASE WHEN cl.due = 'today' THEN 0 ELSE 1 END,
                        CASE cl.urgency WHEN 'hi' THEN 0 WHEN 'md' THEN 1 ELSE 2 END,
                        m.received DESC LIMIT 200";
    let mut rows: Vec<Value> = query_collect(conn, sql, params![SENT_FOLDER], |r| {
        Ok(json!({
            "id": r.get::<_, i64>(0)?, "received": r.get::<_, Option<String>>(1)?,
            "from_name": r.get::<_, Option<String>>(2)?.unwrap_or_default(),
            "from_addr": r.get::<_, Option<String>>(3)?.unwrap_or_default(),
            "subject": r.get::<_, Option<String>>(4)?.unwrap_or_default(),
            "needs_reply": r.get::<_, Option<i64>>(5)?, "due": r.get::<_, Option<String>>(6)?,
            "urgency": r.get::<_, Option<String>>(7)?, "reason": r.get::<_, Option<String>>(8)?,
            "todos": r.get::<_, Option<String>>(9)?, "summary": r.get::<_, Option<String>>(10)?,
        }))
    });
    for r in rows.iter_mut() {
        let id = r["id"].as_i64().unwrap_or(0);
        r["attachments"] = json!(attachments_for(conn, id));
    }
    json!({"flagged": group_threads(rows)})
}

fn get_proposals_sync(conn: &Connection) -> Value {
    let rows = proposal_rows(conn);
    json!({"window_days": PROPOSAL_DAYS, "proposals": group_threads(rows)})
}

fn fts_query(raw: &str, joiner: &str) -> String {
    raw.split_whitespace().map(|t| format!("\"{}\"", t.replace('"', "\"\""))).collect::<Vec<_>>().join(joiner)
}

fn search_messages(conn: &Connection, query: &str) -> Value {
    let q = fts_query(query, " ");
    let res = conn.prepare(
        "SELECT m.id, m.folder, m.received, m.from_name, m.from_addr, m.subject,
                snippet(msg_fts, 3, '[', ']', '…', 12) AS snippet
         FROM msg_fts JOIN messages m ON m.id = msg_fts.rowid
         WHERE msg_fts MATCH ?1 ORDER BY rank LIMIT ?2")
        .and_then(|mut st| st.query_map(params![q, 50i64], |r| Ok(json!({
            "id": r.get::<_, i64>(0)?, "folder": r.get::<_, String>(1)?,
            "received": r.get::<_, Option<String>>(2)?,
            "from_name": r.get::<_, Option<String>>(3)?.unwrap_or_default(),
            "from_addr": r.get::<_, Option<String>>(4)?.unwrap_or_default(),
            "subject": r.get::<_, Option<String>>(5)?.unwrap_or_default(),
            "snippet": r.get::<_, Option<String>>(6)?.unwrap_or_default(),
        }))).map(|it| it.filter_map(|r| r.ok()).collect::<Vec<_>>()));
    match res {
        Ok(results) => json!({"query": query, "results": results}),
        Err(e) => json!({"error": format!("invalid query: {e}")}),
    }
}

// ---------------- ask / RAG ----------------
fn temporal_window(question: &str) -> Option<(String, String)> {
    let q = question.to_lowercase();
    let today = Local::now().date_naive();
    let date_words = "(today|this morning|yesterday|this week)";
    let patterns = [
        format!(r"\b(?:received|receive|got|get|sent|send|arrived|arrive|from)\b[^?.!]{{0,40}}\b{date_words}\b"),
        format!(r"\b{date_words}'s\s+(?:emails?|mail|messages?)\b"),
        format!(r"\b(?:emails?|mail|messages?)\s+(?:(?:received|sent|from)\s+)?{date_words}\b"),
    ];
    let mut word = None;
    for pat in patterns {
        if let Ok(re) = Regex::new(&pat) {
            if let Some(c) = re.captures(&q) {
                word = c.get(1).map(|m| m.as_str().to_string());
                break;
            }
        }
    }
    let word = word?;
    let (start, end) = match word.as_str() {
        "today" | "this morning" => (today, today + ChronoDuration::days(1)),
        "yesterday" => (today - ChronoDuration::days(1), today),
        "this week" => (today - ChronoDuration::days(today.weekday().num_days_from_monday() as i64), today + ChronoDuration::days(1)),
        _ => return None,
    };
    Some((start.format("%Y-%m-%d").to_string(), end.format("%Y-%m-%d").to_string()))
}

fn ask_stopwords() -> &'static HashSet<&'static str> {
    use std::sync::OnceLock;
    static S: OnceLock<HashSet<&'static str>> = OnceLock::new();
    S.get_or_init(|| [
        "a","an","and","any","are","as","at","be","been","but","can","couple","did","do","does","for","from","got","had","has","have","he","her","here","him","his","how","i","if","in","into","is","it","its","just","last","me","my","no","not","of","on","or","our","please","said","say","says","she","should","so","some","tell","than","that","the","their","them","then","there","these","they","this","those","to","too","us","was","we","were","what","when","which","who","why","will","with","would","you","your","all","each","every","about","already","answer","answers","ask","asked","asking","asks","back","because","come","could","day","days","email","emails","few","find","get","give","know","letter","letters","mail","mails","many","message","messages","more","most","much","note","notes","number","question","questions","reply","replied","replies","respond","responded","response","responses","send","sent","several","still","tell","thanks","thing","things","think","today","total","want","way","week","weeks","morning","wrote","yes","yesterday","attached","attachment","attachments","document","documents","file","files","priloha","prilohy","příloha","přílohy","zalacznik","zalaczniki","załącznik","załączniki",
    ].into_iter().collect())
}
fn email_re() -> &'static Regex {
    use std::sync::OnceLock;
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+").unwrap())
}
fn ask_terms(question: &str) -> (Vec<String>, Vec<String>) {
    let emails: Vec<String> = email_re().find_iter(question).map(|m| m.as_str().to_lowercase()).collect();
    let rest = email_re().replace_all(question, " ");
    let mut terms = Vec::new();
    for tok in rest.split_whitespace() {
        let mut low = tok.to_lowercase().trim_matches(|c: char| ".,;:!?\"'()".contains(c)).to_string();
        if low.ends_with("'s") || low.ends_with("\u{2019}s") { low.truncate(low.len() - 2); }
        if low.chars().count() < 2 || ask_stopwords().contains(low.as_str()) { continue; }
        terms.push(low);
    }
    (emails, terms)
}

fn row_msg(r: &rusqlite::Row, with_ctx: bool) -> rusqlite::Result<Value> {
    let mut m = Map::new();
    m.insert("id".into(), json!(r.get::<_, i64>(0)?));
    m.insert("folder".into(), json!(r.get::<_, Option<String>>(1)?.unwrap_or_default()));
    m.insert("thread_key".into(), json!(r.get::<_, Option<String>>(2)?));
    m.insert("received".into(), json!(r.get::<_, Option<String>>(3)?));
    m.insert("from_name".into(), json!(r.get::<_, Option<String>>(4)?.unwrap_or_default()));
    m.insert("from_addr".into(), json!(r.get::<_, Option<String>>(5)?.unwrap_or_default()));
    m.insert("subject".into(), json!(r.get::<_, Option<String>>(6)?.unwrap_or_default()));
    m.insert("to_cc".into(), json!(r.get::<_, Option<String>>(7)?.unwrap_or_default()));
    m.insert("body_text".into(), json!(r.get::<_, Option<String>>(8)?.unwrap_or_default()));
    if with_ctx { m.insert("ctx".into(), json!(r.get::<_, Option<String>>(9)?.unwrap_or_default())); }
    Ok(Value::Object(m))
}

fn person_rows(conn: &Connection, emails: &[String], window: &Option<(String, String)>, limit: i64) -> Vec<Value> {
    let mut rows = Vec::new();
    let mut seen = HashSet::new();
    for addr in emails {
        let mut cond = vec!["from_addr = ?".to_string(), "to_cc LIKE ?".to_string()];
        let mut args: Vec<String> = vec![addr.clone(), format!("%{addr}%")];
        let local = addr.split('@').next().unwrap_or("");
        if local.len() >= 4 && (local.contains('.') || local.contains('_') || local.contains('-')) {
            let namepat = format!("%{}%", Regex::new(r"[._-]+").unwrap().replace_all(local, "%"));
            cond.push("to_cc LIKE ?".into());
            args.push(namepat);
        }
        let mut sql = format!("SELECT id, folder, thread_key, received, from_name, from_addr, subject, to_cc, body_text, '' AS ctx FROM messages WHERE ({})", cond.join(" OR "));
        if let Some((start, end)) = window {
            sql.push_str(" AND received >= ? AND received < ?");
            args.push(start.clone()); args.push(end.clone());
        }
        sql.push_str(" ORDER BY received DESC LIMIT ?");
        let limit_s = limit.to_string();
        args.push(limit_s);
        for r in query_collect(conn, &sql, params_from_iter(args.iter()), |r| row_msg(r, true)) {
            let id = r["id"].as_i64().unwrap_or(0);
            if seen.insert(id) { rows.push(r); }
        }
    }
    rows
}

fn ask_fts_query(terms: &[String], joiner: &str) -> String {
    let parts: Vec<String> = terms.iter().map(|t| {
        let q = format!("\"{}\"", t.replace('"', "\"\""));
        let n = t.chars().count();
        if n >= 6 {
            let truncated: String = t.chars().take(n - 2).collect();
            format!("\"{}\"*", truncated.replace('"', "\"\""))
        } else if n == 5 {
            let truncated: String = t.chars().take(n - 1).collect();
            format!("\"{}\"*", truncated.replace('"', "\"\""))
        } else { q }
    }).collect();
    parts.join(joiner)
}

fn fts_rows(conn: &Connection, question: &str, window: &Option<(String, String)>) -> Vec<Value> {
    let (emails, terms) = ask_terms(question);
    let mut rows: Vec<Value> = Vec::new();
    let mut fts_ids: HashSet<i64> = HashSet::new();
    if !terms.is_empty() {
        let mut fts_match = |joiner: &str| -> Vec<Value> {
            let mut sql = "SELECT m.id, m.folder, m.thread_key, m.received, m.from_name, m.from_addr, m.subject, m.to_cc, m.body_text, snippet(msg_fts, 3, '', '', '…', 10) AS ctx FROM msg_fts JOIN messages m ON m.id = msg_fts.rowid WHERE msg_fts MATCH ?".to_string();
            let mut args: Vec<String> = vec![ask_fts_query(&terms, joiner)];
            if let Some((start, end)) = window {
                sql.push_str(" AND m.received >= ? AND m.received < ?");
                args.push(start.clone()); args.push(end.clone());
            }
            sql.push_str(" ORDER BY rank LIMIT ?");
            args.push("24".into());
            query_collect(conn, &sql, params_from_iter(args.iter()), |r| row_msg(r, true))
        };
        rows = fts_match(" AND ");
        if rows.is_empty() { rows = fts_match(" OR "); }
    }
    for r in &rows { if let Some(id) = r["id"].as_i64() { fts_ids.insert(id); } }
    if !emails.is_empty() {
        let person = person_rows(conn, &emails, window, 40);
        let person_ids: HashSet<i64> = person.iter().filter_map(|r| r["id"].as_i64()).collect();
        let both: Vec<Value> = person.iter().filter(|r| fts_ids.contains(&r["id"].as_i64().unwrap_or(0))).cloned().collect();
        let topic: Vec<Value> = rows.iter().filter(|r| !person_ids.contains(&r["id"].as_i64().unwrap_or(0))).cloned().collect();
        let rest: Vec<Value> = person.iter().filter(|r| !fts_ids.contains(&r["id"].as_i64().unwrap_or(0))).cloned().collect();
        rows = both; rows.extend(rest); rows.extend(topic);
    }
    rows.truncate(16);
    rows
}

fn count_facts(conn: &Connection, question: &str, emails: &[String], terms: &[String], window: &Option<(String, String)>) -> (String, Vec<Value>) {
    let ql = question.to_lowercase();
    if !Regex::new(r"\bhow many\b|\bhow much\b|\bcount\b|\bnumber of\b").unwrap().is_match(&ql) {
        return (String::new(), vec![]);
    }
    let mut pats: Vec<String> = emails.to_vec();
    for a in emails {
        let local = a.split('@').next().unwrap_or("");
        if local.len() >= 4 && Regex::new(r"[._-]").unwrap().is_match(local) {
            pats.push(Regex::new(r"[._-]+").unwrap().replace_all(local, "%").to_string());
        }
    }
    if pats.is_empty() && terms.len() >= 2 {
        pats.push(Regex::new(r"[^a-z0-9]+").unwrap().replace_all(&terms[..2].join(" "), "%").to_string());
    }
    if pats.is_empty() { return (String::new(), vec![]); }
    let like = vec!["to_cc LIKE ?"; pats.len()].join(" OR ");
    let window_sql = if window.is_some() { " AND received >= ? AND received < ?" } else { "" };
    let fetch = |folder_cond: &str, args: Vec<String>| -> Vec<Value> {
        let sql = format!("SELECT id, folder, thread_key, received, from_name, from_addr, subject, to_cc, body_text, '' AS ctx FROM messages WHERE {folder_cond}{window_sql}");
        query_collect(conn, &sql, params_from_iter(args.iter()), |r| row_msg(r, true))
    };
    let mut sent_args = vec![SENT_FOLDER.to_string()];
    sent_args.extend(pats.iter().map(|p| format!("%{p}%")));
    if let Some((s, e)) = window { sent_args.push(s.clone()); sent_args.push(e.clone()); }
    let sent = fetch(&format!("folder = ? AND ({like})"), sent_args);
    let mut incoming = Vec::new();
    if !emails.is_empty() {
        let email_like = vec!["to_cc LIKE ?"; emails.len()].join(" OR ");
        let mut inc_args = vec![SENT_FOLDER.to_string(), emails[0].clone()];
        inc_args.extend(emails.iter().map(|a| format!("%{a}%")));
        if let Some((s, e)) = window { inc_args.push(s.clone()); inc_args.push(e.clone()); }
        incoming = fetch(&format!("folder <> ? AND (from_addr = ? OR {email_like})"), inc_args);
    }
    if sent.is_empty() && incoming.is_empty() { return (String::new(), vec![]); }
    let mut no_reply = Vec::new();
    for r in &sent {
        let tkey = r["thread_key"].as_str().unwrap_or("");
        let recv = r["received"].as_str().unwrap_or("");
        let id = r["id"].as_i64().unwrap_or(0);
        let has: Option<i64> = conn.query_row(
            "SELECT 1 FROM messages WHERE thread_key = ?1 AND folder <> ?2 AND received >= ?3 AND id <> ?4 LIMIT 1",
            params![tkey, SENT_FOLDER, recv, id], |rr| rr.get(0)).ok();
        if has.is_none() { no_reply.push(r.clone()); }
    }
    let who = if !emails.is_empty() { emails[0].clone() }
        else if terms.len() >= 2 { terms[..2].join(" ") } else { "this person".into() };
    let mut parts = Vec::new();
    if !sent.is_empty() {
        parts.push(format!("you sent {} indexed email(s) addressed to {who}", sent.len()));
        parts.push(format!("{} of them have no later incoming message in their thread", no_reply.len()));
    }
    if !incoming.is_empty() {
        parts.push(format!("{} indexed email(s) were received from {who}", incoming.len()));
    }
    let facts = format!("Known from the mail index (authoritative, use these numbers): {}.", parts.join("; "));
    no_reply.truncate(8);
    (facts, no_reply)
}

fn attachment_facts(conn: &Connection, question: &str, terms: &[String], window: &Option<(String, String)>) -> (String, Vec<Value>) {
    let attach_re = Regex::new(r"(?i)attach|załącznik|zalacznik|příloh|priloh").unwrap();
    if !attach_re.is_match(question) || terms.is_empty() { return (String::new(), vec![]); }
    let window_sql = if window.is_some() { " AND m.received >= ? AND m.received < ?" } else { "" };
    let mut try_query = |match_kind: &str| -> Vec<Value> {
        let (conds, args_where): (String, Vec<String>) = if match_kind == "filename" {
            (vec!["a.filename LIKE ?"; terms.len()].join(" AND "), terms.iter().map(|t| format!("%{t}%")).collect())
        } else {
            (vec!["m.subject LIKE ?"; terms.len()].join(" AND "), terms.iter().map(|t| format!("%{t}%")).collect())
        };
        let att_sub = if match_kind == "filename" {
            format!("(SELECT GROUP_CONCAT(a2.filename, '; ') FROM attachments a2 WHERE a2.msg_rowid = m.id AND {}) AS att_names",
                vec!["a2.filename LIKE ?"; terms.len()].join(" AND "))
        } else {
            "(SELECT GROUP_CONCAT(a2.filename, '; ') FROM attachments a2 WHERE a2.msg_rowid = m.id) AS att_names".into()
        };
        let sql = format!("SELECT m.id, m.folder, m.thread_key, m.received, m.from_name, m.from_addr, m.subject, m.to_cc, m.body_text, '' AS ctx, {att_sub} FROM messages m JOIN attachments a ON a.msg_rowid = m.id WHERE {conds}{window_sql} GROUP BY m.id ORDER BY m.received DESC");
        let mut args = Vec::new();
        if match_kind == "filename" { args.extend(terms.iter().map(|t| format!("%{t}%"))); }
        args.extend(args_where);
        if let Some((s, e)) = window { args.push(s.clone()); args.push(e.clone()); }
        query_collect(conn, &sql, params_from_iter(args.iter()), |r| {
            let mut m = row_msg(r, true)?;
            if let Some(obj) = m.as_object_mut() { obj.insert("att_names".into(), json!(r.get::<_, Option<String>>(10)?.unwrap_or_default())); }
            Ok(m)
        })
    };
    let mut match_kind = "filename";
    let mut rows = try_query("filename");
    if rows.is_empty() {
        match_kind = "subject";
        rows = try_query("subject");
        if rows.is_empty() { return (String::new(), vec![]); }
    }
    let received = rows.iter().filter(|r| r["folder"].as_str() != Some(SENT_FOLDER)).count();
    let sent_n = rows.len() - received;
    let mut listing = Vec::new();
    for r in rows.iter().take(6) {
        let who = if r["folder"].as_str() == Some(SENT_FOLDER) { "you sent".to_string() }
            else { text::truncate_chars(r["from_name"].as_str().filter(|s| !s.is_empty()).or_else(|| r["from_addr"].as_str()).unwrap_or("someone"), 24) };
        let subj = text::truncate_chars(r["subject"].as_str().filter(|s| !s.is_empty()).unwrap_or("no subject"), 44);
        let att = text::truncate_chars(r["att_names"].as_str().unwrap_or("").split(';').next().unwrap_or("").trim(), 44);
        let date = text::truncate_chars(r["received"].as_str().unwrap_or(""), 10);
        listing.push(format!("{date} {who} \"{subj}\"{}", if att.is_empty() { String::new() } else { format!(" [{att}]") }));
    }
    let matched = if match_kind == "filename" {
        format!("{} message(s) carry an attachment whose filename contains {}", rows.len(), terms.join(" "))
    } else {
        format!("{} message(s) have an attachment and a subject containing {} (the match is in the subject, not verified in the filename)", rows.len(), terms.join(" "))
    };
    let facts = format!("Known from the mail index (authoritative): {matched} ({received} received, {sent_n} sent by you). Newest: {}.", listing.join(" | "));
    rows.truncate(8);
    (facts, rows)
}

fn reply_note(conn: &Connection, row: &Value) -> String {
    let Some(tk) = row["thread_key"].as_str().filter(|s| !s.is_empty()) else { return String::new(); };
    let folder = row["folder"].as_str().unwrap_or("");
    let received = row["received"].as_str().unwrap_or("");
    let id = row["id"].as_i64().unwrap_or(0);
    if folder == SENT_FOLDER {
        let nxt: Option<(String, String)> = conn.query_row(
            "SELECT received, from_name FROM messages WHERE thread_key = ?1 AND folder <> ?2 AND received >= ?3 AND id <> ?4 ORDER BY received LIMIT 1",
            params![tk, SENT_FOLDER, received, id], |r| Ok((r.get::<_, Option<String>>(0)?.unwrap_or_default(), r.get::<_, Option<String>>(1)?.unwrap_or_default()))).ok();
        return match nxt {
            Some((recv, name)) => {
                let who = if name.is_empty() { "the counterpart".to_string() } else { name };
                format!("Follow-up: {who} answered on {}.", text::truncate_chars(&recv, 10))
            }
            None => "Follow-up: no answer received after this email so far.".into(),
        };
    }
    let nxt: Option<String> = conn.query_row(
        "SELECT received FROM messages WHERE thread_key = ?1 AND folder = ?2 AND received >= ?3 AND id <> ?4 ORDER BY received LIMIT 1",
        params![tk, SENT_FOLDER, received, id], |r| r.get(0)).ok();
    match nxt {
        Some(recv) => format!("Reply: you replied on {}.", text::truncate_chars(&recv, 10)),
        None => "Reply: no reply from you found after this email.".into(),
    }
}

fn newest_received(conn: &Connection) -> Option<String> {
    conn.query_row("SELECT MAX(received) FROM messages", [], |r| r.get(0)).ok().flatten()
}

fn citation_label(source: &Value) -> String {
    let subject = source["subject"].as_str().unwrap_or("").split_whitespace().collect::<Vec<_>>().join(" ");
    let subject = if subject.is_empty() { "no subject".to_string() } else { subject };
    let sender = source["from_name"].as_str().unwrap_or("").split_whitespace().collect::<Vec<_>>().join(" ");
    let label = if sender.is_empty() { subject } else { format!("{subject} — {sender}") };
    if label.chars().count() <= 90 { label } else { format!("{}…", text::truncate_chars(&label, 89).trim_end()) }
}

fn label_citations(answer: &str, sources: Vec<Value>) -> (String, Vec<Value>) {
    let re = Regex::new(r"\[(\d+)\]").unwrap();
    let mut order: Vec<usize> = Vec::new();
    let mut seen = HashSet::new();
    for c in re.captures_iter(answer) {
        if let Ok(n) = c[1].parse::<usize>() {
            if n >= 1 && n <= sources.len() && seen.insert(n) { order.push(n); }
        }
    }
    if order.is_empty() { return (answer.to_string(), sources); }
    let mut labels: HashMap<usize, String> = HashMap::new();
    for &old in &order { labels.insert(old, citation_label(&sources[old - 1])); }
    let mut renumber: HashMap<usize, usize> = HashMap::new();
    for (new_idx, &old) in order.iter().enumerate() { renumber.insert(old, new_idx + 1); }
    let out = re.replace_all(answer, |caps: &regex::Captures| {
        let old: usize = caps[1].parse().unwrap_or(0);
        match renumber.get(&old) {
            Some(new_idx) => format!("[{new_idx} — {}]", labels.get(&old).cloned().unwrap_or_default()),
            None => caps[0].to_string(),
        }
    }).to_string();
    let new_sources = order.iter().map(|&old| sources[old - 1].clone()).collect();
    (out, new_sources)
}

fn build_passages(rows: &[Value], notes: &HashMap<i64, String>, mut budget: i64) -> (String, Vec<Value>) {
    let mut sources = Vec::new();
    let mut passages = Vec::new();
    for (i, r) in rows.iter().enumerate() {
        if budget <= 0 { break; }
        let body = r["body_text"].as_str().unwrap_or("").trim().to_string();
        let excerpt_full = format!("{} … {}", r["ctx"].as_str().unwrap_or(""), body);
        let mut excerpt = text::truncate_chars(&excerpt_full, 800);
        let mut header = vec![format!("[{}] From: {}", i + 1, r["from_addr"].as_str().unwrap_or(""))];
        if let Some(to) = r["to_cc"].as_str().filter(|s| !s.is_empty()) {
            let truncated = text::truncate_chars(to, 90);
            header.push(format!("To: {truncated}{}", if to.chars().count() > 90 { "…" } else { "" }));
        }
        header.push(format!("Date: {}", r["received"].as_str().unwrap_or("")));
        header.push(format!("Subject: {}", r["subject"].as_str().unwrap_or("")));
        if let Some(names) = r.get("att_names").and_then(|v| v.as_str()).filter(|s| !s.is_empty()) {
            let truncated = text::truncate_chars(names, 110);
            header.push(format!("Attachments: {truncated}{}", if names.chars().count() > 110 { "…" } else { "" }));
        }
        if let Some(note) = notes.get(&r["id"].as_i64().unwrap_or(0)).filter(|s| !s.is_empty()) {
            header.push(note.clone());
        }
        let head = header.join("\n");
        let head_len = head.chars().count() as i64;
        let exc_len = excerpt.chars().count() as i64;
        if head_len + 1 + exc_len > budget {
            let allowed = (budget - head_len - 1).max(0) as usize;
            excerpt = text::truncate_chars(&excerpt, allowed);
        }
        budget -= head_len + 1 + excerpt.chars().count() as i64;
        passages.push(format!("{head}\nExcerpt:\n{excerpt}"));
        sources.push(json!({"id": r["id"], "received": r["received"], "from_name": r["from_name"], "subject": r["subject"]}));
    }
    (passages.join("\n\n---\n\n"), sources)
}

async fn ask_question(client: &reqwest::Client, question: &str) -> Result<(String, Vec<Value>), String> {
    let window = temporal_window(question);
    let conn = match db::connect(DEFAULT_DB) { Ok(c) => c, Err(e) => return Err(format!("answer backend failed: {e}")) };
    let mut rows = fts_rows(&conn, question, &window);
    let (emails, terms) = ask_terms(question);
    let (mut facts, fact_rows) = count_facts(&conn, question, &emails, &terms, &window);
    let (att_facts, att_rows) = attachment_facts(&conn, question, &terms, &window);
    if !att_facts.is_empty() { facts = format!("{facts} {att_facts}").trim().to_string(); }
    let mut answer_set = att_rows; answer_set.extend(fact_rows);
    if !answer_set.is_empty() {
        let have: HashSet<i64> = answer_set.iter().filter_map(|r| r["id"].as_i64()).collect();
        let mut merged = answer_set;
        merged.extend(rows.into_iter().filter(|r| !have.contains(&r["id"].as_i64().unwrap_or(0))));
        rows = merged;
    }
    rows.truncate(16);
    let mut empty_window = false;
    if rows.is_empty() {
        if let Some((s, e)) = &window {
            rows = query_collect(&conn, "SELECT id, folder, thread_key, received, from_name, from_addr, subject, to_cc, body_text, '' AS ctx FROM messages WHERE received >= ?1 AND received < ?2 ORDER BY received DESC LIMIT 8", params![s, e], |r| row_msg(r, true));
            empty_window = rows.is_empty();
        } else {
            rows = query_collect(&conn, "SELECT id, folder, thread_key, received, from_name, from_addr, subject, to_cc, body_text, '' AS ctx FROM messages ORDER BY received DESC LIMIT 8", [], |r| row_msg(r, true));
        }
    }
    let notes: HashMap<i64, String> = rows.iter().map(|r| (r["id"].as_i64().unwrap_or(0), reply_note(&conn, r))).collect();
    if empty_window {
        let (s, e) = window.clone().unwrap();
        let newest = newest_received(&conn);
        let when = newest.map(|n| format!(" The newest mail in the archive is from {n}.")).unwrap_or_default();
        return Ok((format!("No email was received in the requested date window ({s} through {e}, end exclusive).{when}"), vec![]));
    }
    if rows.is_empty() {
        let newest = newest_received(&conn);
        let hint = newest.map(|n| format!(" (newest mail in the archive: {n})")).unwrap_or_default();
        return Ok((format!("No emails matched this question{hint}. Try rephrasing without a date word."), vec![]));
    }
    facts = facts.trim().to_string();
    let (mut context, mut sources) = build_passages(&rows, &notes, 3200);
    let mut tail = format!("Question: {question}\n\n/no_think\nAnswer:");
    if !facts.is_empty() {
        tail = format!("Note — facts computed from the mail index (authoritative; the excerpts above are only a sample): {facts}\nBegin your answer by stating these totals before listing examples.\n\n{tail}");
    }
    let system = "You are a mail assistant. Answer the user's question using only the provided email excerpts. Cite sources as [1], [2] etc. Each excerpt carries From/To/Date/Subject and, where known, a 'Reply:' or 'Follow-up:' line stating whether the thread was answered — use those lines for questions about replies. When the context contains facts 'computed from the mail index', those numbers are authoritative: state them in your answer and make clear the excerpts show only a sample when the facts say there are more. If the excerpts do not contain the answer, say so plainly.";
    let attempts = [3200i64, 1600, 800];
    let mut answer: Option<String> = None;
    for (idx, attempt) in attempts.iter().enumerate() {
        let payload = json!({
            "model": "NPU/Qwen3-8B:W4A16",
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": format!("Emails:\n{context}\n\n{tail}")}
            ],
            "temperature": 0.0, "max_tokens": 800
        });
        let resp = match client.post(format!("{GATEWAY}/v1/chat/completions")).timeout(Duration::from_secs(180)).json(&payload).send().await {
            Ok(r) => r,
            Err(e) => return Err(format!("answer backend failed: {e}")),
        };
        let status = resp.status();
        let text = resp.text().await.unwrap_or_default();
        if !status.is_success() {
            let detail: String = text.chars().take(200).collect();
            if detail.contains("context_length") && *attempt > 800 {
                let (c, s) = build_passages(&rows, &notes, attempt / 2);
                context = c; sources = s;
                continue;
            }
            return Err(format!("answer backend failed: HTTP {} — {detail}", status.as_u16()));
        }
        let data: Value = match serde_json::from_str(&text) { Ok(v) => v, Err(e) => return Err(format!("answer backend failed: {e}")) };
        let content = data["choices"][0]["message"]["content"].as_str().unwrap_or("").to_string();
        answer = Some(text::strip_think(&content));
        let _ = idx;
        break;
    }
    let Some(answer) = answer.filter(|a| !a.is_empty()) else {
        return Ok(("The answer model returned an empty response. Please try again.".into(), vec![]));
    };
    Ok(label_citations(&answer, sources))
}

// ---------------- translation / summary ----------------
async fn translate_message(client: &reqwest::Client, cfg: &Config, msg_id: i64, target_lang: &str) -> Result<Value, String> {
    let target = target_lang.to_lowercase();
    let language = match target.as_str() { "en" => "English", "pl" => "Polish", "cs" => "Czech", _ => return Err(format!("unsupported target_lang {target_lang:?} (use en, pl or cs)")) };
    let settings = cfg.llm.translate.clone();
    let conn = db::connect(DEFAULT_DB).map_err(|e| e.to_string())?;
    if let Ok(cached) = conn.query_row("SELECT subject, body FROM translations WHERE msg_rowid = ?1 AND lang = ?2", params![msg_id, target], |r| Ok((r.get::<_, Option<String>>(0)?, r.get::<_, Option<String>>(1)?))) {
        return Ok(json!({"lang": target, "subject": cached.0, "body": cached.1, "cached": true}));
    }
    let msg: Option<(String, String)> = conn.query_row("SELECT subject, body_text FROM messages WHERE id = ?1", params![msg_id], |r| Ok((r.get::<_, Option<String>>(0)?.unwrap_or_default(), r.get::<_, Option<String>>(1)?.unwrap_or_default()))).ok();
    let Some((subject, body_text)) = msg else { return Ok(Value::Null); };
    let (source_lang, _scores) = text::detect_language(&format!("{subject}\n{body_text}"), cfg.detection.threshold, cfg.detection.margin);
    if source_lang == target {
        return Ok(json!({"lang": target, "subject": subject, "body": body_text, "cached": false, "source_lang": source_lang, "already": true}));
    }
    let subj_marker = format!("SUBJECT_{}", target.to_uppercase());
    let body_marker = format!("BODY_{}", target.to_uppercase());
    let payload = json!({
        "model": settings.model,
        "messages": [{"role": "user", "content": format!(
            "Subject: {subject}\n\nBody:\n{}\n\nTranslate this email to {language}. Reply in exactly this format:\n{subj_marker}: <translated subject>\n{body_marker}:\n<translated body>",
            text::truncate_chars(&body_text, settings.max_body_chars))}],
        "temperature": settings.temperature,
        "top_p": settings.top_p,
        "top_k": settings.top_k,
        "repetition_penalty": settings.repetition_penalty,
        "max_tokens": settings.max_tokens
    });
    let resp = client.post(format!("{}/v1/chat/completions", settings.url)).timeout(Duration::from_secs(180)).json(&payload).send().await
        .map_err(|e| format!("translation backend failed: {e}"))?;
    let status = resp.status();
    let text = resp.text().await.map_err(|e| format!("translation backend failed: {e}"))?;
    if !status.is_success() { return Err(format!("translation backend failed: HTTP {}", status.as_u16())); }
    let data: Value = serde_json::from_str(&text).map_err(|e| format!("translation backend failed: {e}"))?;
    let content = data["choices"][0]["message"]["content"].as_str().unwrap_or("").trim().to_string();
    let content = strip_think_regex(&content);
    let mut subject_t = subject.clone();
    let mut body_t = content.clone();
    let subj_re = RegexBuilder::new(&format!(r"(?i)\b{}\s*:\s*", regex::escape(&subj_marker))).build().unwrap();
    let body_re = RegexBuilder::new(&format!(r"(?i)\b{}\s*:\s*", regex::escape(&body_marker))).build().unwrap();
    let sm = subj_re.find(&content);
    let bm = body_re.find(&content);
    if let (Some(s), Some(b)) = (sm, bm) {
        if b.start() > s.end() {
            subject_t = content[s.end()..b.start()].split_whitespace().collect::<Vec<_>>().join(" ");
            body_t = content[b.end()..].trim().to_string();
        }
    } else if let Some(s) = sm {
        subject_t = content[s.end()..].split_whitespace().collect::<Vec<_>>().join(" ");
    } else if let Some(b) = bm {
        body_t = content[b.end()..].trim().to_string();
    }
    conn.execute("INSERT OR REPLACE INTO translations (msg_rowid, lang, subject, body) VALUES (?1, ?2, ?3, ?4)", params![msg_id, target, subject_t, body_t]).map_err(|e| e.to_string())?;
    Ok(json!({"lang": target, "subject": subject_t, "body": body_t, "cached": false, "source_lang": source_lang}))
}

fn strip_think_regex(content: &str) -> String {
    Regex::new(r"(?s)<\s*think\s*>.*?(?:<\s*/\s*think\s*>|$)").unwrap().replace_all(content, "").trim().to_string()
}

async fn summarize_message(client: &reqwest::Client, msg_id: i64) -> Result<Value, String> {
    let conn = db::connect(DEFAULT_DB).map_err(|e| e.to_string())?;
    let cached: Option<String> = conn.query_row("SELECT summary FROM classify WHERE msg_rowid = ?1", params![msg_id], |r| r.get::<_, Option<String>>(0)).ok().flatten();
    if let Some(s) = cached.filter(|s| !s.is_empty()) {
        return Ok(json!({"summary": s, "cached": true}));
    }
    let msg: Option<(String, String)> = conn.query_row("SELECT subject, body_text FROM messages WHERE id = ?1", params![msg_id], |r| Ok((r.get::<_, Option<String>>(0)?.unwrap_or_default(), r.get::<_, Option<String>>(1)?.unwrap_or_default()))).ok();
    let Some((subject, body_text)) = msg else { return Ok(Value::Null); };
    let payload = json!({
        "model": "NPU/Qwen3-8B:W4A16",
        "messages": [
            {"role": "system", "content": "You summarize emails in one short sentence."},
            {"role": "user", "content": format!("Subject: {subject}\n\n{}\n\n/no_think\nSummarize this email in one short sentence (max 25 words): what it asks, announces or requires. Reply with the sentence only.", text::truncate_chars(&body_text, 4000))}
        ],
        "temperature": 0.0, "max_tokens": 80
    });
    let resp = client.post(format!("{GATEWAY}/v1/chat/completions")).timeout(Duration::from_secs(180)).json(&payload).send().await
        .map_err(|e| format!("summary backend failed: {e}"))?;
    let status = resp.status();
    let text = resp.text().await.map_err(|e| format!("summary backend failed: {e}"))?;
    if !status.is_success() { return Err(format!("summary backend failed: HTTP {}", status.as_u16())); }
    let data: Value = serde_json::from_str(&text).map_err(|e| format!("summary backend failed: {e}"))?;
    let content = data["choices"][0]["message"]["content"].as_str().unwrap_or("").trim().to_string();
    let summary = strip_think_regex(&content);
    if summary.is_empty() { return Err("the summary model returned an empty response".into()); }
    conn.execute("INSERT INTO classify (msg_rowid, summary, judged_at) VALUES (?1, ?2, datetime('now')) ON CONFLICT(msg_rowid) DO UPDATE SET summary = excluded.summary", params![msg_id, summary]).map_err(|e| e.to_string())?;
    Ok(json!({"summary": summary, "cached": false}))
}

// ---------------- IMAP actions ----------------
fn without_flagged(flags: &str) -> String {
    flags.replace('\\', " ").split_whitespace().filter(|t| !t.eq_ignore_ascii_case("flagged")).map(|t| format!("\\{t}")).collect::<Vec<_>>().join(" ")
}

fn mark_done_sync(ids: Vec<i64>) -> Value {
    let mut ids: Vec<i64> = ids.into_iter().collect::<HashSet<_>>().into_iter().collect();
    ids.sort_unstable();
    if ids.is_empty() { return json!({"error": "msg_ids (non-empty list of integers) required"}); }
    let conn = match db::connect(DEFAULT_DB) { Ok(c) => c, Err(e) => return json!({"error": e.to_string()}) };
    let mut rows: Vec<(i64, String, u32, String)> = Vec::new();
    for id in &ids {
        if let Ok(r) = conn.query_row("SELECT id, folder, uid, flags FROM messages WHERE id = ?1", params![id], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?, r.get::<_, u32>(2)?, r.get::<_, Option<String>>(3)?.unwrap_or_default()))) { rows.push(r); }
    }
    if rows.is_empty() { return json!({"error": "no matching messages"}); }
    let cfg = Config::load_default();
    let mut client = match imap::connect(&cfg) { Ok(c) => c, Err(e) => return json!({"error": format!("IMAP connection failed: {e}")}) };
    let mut by_folder: HashMap<String, Vec<(i64, u32, String)>> = HashMap::new();
    for (id, folder, uid, flags) in rows { by_folder.entry(folder).or_default().push((id, uid, flags)); }
    let mut done = Vec::new();
    let mut errors = Vec::new();
    for (folder, items) in by_folder {
        if let Err(_) = imap::select(&mut client, &folder, false) { errors.push(format!("{folder}: select failed")); continue; }
        for (id, uid, flags) in items {
            match imap::set_flag(&mut client, uid, false) {
                Ok(_) => done.push((id, flags)),
                Err(_) => errors.push(format!("{folder} uid {uid}: STORE failed")),
            }
        }
    }
    let _ = client.logout();
    for (id, flags) in &done {
        let _ = conn.execute("UPDATE messages SET flags = ?1, status = 'archived' WHERE id = ?2", params![without_flagged(flags), id]);
    }
    json!({"done": done.len(), "errors": errors})
}

fn flag_messages_sync(ids: Vec<i64>) -> Value {
    let mut ids: Vec<i64> = ids.into_iter().collect::<HashSet<_>>().into_iter().collect();
    ids.sort_unstable();
    if ids.is_empty() { return json!({"error": "msg_ids (non-empty list of integers) required"}); }
    let conn = match db::connect(DEFAULT_DB) { Ok(c) => c, Err(e) => return json!({"error": e.to_string()}) };
    let mut rows: Vec<(i64, String, u32)> = Vec::new();
    for id in &ids {
        if let Ok(r) = conn.query_row("SELECT id, folder, uid FROM messages WHERE id = ?1", params![id], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?, r.get::<_, u32>(2)?))) { rows.push(r); }
    }
    if rows.is_empty() { return json!({"error": "no matching messages"}); }
    let cfg = Config::load_default();
    let mut client = match imap::connect(&cfg) { Ok(c) => c, Err(e) => return json!({"error": format!("IMAP connection failed: {e}")}) };
    let mut by_folder: HashMap<String, Vec<(i64, u32)>> = HashMap::new();
    for (id, folder, uid) in rows { by_folder.entry(folder).or_default().push((id, uid)); }
    let mut flagged: Vec<(i64, String)> = Vec::new();
    let mut errors = Vec::new();
    for (folder, items) in by_folder {
        if imap::select(&mut client, &folder, false).is_err() { errors.push(format!("{folder}: select failed")); continue; }
        for (id, uid) in items {
            if imap::set_flag(&mut client, uid, true).is_err() {
                errors.push(format!("{folder} uid {uid}: STORE failed"));
                continue;
            }
            match imap::fetch_flags(&mut client, uid) {
                Ok(Some(flags)) if flags.to_lowercase().contains("\\flagged") => flagged.push((id, flags)),
                _ => errors.push(format!("{folder} uid {uid}: flag not confirmed")),
            }
        }
    }
    let _ = client.logout();
    for (id, flags) in &flagged {
        let _ = conn.execute("UPDATE messages SET flags = ?1 WHERE id = ?2", params![flags, id]);
        let _ = conn.execute("UPDATE classify SET dismissed = 0 WHERE msg_rowid = ?1", params![id]);
    }
    json!({"flagged": flagged.len(), "errors": errors})
}

fn dismiss_proposals_sync(ids: Vec<i64>) -> Value {
    let mut ids: Vec<i64> = ids.into_iter().collect::<HashSet<_>>().into_iter().collect();
    ids.sort_unstable();
    if ids.is_empty() { return json!({"error": "msg_ids (non-empty list of integers) required"}); }
    let conn = match db::connect(DEFAULT_DB) { Ok(c) => c, Err(e) => return json!({"error": e.to_string()}) };
    let mut dismissed = 0;
    for id in ids {
        if conn.execute("INSERT INTO classify (msg_rowid, dismissed) VALUES (?1, 1) ON CONFLICT(msg_rowid) DO UPDATE SET dismissed = 1", params![id]).is_ok() { dismissed += 1; }
    }
    json!({"dismissed": dismissed})
}

fn decode_attachment(payload: &[u8], encoding: &str) -> Vec<u8> {
    match encoding.to_lowercase().as_str() {
        "base64" => {
            use base64::Engine;
            let cleaned: Vec<u8> = payload.iter().copied().filter(|b| !b.is_ascii_whitespace()).collect();
            base64::engine::general_purpose::STANDARD.decode(&cleaned).unwrap_or_else(|_| payload.to_vec())
        }
        "quoted-printable" => {
            let mut out = Vec::new();
            let mut i = 0;
            while i < payload.len() {
                if payload[i] == b'=' {
                    if i + 2 < payload.len() && payload[i + 1] == b'\r' && payload[i + 2] == b'\n' { i += 3; continue; }
                    if i + 1 < payload.len() && payload[i + 1] == b'\n' { i += 2; continue; }
                    if i + 2 < payload.len() {
                        let hex = [payload[i + 1], payload[i + 2]];
                        if let Ok(s) = std::str::from_utf8(&hex) {
                            if let Ok(v) = u8::from_str_radix(s, 16) { out.push(v); i += 3; continue; }
                        }
                    }
                }
                out.push(payload[i]); i += 1;
            }
            out
        }
        _ => payload.to_vec(),
    }
}

fn fetch_attachment_sync(att_id: i64) -> Option<Value> {
    let conn = db::connect(DEFAULT_DB).ok()?;
    let row: Option<(String, String, String, String, String, u32)> = conn.query_row(
        "SELECT a.part_key, a.filename, a.content_type, a.encoding, m.folder, m.uid FROM attachments a JOIN messages m ON m.id = a.msg_rowid WHERE a.id = ?1",
        params![att_id], |r| Ok((r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?.unwrap_or_default(), r.get::<_, Option<String>>(2)?.unwrap_or_default(), r.get::<_, Option<String>>(3)?.unwrap_or_default(), r.get::<_, String>(4)?, r.get::<_, u32>(5)?))).ok();
    let Some((part_key, filename, content_type, encoding, folder, uid)) = row else { return None; };
    let cfg = Config::load_default();
    let mut client = match imap::connect(&cfg) { Ok(c) => c, Err(e) => return Some(json!({"error": format!("IMAP connection failed: {e}")})) };
    if imap::select(&mut client, &folder, true).is_err() { return Some(json!({"error": format!("cannot open folder {folder}")})); }
    let part = match imap::fetch_part(&mut client, uid, &part_key) {
        Ok(Some(p)) => p,
        _ => { let _ = client.logout(); return Some(json!({"error": "attachment part not found on the server"})); }
    };
    let _ = client.logout();
    if part.is_empty() { return Some(json!({"error": "empty attachment"})); }
    if part.len() > MAX_ATTACHMENT_BYTES * 2 { return Some(json!({"error": "attachment too large to download here"})); }
    let data = decode_attachment(&part, &encoding);
    use base64::Engine;
    Some(json!({"filename": if filename.is_empty() { "attachment".into() } else { filename },
        "content_type": if content_type.is_empty() { "application/octet-stream".into() } else { content_type },
        "data": base64::engine::general_purpose::STANDARD.encode(data)}))
}

fn open_in_outlook_sync(msg_id: i64) -> Option<Value> {
    let conn = db::connect(DEFAULT_DB).ok()?;
    let subject: Option<String> = conn.query_row("SELECT subject FROM messages WHERE id = ?1", params![msg_id], |r| r.get::<_, Option<String>>(0)).ok().flatten();
    let Some(subject) = subject else { return None; };
    let cleaned = text::clean_subject(&subject);
    let query = if cleaned.is_empty() { " ".to_string() } else { cleaned };
    let mut clipboard = false;
    let ps_exe = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe";
    if std::path::Path::new(ps_exe).exists() {
        use base64::Engine;
        let encoded = base64::engine::general_purpose::STANDARD.encode(query.as_bytes());
        let ps = format!("[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded}')) | Set-Clipboard");
        if let Ok(out) = std::process::Command::new(ps_exe).args(["-NoProfile", "-Command", &ps]).output() {
            clipboard = out.status.success();
        }
    }
    let cmd = "/mnt/c/Windows/System32/cmd.exe";
    if !std::path::Path::new(cmd).exists() {
        return Some(json!({"error": "cmd.exe is not reachable from WSL (interop disabled)"}));
    }
    match std::process::Command::new(cmd).args(["/c", "start", "", "ms-outlook:"]).output() {
        Err(e) => Some(json!({"error": format!("launch failed: {e}")})),
        Ok(out) if !out.status.success() => {
            let stderr = String::from_utf8_lossy(&out.stderr);
            let tail: String = stderr.trim().chars().rev().take(200).collect::<Vec<_>>().into_iter().rev().collect();
            Some(json!({"error": format!("launch failed (exit {}): {tail}", out.status.code().unwrap_or(-1))}))
        }
        Ok(_) => Some(json!({"opened": true, "method": "ms-outlook", "query": query, "clipboard": clipboard})),
    }
}

// ---------------- update worker / judge probe ----------------
#[derive(Clone)]
struct UpdateState {
    running: bool,
    phase: String,
    ok: Option<bool>,
    output: String,
    started: Option<f64>,
    finished: Option<f64>,
    progress_done: i64,
    progress_total: Option<i64>,
    judge_last: Option<String>,
    judged_now: i64,
}
impl Default for UpdateState {
    fn default() -> Self {
        Self { running: false, phase: String::new(), ok: None, output: String::new(), started: None, finished: None,
            progress_done: 0, progress_total: None, judge_last: None, judged_now: 0 }
    }
}
impl UpdateState {
    fn to_json(&self) -> Value {
        json!({"running": self.running, "phase": self.phase, "ok": self.ok, "output": self.output,
            "started": self.started, "finished": self.finished,
            "progress": {"done": self.progress_done, "total": self.progress_total},
            "judge_last": self.judge_last, "judged_now": self.judged_now})
    }
    fn push_output(&mut self, line: &str) {
        if !self.output.is_empty() { self.output.push('\n'); }
        self.output.push_str(line);
        if self.output.chars().count() > 4000 {
            let chars: Vec<char> = self.output.chars().collect();
            self.output = chars[chars.len() - 4000..].iter().collect();
        }
    }
}
#[derive(Clone)]
struct JudgeProbe { ts: f64, up: bool, detail: String }
impl Default for JudgeProbe {
    fn default() -> Self { Self { ts: 0.0, up: false, detail: "unknown".into() } }
}
struct AppState {
    client: reqwest::Client,
    update: Arc<Mutex<UpdateState>>,
    judge_probe: Arc<Mutex<JudgeProbe>>,
    update_lock: Arc<tokio::sync::Mutex<()>>,
}

async fn judge_backend_up(state: &AppState, max_age: f64) -> bool {
    let now = now_secs();
    {
        let p = state.judge_probe.lock().unwrap();
        if now - p.ts < max_age { return p.up; }
    }
    let decide_model = std::env::var("JUDGE_DECIDE_MODEL").unwrap_or_else(|_| "LiquidAI/d1-2B-GGUF:Q4_0".into());
    let (up, detail) = match state.client.get(format!("{GATEWAY}/v1/models")).timeout(Duration::from_secs(2)).send().await {
        Ok(resp) => match resp.json::<Value>().await {
            Ok(v) => {
                let ids: Vec<String> = v["data"].as_array().map(|a| a.iter().filter_map(|m| m["id"].as_str().map(|s| s.to_string())).collect()).unwrap_or_default();
                if ids.iter().any(|i| i == JUDGE_MODEL) {
                    (true, "ok (GPU judge)".to_string())
                } else if ids.iter().any(|i| i == &decide_model || i.starts_with("LiquidAI/d1-")) {
                    (true, "ok (NPU decision lane)".to_string())
                } else {
                    (false, format!("neither {JUDGE_MODEL} nor the d1 decision model is available"))
                }
            }
            Err(e) => (false, format!("gateway unreachable ({e})")),
        },
        Err(e) => (false, format!("gateway unreachable ({e})")),
    };
    let mut p = state.judge_probe.lock().unwrap();
    p.ts = now_secs(); p.up = up; p.detail = detail;
    up
}

async fn judge_status(state: &AppState) -> Value {
    let up = judge_backend_up(state, 10.0).await;
    let pending = db::connect(DEFAULT_DB).map(|c| judge::pending_count(&c)).unwrap_or(0);
    let (u, detail) = { let p = state.judge_probe.lock().unwrap(); (p.detail.clone(), p.detail.clone()) };
    let (last_result, judged_now) = { let u = state.update.lock().unwrap(); (u.judge_last.clone(), u.judged_now) };
    let _ = u;
    json!({"pending": pending, "backend_up": up, "detail": detail, "last_result": last_result, "judged_now": judged_now})
}

fn start_update(state: Arc<AppState>) -> bool {
    {
        let mut u = state.update.lock().unwrap();
        if u.running { return false; }
        u.running = true; u.phase = "ingest".into(); u.ok = None; u.output.clear();
        u.started = Some(now_secs()); u.finished = None;
        u.progress_done = 0; u.progress_total = None; u.judge_last = None; u.judged_now = 0;
    }
    tokio::spawn(async move {
        let mut out: Vec<String> = Vec::new();
        let mut step_ok = true;
        // ingest
        let ingest_res = tokio::task::spawn_blocking(|| crate::ingest::run_ingest(DEFAULT_CONFIG, "INBOX,INBOX/Sent", 0, false)).await;
        match ingest_res {
            Ok(Ok(())) => out.push("ingest: ok".into()),
            Ok(Err(e)) => { step_ok = false; out.push(format!("ingest failed: {e}")); }
            Err(e) => { step_ok = false; out.push(format!("ingest failed: {e}")); }
        }
        if step_ok {
            if judge_backend_up(&state, 10.0).await {
                {
                    let mut u = state.update.lock().unwrap(); u.phase = "judge".into();
                }
                let st = state.clone();
                let res = judge::run_judge_with(JUDGE_BATCH, None, false, move |line| {
                    let mut u = st.update.lock().unwrap();
                    if let Some(rest) = line.strip_prefix("total=") {
                        if let Some(total) = rest.split_whitespace().next().and_then(|t| t.parse::<i64>().ok()) {
                            u.progress_done = 0; u.progress_total = Some(total);
                        }
                    } else if let Some(rest) = line.strip_prefix("done=") {
                        if let Some(done) = rest.split('|').next().and_then(|t| t.trim().parse::<i64>().ok()) {
                            u.progress_done = done; u.judged_now = done;
                        }
                    }
                    u.push_output(line);
                }).await;
                match res {
                    Ok(()) => { let mut u = state.update.lock().unwrap(); u.judge_last = Some("ran".into()); out.push("judge: ok".into()); }
                    Err(e) => { let mut u = state.update.lock().unwrap(); u.judge_last = Some("failed".into()); step_ok = false; out.push(format!("judge failed: {e}")); }
                }
            } else {
                let mut u = state.update.lock().unwrap(); u.judge_last = Some("skipped".into());
                out.push("judge skipped: judge model not available".into());
            }
            if step_ok {
                {
                    let mut u = state.update.lock().unwrap(); u.phase = "todos".into();
                }
                let st = state.clone();
                match crate::todos::run_todos_with(25, move |line| { st.update.lock().unwrap().push_output(line); }).await {
                    Ok(()) => out.push("todos: ok".into()),
                    Err(e) => out.push(format!("todos skipped: {e}")),
                }
                {
                    let mut u = state.update.lock().unwrap(); u.phase = "summaries".into();
                }
                match run_summaries(&state, 20).await {
                    Ok(()) => out.push("summaries: ok".into()),
                    Err(e) => out.push(format!("summaries skipped: {e}")),
                }
            }
        }
        let mut u = state.update.lock().unwrap();
        u.ok = Some(step_ok);
        for line in out { u.push_output(&line); }
        u.running = false;
        u.finished = Some(now_secs());
    });
    true
}

async fn run_summaries(state: &AppState, limit: usize) -> Result<(), String> {
    let conn = db::open_initialized(DEFAULT_DB).map_err(|e| e.to_string())?;
    let rows: Vec<Value> = proposal_rows(&conn).into_iter().filter(|m| m["summary"].is_null() || m["summary"].as_str() == Some("")).take(limit).collect();
    if rows.is_empty() { return Ok(()); }
    let mut done = 0;
    for m in rows {
        let id = m["id"].as_i64().unwrap_or(0);
        match summarize_message(&state.client, id).await {
            Ok(Value::Null) | Err(_) => break,
            Ok(v) if v.get("error").is_some() => break,
            Ok(v) => {
                done += 1;
                let s = v["summary"].as_str().unwrap_or("").to_string();
                state.update.lock().unwrap().push_output(&format!("{id} => {}", text::truncate_chars(&s, 120)));
            }
        }
    }
    state.update.lock().unwrap().push_output(&format!("SUMMARIES: {done}"));
    Ok(())
}

// ---------------- handlers ----------------
fn api_get_allowed(headers: &HeaderMap) -> Option<Response> {
    if !api_request_allowed(headers) { return Some(error_json(403, "forbidden host or origin")); }
    None
}

async fn api_kpis(State(st): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if let Some(r) = api_get_allowed(&headers) { return r; }
    let mut v = db::connect(DEFAULT_DB).map(|c| get_kpis_sync(&c)).unwrap_or_else(|e| json!({"error": e.to_string()}));
    v["judge"] = judge_status(&st).await;
    json_resp(200, &v)
}
async fn api_todos(State(_st): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if let Some(r) = api_get_allowed(&headers) { return r; }
    match db::connect(DEFAULT_DB) { Ok(c) => json_resp(200, &get_todos_sync(&c)), Err(e) => error_json(500, &e.to_string()) }
}
async fn api_proposals(State(_st): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if let Some(r) = api_get_allowed(&headers) { return r; }
    match db::connect(DEFAULT_DB) { Ok(c) => json_resp(200, &get_proposals_sync(&c)), Err(e) => error_json(500, &e.to_string()) }
}
async fn api_search(State(_st): State<Arc<AppState>>, headers: HeaderMap, Query(qs): Query<HashMap<String, String>>) -> Response {
    if let Some(r) = api_get_allowed(&headers) { return r; }
    let q = qs.get("q").map(|s| s.trim().to_string()).unwrap_or_default();
    if q.is_empty() { return error_json(400, "q parameter required"); }
    match db::connect(DEFAULT_DB) {
        Ok(c) => { let v = search_messages(&c, &q); let code = if v.get("error").is_some() { 400 } else { 200 }; json_resp(code, &v) }
        Err(e) => error_json(500, &e.to_string()),
    }
}
async fn api_ask(State(st): State<Arc<AppState>>, headers: HeaderMap, Query(qs): Query<HashMap<String, String>>) -> Response {
    if let Some(r) = api_get_allowed(&headers) { return r; }
    let q = qs.get("q").map(|s| s.trim().to_string()).unwrap_or_default();
    if q.is_empty() { return error_json(400, "q parameter required"); }
    match ask_question(&st.client, &q).await {
        Ok((answer, sources)) => json_resp(200, &json!({"answer": answer, "sources": sources})),
        Err(e) => json_resp(502, &json!({"error": e})),
    }
}
async fn api_attachment(State(_st): State<Arc<AppState>>, headers: HeaderMap, Query(qs): Query<HashMap<String, String>>) -> Response {
    if let Some(r) = api_get_allowed(&headers) { return r; }
    let att_id = qs.get("id").and_then(|s| s.parse::<i64>().ok()).unwrap_or(0);
    if att_id <= 0 { return error_json(400, "id parameter required"); }
    let result = tokio::task::spawn_blocking(move || fetch_attachment_sync(att_id)).await.ok().flatten();
    let Some(result) = result else { return error_json(404, "attachment not found"); };
    if let Some(err) = result.get("error").and_then(|v| v.as_str()) { return error_json(502, err); }
    use base64::Engine;
    let data = result["data"].as_str().and_then(|s| base64::engine::general_purpose::STANDARD.decode(s).ok()).unwrap_or_default();
    if data.len() > MAX_ATTACHMENT_BYTES { return error_json(413, "attachment too large to download here"); }
    let filename = result["filename"].as_str().unwrap_or("attachment");
    let ascii: String = filename.chars().map(|c| if c.is_ascii_alphanumeric() || "._-".contains(c) { c } else { '_' }).collect();
    let ascii = if ascii.is_empty() { "attachment".to_string() } else { ascii };
    let content_type = result["content_type"].as_str().unwrap_or("application/octet-stream");
    let encoded = urlencoding::encode(filename);
    Response::builder().status(StatusCode::OK)
        .header(header::CONTENT_TYPE, content_type)
        .header(header::CONTENT_DISPOSITION, format!("attachment; filename=\"{ascii}\"; filename*=UTF-8''{encoded}"))
        .header(header::CONTENT_LENGTH, data.len().to_string())
        .header(header::CACHE_CONTROL, "no-store")
        .body(Body::from(data)).unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}
async fn api_update_get(State(st): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if let Some(r) = api_get_allowed(&headers) { return r; }
    let mut v = st.update.lock().unwrap().to_json();
    v["judge"] = judge_status(&st).await;
    json_resp(200, &v)
}

async fn read_json_object(req: Request) -> Result<Map<String, Value>, Response> {
    let body = req.into_body();
    let bytes = match axum::body::to_bytes(body, MAX_REQUEST_BYTES).await {
        Ok(b) => b,
        Err(_) => return Err(error_json(413, "request body too large")),
    };
    let val: Value = if bytes.is_empty() { json!({}) } else {
        match serde_json::from_slice(&bytes) { Ok(v) => v, Err(_) => return Err(error_json(400, "invalid JSON body")) }
    };
    match val { Value::Object(map) => Ok(map), _ => Err(error_json(400, "JSON object required")) }
}

fn post_allowed(headers: &HeaderMap) -> Option<Response> {
    if !api_request_allowed(headers) { return Some(error_json(403, "forbidden host or origin")); }
    let ct = headers.get(header::CONTENT_TYPE).and_then(|v| v.to_str().ok()).unwrap_or("").split(';').next().unwrap_or("").trim().to_lowercase();
    if ct != "application/json" { return Some(error_json(415, "Content-Type application/json required")); }
    None
}

async fn api_update_post(State(st): State<Arc<AppState>>, headers: HeaderMap, req: Request) -> Response {
    if let Some(r) = post_allowed(&headers) { return r; }
    if let Err(r) = read_json_object(req).await { return r; }
    if start_update(st.clone()) {
        json_resp(202, &st.update.lock().unwrap().to_json())
    } else {
        let mut v = st.update.lock().unwrap().to_json();
        v["error"] = json!("update already running");
        json_resp(409, &v)
    }
}
fn msg_ids_from(map: &Map<String, Value>) -> Result<Vec<i64>, Response> {
    let Some(arr) = map.get("msg_ids").and_then(|v| v.as_array()) else { return Err(error_json(400, "msg_ids (list of integers) required")); };
    let mut ids = Vec::new();
    for v in arr {
        match v.as_i64() { Some(n) => ids.push(n), None => return Err(error_json(400, "msg_ids (list of integers) required")) }
    }
    if ids.is_empty() { return Err(error_json(400, "msg_ids (non-empty list of integers) required")); }
    Ok(ids)
}
async fn api_task_done(State(_st): State<Arc<AppState>>, headers: HeaderMap, req: Request) -> Response {
    if let Some(r) = post_allowed(&headers) { return r; }
    let map = match read_json_object(req).await { Ok(m) => m, Err(r) => return r };
    let ids = match msg_ids_from(&map) { Ok(i) => i, Err(r) => return r };
    let res = tokio::task::spawn_blocking(move || mark_done_sync(ids)).await.unwrap_or_else(|e| json!({"error": e.to_string()}));
    let code = if res.get("error").is_some() { 400 } else { 200 };
    json_resp(code, &res)
}
async fn api_task_flag(State(_st): State<Arc<AppState>>, headers: HeaderMap, req: Request) -> Response {
    if let Some(r) = post_allowed(&headers) { return r; }
    let map = match read_json_object(req).await { Ok(m) => m, Err(r) => return r };
    let ids = match msg_ids_from(&map) { Ok(i) => i, Err(r) => return r };
    let res = tokio::task::spawn_blocking(move || flag_messages_sync(ids)).await.unwrap_or_else(|e| json!({"error": e.to_string()}));
    let code = if res.get("error").is_some() { 400 } else { 200 };
    json_resp(code, &res)
}
async fn api_proposal_remove(State(_st): State<Arc<AppState>>, headers: HeaderMap, req: Request) -> Response {
    if let Some(r) = post_allowed(&headers) { return r; }
    let map = match read_json_object(req).await { Ok(m) => m, Err(r) => return r };
    let ids = match msg_ids_from(&map) { Ok(i) => i, Err(r) => return r };
    let res = dismiss_proposals_sync(ids);
    let code = if res.get("error").is_some() { 400 } else { 200 };
    json_resp(code, &res)
}
async fn api_open_outlook(State(_st): State<Arc<AppState>>, headers: HeaderMap, req: Request) -> Response {
    if let Some(r) = post_allowed(&headers) { return r; }
    let map = match read_json_object(req).await { Ok(m) => m, Err(r) => return r };
    let Some(msg_id) = map.get("msg_id").and_then(|v| v.as_i64()) else { return error_json(400, "msg_id (integer) required"); };
    let res = tokio::task::spawn_blocking(move || open_in_outlook_sync(msg_id)).await.ok().flatten();
    match res {
        None => error_json(404, &format!("message {msg_id} not found")),
        Some(v) if v.get("error").is_some() => error_json(502, v["error"].as_str().unwrap_or("error")),
        Some(v) => json_resp(200, &v),
    }
}
async fn api_summarize(State(st): State<Arc<AppState>>, headers: HeaderMap, req: Request) -> Response {
    if let Some(r) = post_allowed(&headers) { return r; }
    let map = match read_json_object(req).await { Ok(m) => m, Err(r) => return r };
    let Some(msg_id) = map.get("msg_id").and_then(|v| v.as_i64()) else { return error_json(400, "msg_id (integer) required"); };
    match summarize_message(&st.client, msg_id).await {
        Ok(Value::Null) => error_json(404, &format!("message {msg_id} not found")),
        Ok(v) => json_resp(200, &v),
        Err(e) => error_json(502, &e),
    }
}
async fn api_translate(State(st): State<Arc<AppState>>, headers: HeaderMap, req: Request) -> Response {
    if let Some(r) = post_allowed(&headers) { return r; }
    let map = match read_json_object(req).await { Ok(m) => m, Err(r) => return r };
    let Some(msg_id) = map.get("msg_id").and_then(|v| v.as_i64()) else { return error_json(400, "msg_id (integer) required"); };
    let target = map.get("target_lang").and_then(|v| v.as_str()).unwrap_or("en").to_string();
    if !matches!(target.to_lowercase().as_str(), "en" | "pl" | "cs") {
        return error_json(400, "target_lang must be one of en, pl, cs");
    }
    let cfg = Config::load_default();
    match translate_message(&st.client, &cfg, msg_id, &target).await {
        Ok(Value::Null) => error_json(404, &format!("message {msg_id} not found")),
        Ok(v) => json_resp(200, &v),
        Err(e) => error_json(502, &e),
    }
}

fn content_type_for(path: &str) -> &'static str {
    match path.rsplit('.').next().unwrap_or("") {
        "html" | "htm" => "text/html",
        "js" => "text/javascript",
        "css" => "text/css",
        "json" => "application/json",
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "svg" => "image/svg+xml",
        "ico" => "image/x-icon",
        _ => "application/octet-stream",
    }
}
async fn static_handler(uri: axum::http::Uri) -> Response {
    let raw_path = uri.path();
    let decoded = urlencoding::decode(raw_path).map(|c| c.into_owned()).unwrap_or_else(|_| raw_path.to_string());
    let rel = decoded.trim_start_matches('/');
    let rel = if rel.is_empty() { "index.html" } else { rel };
    if rel.split('/').any(|p| p == "..") { return StatusCode::NOT_FOUND.into_response(); }
    let path = std::path::Path::new(DEFAULT_STATIC).join(rel);
    let data = if path.is_dir() { match std::fs::read(path.join("index.html")) { Ok(d) => (d, path.join("index.html")), Err(_) => return StatusCode::NOT_FOUND.into_response() } }
        else { match std::fs::read(&path) { Ok(d) => (d, path), Err(_) => return StatusCode::NOT_FOUND.into_response() } };
    let ct = content_type_for(&data.1.to_string_lossy());
    Response::builder().status(StatusCode::OK)
        .header(header::CONTENT_TYPE, ct)
        .header(header::CACHE_CONTROL, "no-store")
        .body(Body::from(data.0)).unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

pub async fn run_summaries_cli(limit: usize) -> Result<(), String> {
    let conn = db::open_initialized(DEFAULT_DB).map_err(|e| e.to_string())?;
    let rows: Vec<Value> = proposal_rows(&conn).into_iter()
        .filter(|m| m["summary"].is_null() || m["summary"].as_str() == Some(""))
        .take(limit).collect();
    if rows.is_empty() { println!("OK"); return Ok(()); }
    let client = reqwest::Client::builder().build().map_err(|e| e.to_string())?;
    let mut done = 0;
    for m in rows {
        let id = m["id"].as_i64().unwrap_or(0);
        match summarize_message(&client, id).await {
            Ok(Value::Null) => { println!("summary failed for {id}: not found"); break; }
            Ok(v) if v.get("error").is_some() => { println!("summary failed for {id}: {v}"); break; }
            Err(e) => { println!("summary failed for {id}: {e}"); break; }
            Ok(v) => {
                done += 1;
                let s = v["summary"].as_str().unwrap_or("").to_string();
                println!("{id} => {}", text::truncate_chars(&s, 120));
            }
        }
    }
    println!("SUMMARIES: {done}");
    println!("OK");
    Ok(())
}

pub async fn run_server() -> Result<(), String> {
    {
        let conn = db::open_initialized(DEFAULT_DB).map_err(|e| e.to_string())?;
        let _ = conn;
    }
    let state = Arc::new(AppState {
        client: reqwest::Client::builder().build().map_err(|e| e.to_string())?,
        update: Arc::new(Mutex::new(UpdateState::default())),
        judge_probe: Arc::new(Mutex::new(JudgeProbe::default())),
        update_lock: Arc::new(tokio::sync::Mutex::new(())),
    });
    let app = Router::new()
        .route("/api/kpis", get(api_kpis))
        .route("/api/todos", get(api_todos))
        .route("/api/proposals", get(api_proposals))
        .route("/api/search", get(api_search))
        .route("/api/ask", get(api_ask))
        .route("/api/attachment", get(api_attachment))
        .route("/api/update", get(api_update_get).post(api_update_post))
        .route("/api/task_done", post(api_task_done))
        .route("/api/task_flag", post(api_task_flag))
        .route("/api/proposal_remove", post(api_proposal_remove))
        .route("/api/open_in_outlook", post(api_open_outlook))
        .route("/api/summarize", post(api_summarize))
        .route("/api/translate", post(api_translate))
        .fallback(static_handler)
        .with_state(state);
    let host = server_host();
    let addr = format!("{host}:8090");
    let listener = tokio::net::TcpListener::bind(&addr).await.map_err(|e| format!("bind {addr}: {e}"))?;
    println!("Serving on {host}:8090");
    axum::serve(listener, app).await.map_err(|e| e.to_string())
}
