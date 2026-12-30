use crate::config::GATEWAY;
use crate::db;
use crate::judge;
use crate::text;
use rusqlite::{params, Connection};
use serde_json::{json, Value};

const MODEL: &str = "NPU/Qwen3-8B:W4A16";
const BODY_CHARS: usize = 4000;

pub fn parse_todos(content: &str) -> Result<Vec<String>, String> {
    let text = text::strip_think(content);
    if text.is_empty() { return Err("empty model output".into()); }
    let parsed: Result<Value, _> = serde_json::from_str(&text);
    let data = match parsed {
        Ok(v) => v,
        Err(_) => {
            let start = text.find('[');
            let end = text.rfind(']');
            match (start, end) {
                (Some(s), Some(e)) if e > s => serde_json::from_str::<Value>(&text[s..=e])
                    .map_err(|err| format!("invalid JSON array: {err}"))?,
                _ => return Err("model output did not contain a JSON array".into()),
            }
        }
    };
    let arr = data.as_array().ok_or("model output is not a JSON list")?;
    let mut out = Vec::new();
    for item in arr {
        let s = item.as_str().ok_or("TODO array contains a non-string item")?;
        let s = s.split_whitespace().collect::<Vec<_>>().join(" ");
        if !s.is_empty() {
            out.push(text::truncate_chars(&s, 300));
        }
    }
    out.truncate(12);
    Ok(out)
}

async fn chat(client: &reqwest::Client, prompt: &str, system: &str, max_tokens: usize, timeout: u64) -> Result<String, String> {
    let payload = json!({
        "model": MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt}
        ],
        "temperature": 0.0,
        "max_tokens": max_tokens
    });
    let resp = client.post(format!("{GATEWAY}/v1/chat/completions"))
        .timeout(std::time::Duration::from_secs(timeout))
        .json(&payload).send().await.map_err(|e| format!("request failed: {e}"))?;
    let status = resp.status();
    let txt = resp.text().await.map_err(|e| format!("read failed: {e}"))?;
    if !status.is_success() { return Err(format!("HTTP {}", status.as_u16())); }
    let data: Value = serde_json::from_str(&txt).map_err(|e| format!("invalid JSON: {e}"))?;
    Ok(data["choices"][0]["message"]["content"].as_str().unwrap_or("").trim().to_string())
}

pub async fn extract_todos(client: &reqwest::Client, subject: &str, body: &str, from_addr: &str) -> Result<Vec<String>, String> {
    let own_body = text::own_text(body);
    let prompt = format!(
        "From: {from_addr}\nSubject: {subject}\n\n{}{}\n\n/no_think\nList the concrete action items the recipient has to do based on this email, as a JSON array of short strings. Use [] when there is nothing to do. Reply with the JSON array only.",
        text::truncate_chars(&own_body, BODY_CHARS),
        ""
    );
    let content = chat(client, &prompt, "You extract action items from emails. Reply with JSON only, no prose.", 300, 180).await?;
    parse_todos(&content)
}

fn pending(conn: &Connection, limit: usize) -> rusqlite::Result<Vec<(i64, String, String, String)>> {
    let mut st = conn.prepare(
        "SELECT m.id, m.from_addr, m.subject, m.body_text
         FROM messages m LEFT JOIN classify cl ON cl.msg_rowid = m.id
         WHERE m.status = 'active' AND m.folder <> 'INBOX/Sent'
           AND instr(lower(m.flags), '\\flagged') > 0
           AND (cl.todos IS NULL OR cl.todos = '')
         ORDER BY m.received DESC LIMIT ?1")?;
    let rows = st.query_map(params![limit as i64], |r| {
        Ok((r.get(0)?, r.get::<_, Option<String>>(1)?.unwrap_or_default(),
            r.get::<_, Option<String>>(2)?.unwrap_or_default(), r.get::<_, Option<String>>(3)?.unwrap_or_default()))
    })?;
    Ok(rows.filter_map(|r| r.ok()).collect())
}

fn save_todos(conn: &Connection, id: i64, todos: &[String]) -> rusqlite::Result<()> {
    let json = serde_json::to_string(todos).unwrap_or_else(|_| "[]".into());
    conn.execute(
        "INSERT INTO classify (msg_rowid, todos, judged_at) VALUES (?1, ?2, datetime('now'))
         ON CONFLICT(msg_rowid) DO UPDATE SET todos = excluded.todos",
        params![id, json])?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn parse_valid_and_empty() {
        assert_eq!(parse_todos("[\"pay invoice\", \"reply to Bob\"]").unwrap(), vec!["pay invoice", "reply to Bob"]);
        assert_eq!(parse_todos("[]").unwrap(), Vec::<String>::new());
        assert_eq!(parse_todos("thinkingmaybe\n[]").unwrap(), Vec::<String>::new());
        assert_eq!(parse_todos("prefix [\"a  b\"] suffix").unwrap(), vec!["a b"]);
    }
    #[test]
    fn parse_malformed_fails_closed() {
        for bad in ["", "no json here", "[\"unterminated\"", "{\"todos\": [\"x\"]}", "[\"ok\", 123]", "[\"ok\", [\"nested\"]]"] {
            assert!(parse_todos(bad).is_err(), "should reject {bad:?}");
        }
    }
}

pub async fn run_todos_with<F: FnMut(&str)>(limit: usize, mut on_line: F) -> Result<(), String> {
    let conn = db::open_initialized(crate::config::DEFAULT_DB).map_err(|e| e.to_string())?;
    let rows = pending(&conn, limit).map_err(|e| e.to_string())?;
    if rows.is_empty() { on_line("OK"); return Ok(()); }
    let client = judge::client();
    let mut done = 0;
    for (id, from_addr, subject, body) in &rows {
        match extract_todos(&client, subject, body, from_addr).await {
            Err(exc) => {
                on_line(&format!("todos: backend failed ({exc}); leaving {} message(s) pending", rows.len() - done));
                break;
            }
            Ok(todos) => {
                save_todos(&conn, *id, &todos).map_err(|e| e.to_string())?;
                done += 1;
                let shown = if todos.is_empty() { "(none)".to_string() } else { todos.join("; ") };
                on_line(&format!("{id} | {} => {}", text::truncate_chars(subject, 50), text::truncate_chars(&shown, 160)));
            }
        }
    }
    on_line(&format!("TODOS: {done}"));
    on_line("OK");
    Ok(())
}
