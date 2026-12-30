use axum::body::Body;
use axum::extract::{Request, State};
use axum::http::{header, HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::Router;
use bytes::Bytes;
use futures_util::StreamExt;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::sync::Semaphore;

const BACKEND_PORTS: [u16; 4] = [8081, 8082, 8083, 18181];
const CPU_PORT: u16 = 8082;
const GPU_PORTS: [u16; 2] = [8081, 8083];
const NPU_PORT: u16 = 18181;
const NPU_CTX_TOKENS: i64 = 4096;
const CHARS_PER_TOKEN: f64 = 2.5;
const CACHE_TTL: f64 = 15.0;
const MAX_BODY_BYTES: usize = 16 * 1024 * 1024;
const RESPONSE_TAIL_BYTES: usize = 4 * 1024 * 1024;
const NPU_CALIB_ALPHA: f64 = 0.2;
const JOBS_KEEP: usize = 100;
const CHANNEL_OPEN: &str = "<|channel>";
const CHANNEL_CLOSE: &str = "<channel|>";
const NO_ANSWER: &str = "(the NPU model spent its whole budget on internal reasoning and produced no answer — try again, or use a GPU model)";

fn now_secs() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}
fn decision_port() -> u16 {
    std::env::var("LLMNPU_DECISION_PORT").ok().and_then(|v| v.parse().ok()).unwrap_or(18182)
}
fn gpu_queue_wait() -> f64 {
    std::env::var("LLMNPU_GPU_QUEUE_WAIT").ok().and_then(|v| v.parse().ok()).unwrap_or(600.0)
}
fn gpu_queue_max() -> usize {
    std::env::var("LLMNPU_GPU_QUEUE_MAX").ok().and_then(|v| v.parse().ok()).unwrap_or(8)
}
fn gateway_host() -> String {
    std::env::var("GATEWAY_HOST").ok().map(|s| s.trim().to_string()).filter(|s| !s.is_empty()).unwrap_or_else(|| "127.0.0.1".into())
}
fn home_dir() -> PathBuf {
    std::env::var("HOME").map(PathBuf::from).unwrap_or_else(|_| PathBuf::from("."))
}
fn llmnpu_root() -> PathBuf {
    std::env::var("LLMNPU_ROOT").map(PathBuf::from).unwrap_or_else(|_| home_dir().join("llmnpu"))
}
fn jobs_path() -> PathBuf { llmnpu_root().join("run").join("jobs.json") }
fn jobs_archive_dir() -> PathBuf { llmnpu_root().join("run") }
fn calib_path() -> PathBuf { llmnpu_root().join("run").join("npu_calib.json") }

static JOBS_LOCK: OnceLock<Mutex<()>> = OnceLock::new();
static CALIB_LOCK: OnceLock<Mutex<()>> = OnceLock::new();
fn jobs_lock() -> std::sync::MutexGuard<'static, ()> { JOBS_LOCK.get_or_init(|| Mutex::new(())).lock().unwrap_or_else(|e| e.into_inner()) }
fn calib_lock() -> std::sync::MutexGuard<'static, ()> { CALIB_LOCK.get_or_init(|| Mutex::new(())).lock().unwrap_or_else(|e| e.into_inner()) }

