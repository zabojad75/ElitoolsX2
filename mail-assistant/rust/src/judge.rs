use crate::config::{Config, GATEWAY};
use crate::db;
use crate::text;
use rusqlite::{params, Connection};
use serde_json::{json, Value};
use std::time::Duration;

pub const JUDGE_MODEL: &str = "tev1-4b";
const SENT_FOLDER: &str = "INBOX/Sent";

#[derive(Debug, Clone)]
pub struct Verdict {
    pub needs_reply: i64,
    pub due: String,
    pub urgency: String,
    pub conf: Option<f64>,
}

fn env_or(name: &str, default: &str) -> String {
    std::env::var(name).unwrap_or_else(|_| default.to_string())
}

fn decide_enabled() -> bool { std::env::var("JUDGE_DECIDE").unwrap_or_else(|_| "1".into()) != "0" }
fn decide_url() -> String { env_or("JUDGE_DECIDE_URL", &format!("{GATEWAY}/v1/decisions")) }
fn decide_model() -> String { env_or("JUDGE_DECIDE_MODEL", "LiquidAI/d1-2B-GGUF:Q4_0") }
fn decide_conf() -> f64 { std::env::var("JUDGE_DECIDE_CONF").ok().and_then(|v| v.parse().ok()).unwrap_or(0.6) }
fn decide_body_chars() -> usize { std::env::var("JUDGE_DECIDE_BODY_CHARS").ok().and_then(|v| v.parse().ok()).unwrap_or(2000) }
const DECIDE_MIN_BODY_CHARS: usize = 250;

pub fn client() -> reqwest::Client {
    reqwest::Client::builder()
        .timeout(Duration::from_secs(900))
        .build()
        .expect("http client")
}

pub async fn chat(client: &reqwest::Client, url: &str, model: &str, messages: Value, temperature: f64, max_tokens: usize, timeout_secs: u64) -> Result<String, String> {
    let payload = json!({
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "chat_template_kwargs": {"enable_thinking": false}
    });
    let resp = client.post(format!("{url}/v1/chat/completions"))
        .timeout(Duration::from_secs(timeout_secs))
        .json(&payload)
        .send().await.map_err(|e| format!("request failed: {e}"))?;
    let status = resp.status();
    let text = resp.text().await.map_err(|e| format!("read failed: {e}"))?;
    if !status.is_success() {
        return Err(format!("HTTP {}: {}", status.as_u16(), text.chars().take(200).collect::<String>()));
    }
    let data: Value = serde_json::from_str(&text).map_err(|e| format!("invalid JSON: {e}"))?;
    Ok(data["choices"][0]["message"]["content"].as_str().unwrap_or("").trim().to_string())
}

async fn model_loaded(client: &reqwest::Client, name: &str) -> bool {
    match client.get(format!("{GATEWAY}/v1/models")).timeout(Duration::from_secs(5)).send().await {
        Ok(r) => match r.json::<Value>().await {
            Ok(v) => v["data"].as_array().map(|arr| arr.iter().any(|m| m["id"].as_str() == Some(name))).unwrap_or(false),
            Err(_) => false,
        },
        Err(_) => false,
    }
}

fn choice(name: &str, instructions: &str, choices: Value) -> Value {
    json!({"name": name, "type": "choice", "instructions": instructions, "choices": choices})
}

fn parse_confidence(v: Option<&Value>) -> Result<f64, String> {
    let Some(v) = v else { return Ok(0.0) };
    if v.is_boolean() { return Err("invalid confidence: boolean".into()); }
    let conf = match v {
        Value::Number(n) => n.as_f64().ok_or_else(|| "invalid confidence".to_string())?,
        Value::String(s) => s.parse::<f64>().map_err(|_| "invalid confidence".to_string())?,
        _ => return Err("invalid confidence".into()),
    };
    if !conf.is_finite() || !(0.0..=1.0).contains(&conf) { return Err(format!("confidence out of range: {v}")); }
    Ok(conf)
}

