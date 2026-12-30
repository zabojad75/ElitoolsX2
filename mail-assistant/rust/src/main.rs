mod config;
mod db;
mod gateway;
mod imap;
mod ingest;
mod judge;
mod server;
mod text;
mod todos;

use clap::{Parser, Subcommand};
use config::Config;
use rusqlite::params;
use serde_json::Value;

#[derive(Parser)]
#[command(name = "mail-assistant", about = "Local mail intelligence dashboard (Rust)")]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Run the LLM gateway on :8080
    Gateway,
    /// Run the dashboard HTTP server on :8090
    Server,
    /// Incremental IMAP ingest into SQLite
    Ingest {
        #[arg(long, default_value = config::DEFAULT_CONFIG)]
        config: String,
        #[arg(long, default_value = "INBOX,INBOX/Sent")]
        folders: String,
        #[arg(long, default_value_t = 0)]
        limit: usize,
        #[arg(long)]
        full: bool,
    },
    /// Judge pending incoming mail
    Judge {
        #[arg(default_value_t = 100)]
        limit: usize,
        #[arg(long)]
        ids: Option<String>,
        #[arg(long)]
        dry_run: bool,
    },
    /// Extract action items for flagged mail
    Todos {
        #[arg(long, default_value_t = 25)]
        limit: usize,
    },
    /// Generate summaries for proposed mail
    Summaries {
        #[arg(long, default_value_t = 20)]
        limit: usize,
    },
    /// Backfill thread_key / asks_question
    BackfillThreads,
    /// Backfill attachment metadata from IMAP
    BackfillAttachments {
        #[arg(long, default_value_t = 0)]
        limit: usize,
    },
    /// Backfill my_role from real To/Cc headers on IMAP
    BackfillMyRole,
}

fn backfill_threads() -> Result<(), String> {
    let conn = db::open_initialized(config::DEFAULT_DB).map_err(|e| e.to_string())?;
    let rows: Vec<(i64, String, Option<String>, Option<String>)> = conn.prepare("SELECT id, folder, subject, body_text FROM messages")
        .map_err(|e| e.to_string())?.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))
        .map_err(|e| e.to_string())?.filter_map(|r| r.ok()).collect();
    let n = rows.len();
    for (id, folder, subject, body) in rows {
        let subject = subject.unwrap_or_default();
        let body = body.unwrap_or_default();
        let tkey = text::thread_key(&subject);
        let asks = if folder == "INBOX/Sent" { text::asks_question(&body) } else { 0 };
        conn.execute("UPDATE messages SET thread_key = ?1, asks_question = ?2 WHERE id = ?3", params![tkey, asks, id]).map_err(|e| e.to_string())?;
    }
    let missing: i64 = conn.query_row("SELECT COUNT(*) FROM messages WHERE thread_key IS NULL OR thread_key = ''", [], |r| r.get(0)).unwrap_or(0);
    let questions: i64 = conn.query_row("SELECT COUNT(*) FROM messages WHERE folder = 'INBOX/Sent' AND asks_question = 1", [], |r| r.get(0)).unwrap_or(0);
    println!("backfilled {n} message(s); {missing} without a thread key");
    println!("sent messages containing a question: {questions}");
    println!("OK");
    Ok(())
}

fn backfill_attachments(limit: usize) -> Result<(), String> {
    let cfg = Config::load_default();
    let conn = db::open_initialized(config::DEFAULT_DB).map_err(|e| e.to_string())?;
    let mut client = imap::connect(&cfg)?;
    let folders: Vec<String> = conn.prepare("SELECT DISTINCT folder FROM messages WHERE attach_checked = 0 ORDER BY folder")
        .map_err(|e| e.to_string())?.query_map([], |r| r.get(0)).map_err(|e| e.to_string())?.filter_map(|r| r.ok()).collect();
    let mut total = 0usize;
    for folder in folders {
        if imap::select(&mut client, &folder, true).is_err() { println!("{folder}: skipped (select failed)"); continue; }
        let rows: Vec<(i64, u32)> = conn.prepare("SELECT id, uid FROM messages WHERE folder = ?1 AND attach_checked = 0 ORDER BY uid")
            .map_err(|e| e.to_string())?.query_map(params![folder], |r| Ok((r.get(0)?, r.get(1)?))).map_err(|e| e.to_string())?.filter_map(|r| r.ok()).collect();
        for (id, uid) in rows {
            if limit > 0 && total >= limit { break; }
            match imap::fetch_raw(&mut client, uid) {
                Ok(Some((_flags, raw))) => {
                    let parsed = ingest::parse_msg(&raw);
                    ingest::save_attachments(&conn, id, &parsed.attachments).map_err(|e| e.to_string())?;
                    conn.execute("UPDATE messages SET attach_checked = 1 WHERE id = ?1", params![id]).map_err(|e| e.to_string())?;
                    total += 1;
                }
                _ => { println!("{folder}: uid {uid} unavailable"); }
            }
        }
    }
    let _ = client.logout();
    println!("TOTAL: {total}");
    println!("OK");
    Ok(())
}