// ---------------- job ledger ----------------
fn load_jobs() -> Value {
    std::fs::read_to_string(jobs_path()).ok().and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_else(|| json!({"next": 1, "jobs": []}))
}
fn save_jobs(data: &Value) {
    let path = jobs_path();
    if let Some(parent) = path.parent() { let _ = std::fs::create_dir_all(parent); }
    let tmp = path.with_extension("tmp");
    if let Ok(s) = serde_json::to_string_pretty(data) {
        if std::fs::write(&tmp, s).is_ok() { let _ = std::fs::rename(&tmp, &path); }
    }
}
fn job_archive(job: &Value) {
    let ts = job.get("ts").and_then(|v| v.as_f64()).unwrap_or_else(now_secs);
    let day = chrono::DateTime::from_timestamp(ts as i64, 0)
        .map(|d| d.with_timezone(&chrono::Local).format("%Y-%m-%d").to_string())
        .unwrap_or_else(|| chrono::Local::now().format("%Y-%m-%d").to_string());
    let dir = jobs_archive_dir();
    let path = dir.join(format!("jobs-{day}.jsonl"));
    if let Ok(line) = serde_json::to_string(job) {
        use std::io::Write;
        if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(path) {
            let _ = writeln!(f, "{line}");
        }
    }
}
fn is_active_status(s: &str) -> bool { s == "queued" || s == "running" }
fn is_terminal_status(s: &str) -> bool { matches!(s, "done" | "error" | "aborted" | "refused") }
fn trim_jobs(jobs: Vec<Value>) -> Vec<Value> {
    if jobs.len() <= JOBS_KEEP { return jobs; }
    let active_len = jobs.iter().filter(|j| j.get("status").and_then(|v| v.as_str()).map(is_active_status).unwrap_or(false)).count();
    let keep_finished = JOBS_KEEP.saturating_sub(active_len);
    let finished_indices: Vec<usize> = jobs.iter().enumerate()
        .filter(|(_, j)| !j.get("status").and_then(|v| v.as_str()).map(is_active_status).unwrap_or(false))
        .map(|(i, _)| i).collect();
    let finish_keep_from = finished_indices.len().saturating_sub(keep_finished);
    let keep_finished_indices: std::collections::HashSet<usize> = finished_indices.into_iter().skip(finish_keep_from).collect();
    jobs.into_iter().enumerate().filter(|(i, j)| {
        j.get("status").and_then(|v| v.as_str()).map(is_active_status).unwrap_or(false) || keep_finished_indices.contains(i)
    }).map(|(_, j)| j).collect()
}
fn job_add(model: &str, decision: &str, detail: &str, status: &str) -> i64 {
    let _g = jobs_lock();
    let mut data = load_jobs();
    let jid = data.get("next").and_then(|v| v.as_i64()).unwrap_or(1);
    data["next"] = json!(jid + 1);
    let now = now_secs();
    let active = is_active_status(status);
    let job = json!({
        "id": jid, "ts": now, "model": model, "decision": decision,
        "status": status, "detail": detail,
        "finished": if active { Value::Null } else { json!(now) },
        "duration": if active { Value::Null } else { json!(0) },
    });
    let mut jobs = data.get("jobs").and_then(|v| v.as_array()).cloned().unwrap_or_default();
    jobs.push(job.clone());
    data["jobs"] = Value::Array(trim_jobs(jobs));
    if !active { job_archive(&job); }
    save_jobs(&data);
    jid
}
fn job_start(jid: i64, wait: f64, model: Option<&str>) {
    let _g = jobs_lock();
    let mut data = load_jobs();
    if let Some(jobs) = data.get_mut("jobs").and_then(|v| v.as_array_mut()) {
        for job in jobs.iter_mut() {
            if job.get("id").and_then(|v| v.as_i64()) == Some(jid) {
                job["status"] = json!("running");
                job["started"] = json!(now_secs());
                job["wait"] = json!(wait);
                if let Some(m) = model { job["model"] = json!(m); }
                break;
            }
        }
    }
    save_jobs(&data);
}
fn job_end(jid: i64, status: &str, detail: &str, extra: Option<Value>) {
    let _g = jobs_lock();
    let mut data = load_jobs();
    if let Some(jobs) = data.get_mut("jobs").and_then(|v| v.as_array_mut()) {
        for job in jobs.iter_mut() {
            if job.get("id").and_then(|v| v.as_i64()) == Some(jid) {
                job["status"] = json!(status);
                if !detail.is_empty() {
                    let old = job.get("detail").and_then(|v| v.as_str()).unwrap_or("").to_string();
                    let joined = if old.is_empty() { detail.to_string() } else { format!("{old} · {detail}") };
                    job["detail"] = json!(joined.chars().take(240).collect::<String>());
                }
                let fin = now_secs();
                let ts = job.get("ts").and_then(|v| v.as_f64()).unwrap_or(fin);
                job["finished"] = json!(fin);
                job["duration"] = json!((((fin - ts) * 100.0).round()) / 100.0);
                if let Some(Value::Object(map)) = extra {
                    if let Some(obj) = job.as_object_mut() {
                        for (k, v) in map { obj.insert(k, v); }
                    }
                }
                job_archive(job);
                break;
            }
        }
    }
    save_jobs(&data);
}
fn job_end_unless_terminal(jid: i64, status: &str, detail: &str) {
    {
        let _g = jobs_lock();
        let data = load_jobs();
        let terminal = data.get("jobs").and_then(|v| v.as_array()).and_then(|jobs| {
            jobs.iter().find(|j| j.get("id").and_then(|v| v.as_i64()) == Some(jid))
                .map(|j| j.get("status").and_then(|v| v.as_str()).map(is_terminal_status).unwrap_or(false))
        });
        if terminal.unwrap_or(true) { return; }
    }
    job_end(jid, status, detail, None);
}
fn recover_stale_jobs() {
    let _g = jobs_lock();
    let mut data = load_jobs();
    let now = now_secs();
    let mut changed = false;
    if let Some(jobs) = data.get_mut("jobs").and_then(|v| v.as_array_mut()) {
        for job in jobs.iter_mut() {
            let st = job.get("status").and_then(|v| v.as_str()).unwrap_or("").to_string();
            if st == "queued" || st == "running" {
                let old = job.get("detail").and_then(|v| v.as_str()).unwrap_or("").to_string();
                job["status"] = json!("error");
                job["detail"] = json!(format!("{old} · gateway restarted").chars().take(240).collect::<String>());
                job["finished"] = json!(now);
                let ts = job.get("ts").and_then(|v| v.as_f64()).unwrap_or(now);
                job["duration"] = json!((((now - ts) * 100.0).round()) / 100.0);
                job_archive(job);
                changed = true;
            }
        }
    }
    if changed { save_jobs(&data); }
}
fn migrate_ledger() {
    let dir = jobs_archive_dir();
    if let Ok(entries) = std::fs::read_dir(&dir) {
        for e in entries.flatten() {
            let name = e.file_name().to_string_lossy().to_string();
            if name.starts_with("jobs-") && name.ends_with(".jsonl") { return; }
        }
    }
    let _g = jobs_lock();
    let data = load_jobs();
    if let Some(jobs) = data.get("jobs").and_then(|v| v.as_array()) {
        for job in jobs {
            let st = job.get("status").and_then(|v| v.as_str()).unwrap_or("");
            if !is_active_status(st) { job_archive(job); }
        }
    }
}

// ---------------- NPU calibration ----------------
fn load_calib() -> Value {
    std::fs::read_to_string(calib_path()).ok().and_then(|s| serde_json::from_str(&s).ok()).unwrap_or_else(|| json!({}))
}
fn cpt_for(model: &str) -> f64 {
    let data = load_calib();
    let ratio = data.get(model).and_then(|e| e.get("chars_per_token")).and_then(|v| v.as_f64()).unwrap_or(CHARS_PER_TOKEN);
    if (0.5..=20.0).contains(&ratio) { ratio } else { CHARS_PER_TOKEN }
}
fn calib_update(model: &str, chars: usize, prompt_tokens: Option<f64>) {
    let Some(pt) = prompt_tokens else { return };
    if chars == 0 || pt < 32.0 { return; }
    let sample = chars as f64 / pt;
    if !(0.5..=20.0).contains(&sample) { return; }
    let _g = calib_lock();
    let mut data = load_calib();
    let prev = data.get(model).and_then(|e| e.get("chars_per_token")).and_then(|v| v.as_f64()).unwrap_or(CHARS_PER_TOKEN);
    let samples = data.get(model).and_then(|e| e.get("samples")).and_then(|v| v.as_i64()).unwrap_or(0) + 1;
    let ratio = prev * (1.0 - NPU_CALIB_ALPHA) + sample * NPU_CALIB_ALPHA;
    data[model] = json!({
        "chars_per_token": (ratio * 1000.0).round() / 1000.0,
        "samples": samples,
        "updated": now_secs().round(),
    });
    if let Ok(s) = serde_json::to_string_pretty(&data) {
        let _ = std::fs::write(calib_path(), s);
    }
}