fn parse_decision(out: &Value) -> Result<Verdict, String> {
    let raw_answers = out.get("answers").and_then(|v| v.as_array()).ok_or("decision response has no answers list")?;
    let find = |name: &str| -> Option<&Value> {
        raw_answers.iter().find(|a| a.get("name").and_then(|n| n.as_str()) == Some(name))
    };
    let nr = find("needs_reply").ok_or("missing needs_reply")?;
    let nr_choice = nr.get("choice").and_then(|v| v.as_str()).unwrap_or("");
    let needs_reply = match nr_choice { "A" => 1, "B" => 0, _ => return Err(format!("invalid needs_reply choice: {nr_choice}")) };
    let due_choice = find("due").and_then(|a| a.get("choice")).and_then(|v| v.as_str()).unwrap_or("");
    let due = match due_choice { "A" => "today", "B" => "week", "C" => "none", _ => return Err(format!("invalid due choice: {due_choice}")) };
    let urg_choice = find("urgency").and_then(|a| a.get("choice")).and_then(|v| v.as_str()).unwrap_or("");
    let urgency = match urg_choice { "A" => "hi", "B" => "md", "C" => "lo", _ => return Err(format!("invalid urgency choice: {urg_choice}")) };
    let conf = parse_confidence(nr.get("confidence"))?;
    Ok(Verdict { needs_reply, due: due.into(), urgency: urgency.into(), conf: Some(conf) })
}

enum DecideFailure { TooLong, Unavailable }

async fn decide(client: &reqwest::Client, state: &str) -> Result<Verdict, DecideFailure> {
    let payload = json!({
        "model": decide_model(),
        "input": state,
        "questions": [
            choice("needs_reply", "Does the recipient need to reply or act?", json!([
                {"value": "A", "description": "Yes, reply or act needed"},
                {"value": "B", "description": "No, informational only"}])),
            choice("due", "When does this email require action by the recipient?", json!([
                {"value": "A", "description": "today"},
                {"value": "B", "description": "this week"},
                {"value": "C", "description": "no deadline"}])),
            choice("urgency", "How urgent is this email?", json!([
                {"value": "A", "description": "high"},
                {"value": "B", "description": "medium"},
                {"value": "C", "description": "low"}])),
        ]
    });
    let resp = match client.post(decide_url()).timeout(Duration::from_secs(60)).json(&payload).send().await {
        Ok(r) => r,
        Err(_) => return Err(DecideFailure::Unavailable),
    };
    let status = resp.status();
    if status.is_client_error() || status.is_server_error() {
        return Err(if status.as_u16() == 400 { DecideFailure::TooLong } else { DecideFailure::Unavailable });
    }
    let out: Value = match resp.json().await { Ok(v) => v, Err(_) => return Err(DecideFailure::Unavailable) };
    parse_decision(&out).map_err(|_| DecideFailure::Unavailable)
}

fn parse_letter(answer: &str, question: &str, choices: &[&str]) -> Result<String, String> {
    let letter = answer.trim().to_uppercase();
    if choices.contains(&letter.as_str()) { Ok(letter) } else {
        Err(format!("{question}: expected one of {}, got {answer:?}", choices.join("/")))
    }
}

async fn judge_needs_reply(client: &reqwest::Client, subject: &str, body: &str, from_addr: &str, context: &str) -> Result<bool, String> {
    let state = format!("From: {from_addr}\nSubject: {subject}\n\n{}{context}", text::truncate_chars(body, 3000));
    let messages = json!([
        {"role": "system", "content": "You are a decision model. Given an email state, decide if the recipient needs to reply or act. Answer with exactly one letter."},
        {"role": "user", "content": format!("State: {state}\n\nQuestion: Does the recipient need to reply or act?\nOptions: A: Yes, reply or act needed B: No, informational only\nAnswer with exactly one letter.")}
    ]);
    let answer = chat(client, GATEWAY, JUDGE_MODEL, messages, 0.0, 2, 120).await?;
    Ok(parse_letter(&answer, "needs_reply", &["A", "B"])? == "A")
}