fn backfill_my_role() -> Result<(), String> {
    let cfg = Config::load_default();
    let me = cfg.me();
    let my_names = cfg.imap.my_names.clone();
    let conn = db::open_initialized(config::DEFAULT_DB).map_err(|e| e.to_string())?;
    let mut client = imap::connect(&cfg)?;
    let folders: Vec<String> = conn.prepare("SELECT DISTINCT folder FROM messages ORDER BY folder")
        .map_err(|e| e.to_string())?.query_map([], |r| r.get(0)).map_err(|e| e.to_string())?.filter_map(|r| r.ok()).collect();
    let mut counts: std::collections::BTreeMap<String, usize> = std::collections::BTreeMap::new();
    let mut filled_total = 0;
    for folder in folders {
        let rows: Vec<(i64, u32)> = conn.prepare("SELECT id, uid FROM messages WHERE folder = ?1 AND my_role = ''")
            .map_err(|e| e.to_string())?.query_map(params![folder], |r| Ok((r.get(0)?, r.get(1)?))).map_err(|e| e.to_string())?.filter_map(|r| r.ok()).collect();
        if rows.is_empty() { continue; }
        if imap::select(&mut client, &folder, true).is_err() { println!("{folder}: select failed, skipping {} row(s)", rows.len()); continue; }
        let mut filled = 0;
        for (id, uid) in rows {
            if let Ok(Some((_flags, raw))) = imap::fetch_raw(&mut client, uid) {
                let parsed = ingest::parse_msg(&raw);
                if parsed.to_h.trim().is_empty() && parsed.cc_h.trim().is_empty() { continue; }
                let role = text::my_role_for(&parsed.to_h, &parsed.cc_h, &me, &my_names);
                conn.execute("UPDATE messages SET my_role = ?1 WHERE id = ?2", params![role, id]).map_err(|e| e.to_string())?;
                *counts.entry(role).or_insert(0) += 1;
                filled += 1;
            }
        }
        filled_total += filled;
        println!("{folder}: {filled} role(s) set");
    }
    let _ = client.logout();
    println!("distribution: {} ({filled_total} total)", counts.iter().map(|(k, v)| format!("{k}={v}")).collect::<Vec<_>>().join(", "));
    println!("OK");
    Ok(())
}

#[tokio::main]
async fn main() {
    let cli = Cli::parse();
    let result: Result<(), String> = match cli.command {
        Commands::Gateway => gateway::run_gateway().await,
        Commands::Server => server::run_server().await,
        Commands::Ingest { config, folders, limit, full } => {
            tokio::task::spawn_blocking(move || ingest::run_ingest(&config, &folders, limit, full)).await
                .map_err(|e| e.to_string()).and_then(|r| r)
        }
        Commands::Judge { limit, ids, dry_run } => {
            let ids_vec = ids.map(|s| s.split(',').filter_map(|x| x.trim().parse::<i64>().ok()).collect::<Vec<_>>());
            judge::run_judge_with(limit, ids_vec, dry_run, |line| println!("{line}")).await
        }
        Commands::Todos { limit } => todos::run_todos_with(limit, |line| println!("{line}")).await,
        Commands::Summaries { limit } => server::run_summaries_cli(limit).await,
        Commands::BackfillThreads => tokio::task::spawn_blocking(backfill_threads).await.map_err(|e| e.to_string()).and_then(|r| r),
        Commands::BackfillAttachments { limit } => tokio::task::spawn_blocking(move || backfill_attachments(limit)).await.map_err(|e| e.to_string()).and_then(|r| r),
        Commands::BackfillMyRole => tokio::task::spawn_blocking(backfill_my_role).await.map_err(|e| e.to_string()).and_then(|r| r),
    };
    if let Err(e) = result {
        eprintln!("ERROR: {e}");
        std::process::exit(1);
    }
}

#[allow(dead_code)]
fn _value_type(_: Value) {}