// ---------------- request helpers ----------------
fn prompt_chars(body: &Value) -> usize {
    let mut chars = 0usize;
    if let Some(msgs) = body.get("messages").and_then(|v| v.as_array()) {
        for msg in msgs {
            match msg.get("content") {
                Some(Value::String(s)) => chars += s.chars().count(),
                Some(Value::Array(parts)) => {
                    for p in parts {
                        if let Some(t) = p.get("text").and_then(|v| v.as_str()) { chars += t.chars().count(); }
                    }
                }
                _ => {}
            }
            if let Some(tc) = msg.get("tool_calls") {
                if !tc.is_null() {
                    chars += serde_json::to_string(tc).map(|s| s.chars().count()).unwrap_or(0);
                }
            }
        }
    }
    chars
}
fn est_tokens(body: &Value, cpt: f64) -> i64 {
    let prompt = (prompt_chars(body) as f64 / cpt).floor() as i64;
    let max_tokens = body.get("max_tokens").and_then(|v| v.as_i64()).unwrap_or(512);
    prompt + max_tokens
}
fn response_meta(body: &[u8]) -> Value {
    if body.is_empty() { return json!({}); }
    let text = String::from_utf8_lossy(body);
    let mut meta = serde_json::Map::new();
    if text.trim_start().starts_with("data:") {
        let mut events = 0i64;
        for line in text.lines() {
            if !line.starts_with("data:") { continue; }
            let payload = line[5..].trim();
            if payload.is_empty() || payload == "[DONE]" { continue; }
            events += 1;
            if let Ok(obj) = serde_json::from_str::<Value>(payload) {
                if let Some(u) = obj.get("usage").filter(|v| v.as_object().map(|m| !m.is_empty()).unwrap_or(false)) {
                    meta.insert("usage".into(), u.clone());
                }
                if let Some(t) = obj.get("timings").filter(|v| v.as_object().map(|m| !m.is_empty()).unwrap_or(false)) {
                    meta.insert("timings".into(), t.clone());
                }
            }
        }
        if !meta.contains_key("usage") && events > 0 { meta.insert("sse_events".into(), json!(events)); }
        return Value::Object(meta);
    }
    if let Ok(Value::Object(obj)) = serde_json::from_str::<Value>(&text) {
        for key in ["usage", "timings"] {
            if let Some(v) = obj.get(key).filter(|v| v.as_object().map(|m| !m.is_empty()).unwrap_or(false)) {
                meta.insert(key.into(), v.clone());
            }
        }
    }
    Value::Object(meta)
}
fn client_label(headers: &HeaderMap) -> String {
    let ua = headers.get(header::USER_AGENT).and_then(|v| v.to_str().ok()).unwrap_or("").to_lowercase();
    for key in ["vibe", "opencode", "curl", "wget", "python"] {
        if ua.contains(key) { return key.to_string(); }
    }
    "client".into()
}
fn append_tail(buf: &mut Vec<u8>, chunk: &[u8]) {
    buf.extend_from_slice(chunk);
    if buf.len() > RESPONSE_TAIL_BYTES {
        let drop = buf.len() - RESPONSE_TAIL_BYTES;
        buf.drain(0..drop);
    }
}
fn sse_is_done(line: &str) -> bool {
    line.starts_with("data:") && line[5..].trim() == "[DONE]"
}
fn strip_thought(text: &str) -> String {
    let mut out = text.to_string();
    while let Some(start) = out.find(CHANNEL_OPEN) {
        match out[start..].find(CHANNEL_CLOSE) {
            Some(rel) => {
                let end = start + rel + CHANNEL_CLOSE.len();
                out = format!("{}{}", &out[..start], &out[end..]);
            }
            None => { out.truncate(start); }
        }
    }
    out.trim_start_matches('\n').to_string()
}
struct ChannelFilter { buf: String, mode: u8, dropped: bool } // 0 undecided,1 suppress,2 passthrough
impl ChannelFilter {
    fn new() -> Self { Self { buf: String::new(), mode: 0, dropped: false } }
    fn feed(&mut self, text: &str) -> String {
        if text.is_empty() { return String::new(); }
        if self.mode == 2 { return text.to_string(); }
        self.buf.push_str(text);
        if self.mode == 0 {
            let prefix_len = self.buf.len().min(CHANNEL_OPEN.len());
            if !CHANNEL_OPEN.starts_with(&self.buf[..prefix_len]) {
                let out = std::mem::take(&mut self.buf);
                self.mode = 2;
                return out;
            }
            if self.buf.len() < CHANNEL_OPEN.len() { return String::new(); }
            self.mode = 1;
            self.dropped = true;
        }
        if let Some(end) = self.buf.find(CHANNEL_CLOSE) {
            let out = self.buf[end + CHANNEL_CLOSE.len()..].to_string();
            self.buf.clear();
            self.mode = 2;
            return out.trim_start_matches('\n').to_string();
        }
        String::new()
    }
    fn finish(&mut self) -> String {
        if self.mode == 0 { std::mem::take(&mut self.buf) } else { String::new() }
    }
}
struct NoAnswerFilter { filter: ChannelFilter, emitted: bool, suppressed: bool }
impl NoAnswerFilter {
    fn new() -> Self { Self { filter: ChannelFilter::new(), emitted: false, suppressed: false } }
    fn feed(&mut self, text: &str) -> String {
        let out = self.filter.feed(text);
        if !out.trim().is_empty() { self.emitted = true; }
        if self.filter.dropped { self.suppressed = true; }
        out
    }
    fn finish(&mut self) -> String {
        let out = self.filter.finish();
        if !out.trim().is_empty() { self.emitted = true; }
        out
    }
}
fn sanitize_answer_json(raw: &[u8]) -> Vec<u8> {
    let Ok(mut obj) = serde_json::from_slice::<Value>(raw) else { return raw.to_vec() };
    let mut changed = false;
    if let Some(choices) = obj.get_mut("choices").and_then(|v| v.as_array_mut()) {
        for choice in choices {
            if let Some(message) = choice.get_mut("message") {
                if let Some(content) = message.get("content").and_then(|v| v.as_str()).map(|s| s.to_string()) {
                    if content.contains(CHANNEL_OPEN) {
                        let clean = strip_thought(&content);
                        let val = if clean.trim().is_empty() { NO_ANSWER.to_string() } else { clean };
                        message["content"] = json!(val);
                        changed = true;
                    }
                }
            }
        }
    }
    if changed { serde_json::to_vec(&obj).unwrap_or_else(|_| raw.to_vec()) } else { raw.to_vec() }
}