async fn judge_due(client: &reqwest::Client, subject: &str, body: &str, from_addr: &str, context: &str) -> Result<String, String> {
    let state = format!("From: {from_addr}\nSubject: {subject}\n\n{}{context}", text::truncate_chars(body, 3000));
    let messages = json!([
        {"role": "system", "content": "You are a decision model. Given an email state, judge when it requires attention."},
        {"role": "user", "content": format!("State: {state}\n\nQuestion: When does this email require action by the recipient?\nOptions: A: today B: this week C: no deadline\nAnswer with exactly one letter.")}
    ]);
    let answer = chat(client, GATEWAY, JUDGE_MODEL, messages, 0.0, 2, 120).await?;
    Ok(match parse_letter(&answer, "due", &["A", "B", "C"])?.as_str() {
        "A" => "today", "B" => "week", _ => "none",
    }.to_string())
}

async fn judge_urgency(client: &reqwest::Client, subject: &str, body: &str, from_addr: &str, context: &str) -> Result<String, String> {
    let state = format!("From: {from_addr}\nSubject: {subject}\n\n{}{context}", text::truncate_chars(body, 3000));
    let messages = json!([
        {"role": "system", "content": "You are a decision model. Given an email state, judge how urgently it needs handling."},
        {"role": "user", "content": format!("State: {state}\n\nQuestion: How urgent is this email?\nOptions: A: high B: medium C: low\nAnswer with exactly one letter.")}
    ]);
    let answer = chat(client, GATEWAY, JUDGE_MODEL, messages, 0.0, 2, 120).await?;
    Ok(match parse_letter(&answer, "urgency", &["A", "B", "C"])?.as_str() {
        "A" => "hi", "B" => "md", _ => "lo",
    }.to_string())
}

async fn judge_chat(client: &reqwest::Client, subject: &str, body: &str, from_addr: &str, context: &str) -> Result<Verdict, String> {
    let needs_reply = judge_needs_reply(client, subject, body, from_addr, context).await?;
    let due = judge_due(client, subject, body, from_addr, context).await?;
    let urgency = judge_urgency(client, subject, body, from_addr, context).await?;
    Ok(Verdict { needs_reply: if needs_reply { 1 } else { 0 }, due, urgency, conf: None })
}

pub async fn judge_all(client: &reqwest::Client, subject: &str, body: &str, from_addr: &str, context: &str) -> Result<(Verdict, String), String> {
    let body = text::own_text(body);
    if decide_enabled() {
        let mut budget = decide_body_chars();
        loop {
            let state = format!("From: {from_addr}\nSubject: {subject}\n\n{}{context}", text::truncate_chars(&body, budget));
            match decide(client, &state).await {
                Ok(decided) => {
                    if decided.conf.unwrap_or(0.0) >= decide_conf() || !model_loaded(client, JUDGE_MODEL).await {
                        return Ok((decided, "d1-2b".into()));
                    }
                    match judge_chat(client, subject, &body, from_addr, context).await {
                        Ok(v) => return Ok((v, JUDGE_MODEL.into())),
                        Err(_) => return Ok((decided, "d1-2b".into())),
                    }
                }
                Err(DecideFailure::TooLong) if budget > DECIDE_MIN_BODY_CHARS => {
                    budget = (budget / 2).max(DECIDE_MIN_BODY_CHARS);
                }
                Err(_) => break,
            }
        }
    }
    let v = judge_chat(client, subject, &body, from_addr, context).await?;
    Ok((v, JUDGE_MODEL.into()))
}

pub fn pending_count(conn: &Connection) -> i64 {
    conn.query_row(
        "SELECT COUNT(*) FROM messages m
         LEFT JOIN classify cl ON cl.msg_rowid = m.id
         WHERE m.status = 'active' AND m.folder <> ?1
           AND (cl.msg_rowid IS NULL OR cl.needs_reply IS NULL)",
        params![SENT_FOLDER], |r| r.get(0)).unwrap_or(0)
}

#[derive(Debug, Clone)]
struct JudgeRow {
    id: i64,
    from_name: String,
    from_addr: String,
    subject: String,
    body_text: String,
    thread_key: String,
    received: String,
    my_role: String,
}

