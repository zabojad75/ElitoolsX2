use serde::Deserialize;
use std::path::Path;

pub const DEFAULT_DB: &str = "mailstore.db";
pub const DEFAULT_CONFIG: &str = "config.toml";
pub const DEFAULT_STATIC: &str = "static";
pub const DEFAULT_ROOT: &str = ".";
pub const GATEWAY: &str = "http://127.0.0.1:8080";

#[derive(Debug, Clone, Deserialize, Default)]
pub struct Config {
    #[serde(default)]
    pub llm: LlmConfig,
    #[serde(default)]
    pub imap: ImapConfig,
    #[serde(default)]
    pub detection: Detection,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct LlmConfig {
    #[serde(default)]
    pub translate: TranslateConfig,
}

#[derive(Debug, Clone, Deserialize)]
pub struct TranslateConfig {
    #[serde(default = "default_gateway")]
    pub url: String,
    #[serde(default = "default_translate_model")]
    pub model: String,
    #[serde(default = "default_max_body")]
    pub max_body_chars: usize,
    #[serde(default)]
    pub temperature: f64,
    #[serde(default = "default_top_p")]
    pub top_p: f64,
    #[serde(default = "default_top_k")]
    pub top_k: i64,
    #[serde(default = "default_rep_penalty")]
    pub repetition_penalty: f64,
    #[serde(default = "default_translate_tokens")]
    pub max_tokens: usize,
}
impl Default for TranslateConfig {
    fn default() -> Self {
        Self {
            url: default_gateway(),
            model: default_translate_model(),
            max_body_chars: default_max_body(),
            temperature: 0.0,
            top_p: default_top_p(),
            top_k: default_top_k(),
            repetition_penalty: default_rep_penalty(),
            max_tokens: default_translate_tokens(),
        }
    }
}
fn default_gateway() -> String { GATEWAY.to_string() }
fn default_translate_model() -> String { "NPU/Hy-MT2-1.8B:Q4_0".into() }
fn default_max_body() -> usize { 4000 }
fn default_top_p() -> f64 { 0.6 }
fn default_top_k() -> i64 { 20 }
fn default_rep_penalty() -> f64 { 1.05 }
fn default_translate_tokens() -> usize { 1800 }

#[derive(Debug, Clone, Deserialize)]
pub struct ImapConfig {
    #[serde(default)]
    pub host: String,
    #[serde(default = "default_imap_port")]
    pub port: u16,
    #[serde(default = "default_true")]
    pub ssl: bool,
    #[serde(default = "default_true")]
    pub tls_verify: bool,
    #[serde(default)]
    pub username: String,
    #[serde(default)]
    pub password_file: String,
    #[serde(default)]
    pub folders: Vec<String>,
    #[serde(default)]
    pub me: String,
    #[serde(default)]
    pub my_names: Vec<String>,
}
impl Default for ImapConfig {
    fn default() -> Self {
        Self {
            host: String::new(),
            port: 993,
            ssl: true,
            tls_verify: true,
            username: String::new(),
            password_file: "imap.secret".into(),
            folders: vec!["INBOX".into()],
            me: String::new(),
            my_names: vec![],
        }
    }
}
fn default_imap_port() -> u16 { 993 }
fn default_true() -> bool { true }

#[derive(Debug, Clone, Deserialize)]
pub struct Detection {
    #[serde(default = "default_threshold")]
    pub threshold: f64,
    #[serde(default = "default_margin")]
    pub margin: f64,
}
impl Default for Detection {
    fn default() -> Self { Self { threshold: 0.35, margin: 1.4 } }
}
fn default_threshold() -> f64 { 0.35 }
fn default_margin() -> f64 { 1.4 }

impl Config {
    pub fn load(path: &Path) -> Self {
        let mut cfg: Self = match std::fs::read_to_string(path) {
            Ok(s) => toml::from_str(&s).unwrap_or_default(),
            Err(_) => Self::default(),
        };
        // Relative password_file entries are resolved against the config file.
        let pw = cfg.imap.password_file.clone();
        if !pw.is_empty() {
            let p = Path::new(&pw);
            if p.is_relative() {
                let base = match path.parent() {
                    Some(parent) if !parent.as_os_str().is_empty() => parent,
                    _ => Path::new("."),
                };
                cfg.imap.password_file = base.join(p).to_string_lossy().into_owned();
            }
        }
        cfg
    }
    pub fn load_default() -> Self {
        Self::load(Path::new(DEFAULT_CONFIG))
    }
    pub fn me(&self) -> String {
        if !self.imap.me.is_empty() { self.imap.me.clone() } else { self.imap.username.clone() }
    }
    pub fn read_password(&self) -> Result<String, String> {
        let path = &self.imap.password_file;
        let pwd = std::fs::read_to_string(path)
            .map_err(|_| format!("password file {path} not found"))?;
        let pwd = pwd.trim().to_string();
        if pwd.is_empty() || pwd.starts_with("PUT-YOUR") {
            return Err(format!("password file {path} has not been filled in"));
        }
        Ok(pwd)
    }
}