// ---------------- state ----------------
struct Gate {
    sem: Arc<Semaphore>,
    waiting: AtomicUsize,
    max: usize,
}
enum AcquireResult { Acquired(tokio::sync::OwnedSemaphorePermit, f64), Full, Timeout }
impl Gate {
    fn new() -> Self { Self { sem: Arc::new(Semaphore::new(1)), waiting: AtomicUsize::new(0), max: gpu_queue_max() } }
    async fn acquire(&self, timeout: f64) -> AcquireResult {
        let prev = self.waiting.fetch_add(1, Ordering::SeqCst);
        if prev >= self.max {
            self.waiting.fetch_sub(1, Ordering::SeqCst);
            return AcquireResult::Full;
        }
        let t0 = Instant::now();
        let res = tokio::time::timeout(Duration::from_secs_f64(timeout.max(0.0)), self.sem.clone().acquire_owned()).await;
        self.waiting.fetch_sub(1, Ordering::SeqCst);
        match res {
            Ok(Ok(permit)) => AcquireResult::Acquired(permit, ((t0.elapsed().as_secs_f64() * 100.0).round()) / 100.0),
            _ => AcquireResult::Timeout,
        }
    }
}

struct Caches {
    model_map: HashMap<String, u16>,
    map_stamp: f64,
    gpu_stamp: f64,
    gpu: HashMap<String, u16>,
    cpu_stamp: f64,
    cpu: HashMap<String, u16>,
}
impl Caches {
    fn new() -> Self { Self { model_map: HashMap::new(), map_stamp: 0.0, gpu_stamp: 0.0, gpu: HashMap::new(), cpu_stamp: 0.0, cpu: HashMap::new() } }
}

struct GatewayState {
    client: reqwest::Client,
    gateway_ip: String,
    gate: Gate,
    caches: tokio::sync::Mutex<Caches>,
    gpu_info: Mutex<(Option<i64>, Option<String>, Option<f64>)>,
}
impl GatewayState {
    fn new() -> Self {
        let client = reqwest::Client::builder().build().expect("client");
        let gate = Gate::new();
        Self { client, gateway_ip: backend_host(), gate, caches: tokio::sync::Mutex::new(Caches::new()), gpu_info: Mutex::new((None, None, None)) }
    }
}

fn backend_host() -> String {
    if let Ok(content) = std::fs::read_to_string("/proc/net/route") {
        for line in content.lines().skip(1) {
            let parts: Vec<&str> = line.split_whitespace().collect();
            if parts.len() > 2 && parts[1] == "00000000" {
                if parts[2].len() == 8 {
                    let bytes: Vec<u8> = (0..4).filter_map(|i| u8::from_str_radix(&parts[2][i * 2..i * 2 + 2], 16).ok()).rev().collect();
                    if bytes.len() == 4 {
                        let ip = format!("{}.{}.{}.{}", bytes[0], bytes[1], bytes[2], bytes[3]);
                        if ip != "0.0.0.0" { return ip; }
                    }
                }
            }
        }
    }
    "127.0.0.1".into()
}

async fn port_open(host: &str, port: u16, timeout: f64) -> bool {
    matches!(tokio::time::timeout(Duration::from_secs_f64(timeout), tokio::net::TcpStream::connect((host, port))).await, Ok(Ok(_)))
}
async fn backend_models(client: &reqwest::Client, host: &str, port: u16, timeout: u64) -> Vec<String> {
    let url = format!("http://{host}:{port}/v1/models");
    let Ok(resp) = client.get(url).timeout(Duration::from_secs(timeout)).send().await else { return vec![] };
    let Ok(v) = resp.json::<Value>().await else { return vec![] };
    let items = v.get("models").and_then(|x| x.as_array()).or_else(|| v.get("data").and_then(|x| x.as_array()));
    let mut out = Vec::new();
    if let Some(items) = items {
        for m in items {
            if let Some(name) = m.get("name").and_then(|x| x.as_str()).or_else(|| m.get("id").and_then(|x| x.as_str())) {
                out.push(name.to_string());
            }
        }
    }
    out
}
async fn refresh_model_map(st: &GatewayState) {
    let mut new_map: HashMap<String, u16> = HashMap::new();
    for port in BACKEND_PORTS {
        if !port_open(&st.gateway_ip, port, 0.4).await { continue; }
        for name in backend_models(&st.client, &st.gateway_ip, port, 3).await {
            new_map.insert(name, port);
        }
    }
    let dp = decision_port();
    if port_open(&st.gateway_ip, dp, 0.4).await {
        for name in backend_models(&st.client, &st.gateway_ip, dp, 3).await {
            new_map.insert(name, dp);
        }
    }
    let mut c = st.caches.lock().await;
    c.model_map = new_map;
    c.map_stamp = now_secs();
    println!("[gateway] map: {:?}", c.model_map);
}
async fn gpu_models(st: &GatewayState) -> HashMap<String, u16> {
    {
        let c = st.caches.lock().await;
        if now_secs() - c.gpu_stamp < 2.0 { return c.gpu.clone(); }
    }
    let mut out = HashMap::new();
    for port in GPU_PORTS {
        if !port_open(&st.gateway_ip, port, 0.4).await { continue; }
        for name in backend_models(&st.client, &st.gateway_ip, port, 3).await { out.insert(name, port); }
    }
    let mut c = st.caches.lock().await;
    c.gpu_stamp = now_secs();
    c.gpu = out.clone();
    out
}
async fn cpu_models(st: &GatewayState) -> HashMap<String, u16> {
    {
        let c = st.caches.lock().await;
        if now_secs() - c.cpu_stamp < 2.0 { return c.cpu.clone(); }
    }
    let mut out = HashMap::new();
    if port_open(&st.gateway_ip, CPU_PORT, 0.4).await {
        for name in backend_models(&st.client, &st.gateway_ip, CPU_PORT, 3).await { out.insert(name, CPU_PORT); }
    }
    let mut c = st.caches.lock().await;
    c.cpu_stamp = now_secs();
    c.cpu = out.clone();
    out
}

// ---------------- responses ----------------
fn gateway_error(code: u16, msg: &str, retry_after: Option<u64>) -> Response {
    let body = json!({"error": {"message": msg, "type": "gateway_refused", "code": code}});
    let mut resp = Response::builder().status(StatusCode::from_u16(code).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR))
        .header(header::CONTENT_TYPE, "application/json")
        .header(header::CACHE_CONTROL, "no-store");
    if let Some(ra) = retry_after { resp = resp.header(header::RETRY_AFTER, ra.to_string()); }
    resp.body(Body::from(body.to_string())).unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}