fn select_rows(conn: &Connection, limit: usize, ids: Option<&[i64]>) -> rusqlite::Result<Vec<JudgeRow>> {
    let map = |r: &rusqlite::Row| -> rusqlite::Result<JudgeRow> {
        Ok(JudgeRow {
            id: r.get(0)?, from_name: r.get::<_, Option<String>>(1)?.unwrap_or_default(),
            from_addr: r.get::<_, Option<String>>(2)?.unwrap_or_default(),
            subject: r.get::<_, Option<String>>(3)?.unwrap_or_default(),
            body_text: r.get::<_, Option<String>>(4)?.unwrap_or_default(),
            thread_key: r.get::<_, Option<String>>(5)?.unwrap_or_default(),
            received: r.get::<_, Option<String>>(6)?.unwrap_or_default(),
            my_role: r.get::<_, Option<String>>(7)?.unwrap_or_default(),
        })
    };
    if let Some(ids) = ids {
        let mut out = Vec::new();
        for id in ids {
            let mut st = conn.prepare("SELECT m.id, m.from_name, m.from_addr, m.subject, m.body_text, m.thread_key, m.received, m.my_role FROM messages m WHERE m.id = ?1")?;
            if let Ok(row) = st.query_row(params![id], map) { out.push(row); }
        }
        Ok(out)
    } else {
        let mut st = conn.prepare(
            "SELECT m.id, m.from_name, m.from_addr, m.subject, m.body_text, m.thread_key, m.received, m.my_role
             FROM messages m LEFT JOIN classify cl ON cl.msg_rowid = m.id
             WHERE m.status = 'active' AND m.folder <> ?1
               AND (cl.msg_rowid IS NULL OR cl.needs_reply IS NULL)
             ORDER BY m.received DESC LIMIT ?2")?;
        let rows = st.query_map(params![SENT_FOLDER, limit as i64], map)?;
        Ok(rows.filter_map(|r| r.ok()).collect())
    }
}

fn save_verdict(conn: &Connection, id: i64, v: &Verdict, judged_by: &str) -> rusqlite::Result<()> {
    conn.execute(
        "INSERT INTO classify (msg_rowid, needs_reply, due, urgency, judged_by, judged_at)
         VALUES (?1, ?2, ?3, ?4, ?5, datetime('now'))
         ON CONFLICT(msg_rowid) DO UPDATE SET
           needs_reply = excluded.needs_reply,
           due = excluded.due,
           urgency = excluded.urgency,
           judged_by = excluded.judged_by,
           judged_at = excluded.judged_at",
        params![id, v.needs_reply, v.due, v.urgency, judged_by],
    )?;
    Ok(())
}

pub async fn run_judge_with<F: FnMut(&str)>(limit: usize, ids: Option<Vec<i64>>, dry_run: bool, mut on_line: F) -> Result<(), String> {
    let _cfg = Config::load_default();
    let conn = db::open_initialized(crate::config::DEFAULT_DB).map_err(|e| e.to_string())?;
    let pending = pending_count(&conn);
    let rows = select_rows(&conn, limit, ids.as_deref()).map_err(|e| e.to_string())?;
    on_line(&format!("total={} pending={}{}", rows.len(), pending, if dry_run { " DRY-RUN" } else { "" }));
    let client = client();
    let mut done = 0usize;
    let mut failed = 0usize;
    for r in &rows {
        let (state, reply) = text::reply_state(&conn, &r.thread_key, &r.received).unwrap_or(("no_reply".into(), None));
        let mut context = text::reply_context(&state, reply.as_ref());
        context.push_str(&text::addressing_note(&r.my_role));
        match judge_all(&client, &r.subject, &r.body_text, &r.from_addr, &context).await {
            Err(e) => {
                failed += 1;
                on_line(&format!("failed | {} | {} | {e}", r.id, text::truncate_chars(&r.subject, 50)));
            }
            Ok((verdicts, judged_by)) => {
                if !dry_run {
                    save_verdict(&conn, r.id, &verdicts, &judged_by).map_err(|e| e.to_string())?;
                }
                done += 1;
                on_line(&format!(
                    "done={} | {} | {} => reply: {} | due: {} | urgency: {} | by: {} | conf: {}",
                    done, r.id, text::truncate_chars(&r.subject, 50), verdicts.needs_reply,
                    verdicts.due, verdicts.urgency, judged_by,
                    verdicts.conf.map(|c| c.to_string()).unwrap_or_else(|| "None".into())
                ));
            }
        }
    }
    on_line(&format!("judged={} failed={} pending={}", done, failed, (pending - done as i64).max(0)));
    on_line("OK");
    Ok(())
}