fn refused(model: &str, decision: &str, code: u16, msg: &str, retry_after: Option<u64>) -> Response {
    job_add(model, decision, &format!("REFUSED: {msg}"), "refused");
    gateway_error(code, msg, retry_after)
}
fn json_response(v: &Value) -> Response {
    Response::builder().status(StatusCode::OK)
        .header(header::CONTENT_TYPE, "application/json")
        .header(header::CACHE_CONTROL, "no-store")
        .body(Body::from(v.to_string())).unwrap()
}

async fn read_body(req: Request) -> Result<Vec<u8>, Response> {
    let body = req.into_body();
    match axum::body::to_bytes(body, MAX_BODY_BYTES).await {
        Ok(b) => {
            if b.is_empty() { Ok(b"{}".to_vec()) } else { Ok(b.to_vec()) }
        }
        Err(_) => Err(gateway_error(413, &format!("request body too large (limit {MAX_BODY_BYTES} bytes)"), None)),
    }
}

// Guard ensures a dropped response stream closes its job as aborted and holds
// the GPU lease until the client-facing stream has actually finished.
struct JobGuard {
    jid: i64,
    finished: bool,
    gpu_lease: Option<(tokio::sync::OwnedSemaphorePermit, Arc<GatewayState>)>,
}
impl JobGuard {
    fn new(jid: i64, gpu_lease: Option<(tokio::sync::OwnedSemaphorePermit, Arc<GatewayState>)>) -> Self {
        Self { jid, finished: false, gpu_lease }
    }
    fn finish(&mut self) { self.finished = true; }
}
impl Drop for JobGuard {
    fn drop(&mut self) {
        if !self.finished {
            job_end_unless_terminal(self.jid, "aborted", "client disconnected");
        }
        if let Some((_permit, st)) = self.gpu_lease.take() {
            let mut g = st.gpu_info.lock().unwrap();
            *g = (None, None, None);
        }
    }
}

async fn forward(st: Arc<GatewayState>, jid: i64, port: u16, raw: Vec<u8>, path: &str, sanitize: bool, gpu_lease: Option<(tokio::sync::OwnedSemaphorePermit, Arc<GatewayState>)>) -> Response {
    let url = format!("http://{}:{}{}", st.gateway_ip, port, path);
    let mut guard = JobGuard::new(jid, gpu_lease);
    let resp = match st.client.post(&url)
        .timeout(Duration::from_secs(900))
        .header(header::CONTENT_TYPE, "application/json")
        .body(raw).send().await {
        Ok(r) => r,
        Err(e) => {
            if e.is_timeout() {
                job_end(jid, "error", "backend timeout", None);
                guard.finish();
                return gateway_error(504, &format!("gateway: backend :{port} timed out"), None);
            }
            let msg = e.to_string();
            job_end(jid, "error", &format!("backend unreachable: {}", msg.chars().take(140).collect::<String>()), None);
            guard.finish();
            return gateway_error(502, &format!("gateway: backend :{port} failed: {msg}"), None);
        }
    };
    let status = resp.status();
    let content_type = resp.headers().get(header::CONTENT_TYPE).and_then(|v| v.to_str().ok()).unwrap_or("application/json").to_string();
    if !status.is_success() {
        let payload = resp.bytes().await.map(|b| b.to_vec()).unwrap_or_default();
        job_end(jid, "error", &format!("backend HTTP {}", status.as_u16()), None);
        guard.finish();
        let mut builder = Response::builder().status(StatusCode::from_u16(status.as_u16()).unwrap_or(StatusCode::BAD_GATEWAY))
            .header(header::CONTENT_TYPE, content_type)
            .header(header::CACHE_CONTROL, "no-store");
        let _ = &mut builder;
        return builder.body(Body::from(payload)).unwrap_or_else(|_| StatusCode::BAD_GATEWAY.into_response());
    }
    let is_sse = content_type.to_lowercase().contains("text/event-stream");
    if sanitize && !is_sse {
        let full = match resp.bytes().await {
            Ok(b) => b.to_vec(),
            Err(e) => {
                let detail = if e.is_timeout() { "backend timeout mid-stream".to_string() } else { format!("backend died mid-stream: {}", e.to_string().chars().take(120).collect::<String>()) };
                job_end(jid, "error", &detail, None);
                guard.finish();
                return gateway_error(502, "gateway: backend stream failed", None);
            }
        };
        let out = sanitize_answer_json(&full);
        let meta = response_meta(&full);
        job_end(jid, "done", "ok", Some(meta));
        guard.finish();
        return Response::builder().status(StatusCode::from_u16(status.as_u16()).unwrap_or(StatusCode::OK))
            .header(header::CONTENT_TYPE, content_type)
            .header(header::CACHE_CONTROL, "no-store")
            .body(Body::from(out)).unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response());
    }

    if sanitize && is_sse {
        let jid_for_drop = jid;
        let state = SseState {
            upstream: Box::pin(resp.bytes_stream()),
            pending: Vec::new(),
            filter: NoAnswerFilter::new(),
            done_lines: Vec::new(),
            tail: Vec::new(),
            finished: false,
            jid,
            guard,
        };
        let stream = futures_util::stream::unfold(state, |mut s| async move {
            loop {
                if !s.done_lines.is_empty() {
                    let line = s.done_lines.remove(0);
                    return Some((Ok::<Bytes, std::io::Error>(Bytes::from(format!("{line}\n"))), s));
                }
                match s.upstream.next().await {
                    Some(Ok(chunk)) => {
                        append_tail(&mut s.tail, &chunk);
                        s.pending.extend_from_slice(&chunk);
                        let mut out = String::new();
                        while let Some(pos) = s.pending.iter().position(|&b| b == b'\n') {
                            let line_bytes: Vec<u8> = s.pending.drain(..=pos).collect();
                            let line = String::from_utf8_lossy(&line_bytes[..line_bytes.len() - 1]).to_string();
                            if sse_is_done(&line) { s.done_lines.push(line); continue; }
                            out.push_str(&rewrite_sse_line(&line, &mut s.filter));
                            out.push('\n');
                        }
                        if out.is_empty() { continue; }
                        return Some((Ok(Bytes::from(out)), s));
                    }
                    Some(Err(e)) => {
                        let detail = if e.is_timeout() { "backend timeout mid-stream".to_string() } else { format!("backend died mid-stream: {}", e.to_string().chars().take(120).collect::<String>()) };
                        job_end(s.jid, "error", &detail, None);
                        s.finished = true;
                        s.guard.finish();
                        return Some((Err(std::io::Error::new(std::io::ErrorKind::Other, detail)), s));
                    }
                    None => {
                        if s.finished { return None; }
                        if !s.pending.is_empty() {
                            let line = String::from_utf8_lossy(&s.pending).to_string();
                            s.pending.clear();
                            if sse_is_done(&line) { s.done_lines.push(line); continue; }
                            let rewritten = rewrite_sse_line(&line, &mut s.filter);
                            s.done_lines_extra_push(rewritten);
                        }
                        let tail_out = s.filter.finish();
                        if !tail_out.trim().is_empty() {
                            let event = json!({"id":"","object":"chat.completion.chunk","created":now_secs() as i64,"model":"","choices":[{"index":0,"delta":{"content":tail_out},"finish_reason":null}]});
                            s.done_lines.push(format!("data: {}", event));
                            s.done_lines.push(String::new());
                        }
                        if s.filter.suppressed && !s.filter.emitted {
                            let note = json!({"id":"","object":"chat.completion.chunk","created":now_secs() as i64,"model":"","choices":[{"index":0,"delta":{"content":NO_ANSWER},"finish_reason":null}]});
                            s.done_lines.push(format!("data: {}", note));
                            s.done_lines.push(String::new());
                        }
                        let meta = response_meta(&s.tail);
                        job_end(s.jid, "done", "ok", Some(meta));
                        s.finished = true;
                        s.guard.finish();
                        continue;
                    }
                }
            }
        });
        let _ = jid_for_drop;
        return Response::builder().status(StatusCode::from_u16(status.as_u16()).unwrap_or(StatusCode::OK))
            .header(header::CONTENT_TYPE, content_type)
            .header(header::CACHE_CONTROL, "no-store")
            .body(Body::from_stream(stream)).unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response());
    }

    // Plain pass-through streaming with tail for metadata and Drop guard.
    let stream_state = PlainState { upstream: Box::pin(resp.bytes_stream()), tail: Vec::new(), jid, guard, finished: false };
    let stream = futures_util::stream::unfold(stream_state, |mut s| async move {
        match s.upstream.next().await {
            Some(Ok(chunk)) => {
                append_tail(&mut s.tail, &chunk);
                Some((Ok::<Bytes, std::io::Error>(chunk), s))
            }
            Some(Err(e)) => {
                let detail = if e.is_timeout() { "backend timeout mid-stream".to_string() } else { format!("backend died mid-stream: {}", e.to_string().chars().take(120).collect::<String>()) };
                job_end(s.jid, "error", &detail, None);
                s.finished = true;
                s.guard.finish();
                Some((Err(std::io::Error::new(std::io::ErrorKind::Other, detail)), s))
            }
            None => {
                if !s.finished {
                    let meta = response_meta(&s.tail);
                    job_end(s.jid, "done", "ok", Some(meta));
                    s.finished = true;
                    s.guard.finish();
                }
                None
            }
        }
    });
    Response::builder().status(StatusCode::from_u16(status.as_u16()).unwrap_or(StatusCode::OK))
        .header(header::CONTENT_TYPE, content_type)
        .header(header::CACHE_CONTROL, "no-store")
        .body(Body::from_stream(stream)).unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

fn rewrite_sse_line(line: &str, filt: &mut NoAnswerFilter) -> String {
    if line.starts_with("data:") {
        let payload = line[5..].trim();
        if !payload.is_empty() && payload != "[DONE]" {
            if let Ok(mut obj) = serde_json::from_str::<Value>(payload) {
                if let Some(choices) = obj.get_mut("choices").and_then(|v| v.as_array_mut()) {
                    for choice in choices {
                        if let Some(delta) = choice.get_mut("delta") {
                            if let Some(content) = delta.get("content").and_then(|v| v.as_str()).map(|s| s.to_string()) {
                                delta["content"] = json!(filt.feed(&content));
                            }
                        }
                    }
                }
                return format!("data: {}", obj);
            }
        }
    }
    line.to_string()
}

struct PlainState {
    upstream: std::pin::Pin<Box<dyn futures_util::Stream<Item = Result<Bytes, reqwest::Error>> + Send>>,
    tail: Vec<u8>,
    jid: i64,
    guard: JobGuard,
    finished: bool,
}
struct SseState {
    upstream: std::pin::Pin<Box<dyn futures_util::Stream<Item = Result<Bytes, reqwest::Error>> + Send>>,
    pending: Vec<u8>,
    filter: NoAnswerFilter,
    done_lines: Vec<String>,
    tail: Vec<u8>,
    finished: bool,
    jid: i64,
    guard: JobGuard,
}
impl SseState {

    fn done_lines_extra_push(&mut self, line: String) {
        self.done_lines.push(line);
        self.done_lines.push(String::new());
    }
}

// ---------------- handlers ----------------
async fn health(State(st): State<Arc<GatewayState>>) -> Response {
    let mut map = serde_json::Map::new();
    let mut any = false;
    for port in BACKEND_PORTS {
        let up = port_open(&st.gateway_ip, port, 0.5).await;
        any = any || up;
        map.insert(port.to_string(), json!(up));
    }
    json_response(&json!({"status": if any {"ok"} else {"down"}, "backends": map}))
}
async fn models(State(st): State<Arc<GatewayState>>) -> Response {
    let need = {
        let c = st.caches.lock().await;
        now_secs() - c.map_stamp > CACHE_TTL
    };
    if need { refresh_model_map(&st).await; }
    let c = st.caches.lock().await;
    let merged: Vec<Value> = c.model_map.iter().map(|(name, port)| json!({"id": name, "object": "model", "owned_by": format!("port-{port}")})).collect();
    json_response(&json!({"object": "list", "data": merged}))
}
async fn decisions(State(st): State<Arc<GatewayState>>, req: Request) -> Response {
    let headers = req.headers().clone();
    let raw = match read_body(req).await { Ok(r) => r, Err(resp) => return resp };
    let body: Value = match serde_json::from_slice(&raw) {
        Ok(v) => v,
        Err(_) => return gateway_error(400, "invalid JSON body", None),
    };
    let model = body.get("model").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let dp = decision_port();
    if !port_open(&st.gateway_ip, dp, 0.5).await {
        return refused(&model, "NPU-decide", 503, "decision server is not running — start serve_decide.bat (the caller falls back to the GPU judge when it is available).", None);
    }
    let n = body.get("questions").and_then(|v| v.as_array()).map(|a| a.len()).unwrap_or(0);
    let jid = job_add(&model, "NPU-decide", &format!("· {n} question(s) · {}", client_label(&headers)), "running");
    forward(st, jid, dp, raw, "/v1/decisions", false, None).await
}
async fn chat_completions(State(st): State<Arc<GatewayState>>, req: Request) -> Response {
    let headers = req.headers().clone();
    let raw = match read_body(req).await { Ok(r) => r, Err(resp) => return resp };
    let mut body: Value = match serde_json::from_slice(&raw) {
        Ok(v) => v,
        Err(_) => return gateway_error(400, "invalid JSON body", None),
    };
    let mut model = body.get("model").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let mut est = est_tokens(&body, CHARS_PER_TOKEN);
    let client = client_label(&headers);

    if model.starts_with("NPU/") {
        if !port_open(&st.gateway_ip, NPU_PORT, 0.5).await {
            return refused(&model, "NPU", 503, "NPU server is not running — start it in the llmnpu panel.", None);
        }
        let cpt = cpt_for(&model);
        let tool_chars;
        if let Some(tools) = body.get("tools").cloned() {
            tool_chars = serde_json::to_string(&tools).map(|s| s.chars().count()).unwrap_or(0);
        } else { tool_chars = 0; }
        if let Some(obj) = body.as_object_mut() {
            obj.remove("tools");
            obj.remove("tool_choice");
            obj.remove("functions");
            obj.remove("function_call");
        }
        let dropped = filter_npu_messages(&mut body);
        let prompt_est = (prompt_chars(&body) as f64 / cpt).floor() as i64;
        let wanted = body.get("max_tokens").and_then(|v| v.as_i64()).unwrap_or(512);
        let budget = NPU_CTX_TOKENS - prompt_est - 64;
        if budget <= 0 {
            return refused(&model, "NPU", 413, &format!("prompt needs ~{prompt_est} tokens ({cpt:.2} chars/token, calibrated); the NPU window is {NPU_CTX_TOKENS}. Use a GPU model for long context."), None);
        }
        let max_tokens = wanted.max(1280).min(budget);
        body["max_tokens"] = json!(max_tokens);
        est = prompt_est + max_tokens;
        if let Some(obj) = body.as_object_mut() {
            let kwargs_thinking = obj.get("chat_template_kwargs").and_then(|v| v.get("enable_thinking")).cloned();
            if obj.get("chat_template_kwargs").and_then(|v| v.get("enable_thinking")).is_none() {
                obj.entry("enable_thinking").or_insert(json!(false));
            }
            let _ = kwargs_thinking;
        }
        let thinking = body.get("enable_thinking").cloned().unwrap_or(Value::Null);
        let jid = job_add(&model, "NPU", &format!("~{est} tok · {client}"), "running");
        println!("[npu] {model} prompt_chars={} tools_chars={tool_chars} dropped={dropped} est={est} max_tokens={max_tokens} think={thinking}", prompt_chars(&body));
        let pc = prompt_chars(&body);
        let resp = forward(st, jid, NPU_PORT, serde_json::to_vec(&body).unwrap_or_default(), "/v1/chat/completions", true, None).await;
        // Calibration needs the metadata which was recorded in forward; re-read latest job is awkward.
        // Compute/update calibration inside forward via the tail? Instead use prompt estimate as fallback;
        // exact prompt_tokens is parsed from jobs ledger's latest archived job.
        if let Some(pt) = latest_job_prompt_tokens(jid) {
            calib_update(&model, pc, Some(pt));
        }
        return resp;
    }

    let cpu = cpu_models(&st).await;
    if model == "local" && gpu_models(&st).await.is_empty() && cpu.len() == 1 {
        model = cpu.keys().next().cloned().unwrap_or(model);
        body["model"] = json!(model);
    }
    if let Some(port) = cpu.get(&model).copied() {
        let jid = job_add(&model, "CPU", &format!("~{est} tok · :{port} · {client}"), "running");
        return forward(st, jid, port, serde_json::to_vec(&body).unwrap_or_default(), "/v1/chat/completions", false, None).await;
    }

    let requested = model.clone();
    let gpu = gpu_models(&st).await;
    if gpu.is_empty() {
        return refused(&model, "GPU", 503, "no GPU model loaded — start one in the llmnpu panel. (Still loading? Retry in a few seconds.)", Some(15));
    }
    if model == "local" {
        if gpu.len() == 1 {
            model = gpu.keys().next().cloned().unwrap_or(model);
            body["model"] = json!(model);
        } else {
            let mut names: Vec<String> = gpu.keys().cloned().collect();
            names.sort();
            return refused("local", "GPU", 503, &format!("'local' is ambiguous — several GPU models are loaded: {}.", names.join(", ")), None);
        }
    }
    if model == "judge" {
        if !gpu.contains_key("tev1-4b") {
            return refused(&requested, "GPU", 503, &format!("'{requested}' needs 'tev1-4b', which is not loaded. Start it in the llmnpu panel."), None);
        }
        model = "tev1-4b".into();
        body["model"] = json!(model);
    }
    if !gpu.contains_key(&model) {
        let loaded = gpu.iter().map(|(n, p)| format!("{n} (:{p})")).collect::<Vec<_>>().join(", ");
        return refused(&model, "GPU", 503, &format!("GPU is busy with {loaded}; '{model}' is not loaded. Stop/switch the GPU model in the panel."), None);
    }
    let port = gpu[&model];
    let jid = job_add(&model, "GPU", &format!("~{est} tok · :{port} · {client}"), "queued");
    let wait = gpu_queue_wait();
    let acquire = st.gate.acquire(wait).await;
    let permit = match acquire {
        AcquireResult::Full => {
            job_end(jid, "refused", &format!("GPU queue full ({} waiting)", gpu_queue_max()), None);
            return gateway_error(503, &format!("GPU queue is full ({} requests already waiting). Retry in ~10s.", gpu_queue_max()), Some(10));
        }
        AcquireResult::Timeout => {
            let (ijob, imodel, istarted) = { let g = st.gpu_info.lock().unwrap(); g.clone() };
            let held = format!("'{}' (job {}, {}s)", imodel.unwrap_or_default(), ijob.map(|x| x.to_string()).unwrap_or_else(|| "None".into()), (now_secs() - istarted.unwrap_or_else(now_secs)) as i64);
            job_end(jid, "refused", &format!("GPU still busy after {}s: {held}", wait as i64), None);
            return gateway_error(503, &format!("GPU stayed busy for {}s with {held}. Retry in ~10s.", wait as i64), Some(10));
        }
        AcquireResult::Acquired(p, w) => { let _ = w; p }
    };
    {
        let mut g = st.gpu_info.lock().unwrap();
        *g = (Some(jid), Some(model.clone()), Some(now_secs()));
    }
    let live = gpu_models(&st).await;
    if requested == "local" {
        if live.len() != 1 {
            job_end(jid, "error", "model changed while queued", None);
            {
                let mut g = st.gpu_info.lock().unwrap();
                *g = (None, None, None);
            }
            drop(permit);
            return gateway_error(503, "the loaded GPU model changed while this request was queued; retry.", Some(5));
        }
        model = live.keys().next().cloned().unwrap_or(model);
    } else if !live.contains_key(&model) {
        job_end(jid, "error", "model unloaded while queued", None);
        {
            let mut g = st.gpu_info.lock().unwrap();
            *g = (None, None, None);
        }
        drop(permit);
        return gateway_error(503, &format!("'{model}' is no longer loaded (the model changed while this request was queued); retry."), Some(5));
    }
    if body.get("model").and_then(|v| v.as_str()) != Some(model.as_str()) { body["model"] = json!(model); }
    job_start(jid, wait, Some(&model));
    let port = live.get(&model).copied().unwrap_or(port);
    // The permit and gpu_info live inside the response's JobGuard so the GPU
    // stays exclusively owned until the stream (or error response) truly ends.
    forward(st.clone(), jid, port, serde_json::to_vec(&body).unwrap_or_default(), "/v1/chat/completions", false, Some((permit, st))).await
}

fn filter_npu_messages(body: &mut Value) -> usize {
    let Some(msgs) = body.get("messages").and_then(|v| v.as_array()).cloned() else { return 0 };
    let mut kept = Vec::new();
    let mut dropped = 0usize;
    for m in msgs {
        let role = m.get("role").and_then(|v| v.as_str()).unwrap_or("");
        if role == "tool" { dropped += 1; continue; }
        if role == "assistant" {
            let no_content = match m.get("content") {
                None | Some(Value::Null) => true,
                Some(Value::String(s)) => s.is_empty(),
                Some(Value::Array(a)) => a.is_empty(),
                _ => false,
            };
            let no_tc = m.get("tool_calls").map(|v| v.is_null() || v.as_array().map(|a| a.is_empty()).unwrap_or(false)).unwrap_or(true);
            if no_content && no_tc { dropped += 1; continue; }
        }
        kept.push(m);
    }
    if dropped > 0 { body["messages"] = Value::Array(kept); }
    dropped
}

fn latest_job_prompt_tokens(jid: i64) -> Option<f64> {
    // The job ledger is the shared source of measured usage; read it back after forward.
    let data = load_jobs();
    let jobs = data.get("jobs").and_then(|v| v.as_array())?;
    let job = jobs.iter().find(|j| j.get("id").and_then(|v| v.as_i64()) == Some(jid))?;
    job.get("usage").and_then(|u| u.get("prompt_tokens")).and_then(|v| v.as_f64())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn thinking_channel_filter() {
        assert_eq!(strip_thought("a<|channel>thought<channel|>answer"), "aanswer");
        assert_eq!(strip_thought("<|channel>unterminated"), "");
        let mut f = ChannelFilter::new();
        assert_eq!(f.feed("hel"), "hel");
        let mut f = ChannelFilter::new();
        assert_eq!(f.feed("<|chan"), "");
        assert_eq!(f.feed("nel>secret<channel|>hi"), "hi");
        assert!(f.dropped);
        assert_eq!(f.finish(), "");
    }
    #[test]
    fn body_and_meta_helpers() {
        let body = json!({"messages": [{"role": "user", "content": "12345"}], "max_tokens": 10});
        assert_eq!(prompt_chars(&body), 5);
        assert_eq!(est_tokens(&body, 2.5), 12);
        let meta = response_meta(br#"{"usage":{"prompt_tokens":7},"timings":{"predicted_per_second":3.0}}"#);
        assert_eq!(meta["usage"]["prompt_tokens"], 7);
        let sse = response_meta(b"data: {\"choices\":[]}\n\ndata: [DONE]\n");
        assert_eq!(sse["sse_events"], 1);
    }
    #[test]
    fn answer_json_sanitized() {
        let raw = br#"{"choices":[{"message":{"content":"<|channel>think<channel|>Answer"}}]}"#;
        let clean = sanitize_answer_json(raw);
        let v: Value = serde_json::from_slice(&clean).unwrap();
        assert_eq!(v["choices"][0]["message"]["content"], "Answer");
    }
}

pub async fn run_gateway() -> Result<(), String> {
    let host = gateway_host();
    let state = Arc::new(GatewayState::new());
    let app = Router::new()
        .route("/health", get(health))
        .route("/v1/models", get(models))
        .route("/v1/decisions", post(decisions))
        .route("/v1/chat/completions", post(chat_completions))
        .with_state(state)
        .fallback(|| async { StatusCode::NOT_FOUND.into_response() });
    let addr = format!("{host}:8080");
    let listener = tokio::net::TcpListener::bind(&addr).await.map_err(|e| format!("bind {addr}: {e}"))?;
    migrate_ledger();
    recover_stale_jobs();
    println!("[gateway] serving on {host}:8080 -> backends {:?}", BACKEND_PORTS);
    println!("[gateway] job ledger: {}", jobs_path().display());
    axum::serve(listener, app).await.map_err(|e| e.to_string())
}
