use crate::config::Config;
use imap::types::{Flag, Uid};
use imap::Session;
use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::pki_types::{CertificateDer, ServerName, UnixTime};
use rustls::{ClientConfig, ClientConnection, DigitallySignedStruct, RootCertStore, SignatureScheme, StreamOwned};
use std::net::TcpStream;
use std::sync::Arc;

pub type TlsStream = StreamOwned<ClientConnection, TcpStream>;
pub type Conn = Session<TlsStream>;

#[derive(Debug)]
struct NoVerifier;
impl ServerCertVerifier for NoVerifier {
    fn verify_server_cert(&self, _end_entity: &CertificateDer<'_>, _intermediates: &[CertificateDer<'_>], _server_name: &ServerName<'_>, _ocsp: &[u8], _now: UnixTime) -> Result<ServerCertVerified, rustls::Error> {
        Ok(ServerCertVerified::assertion())
    }
    fn verify_tls12_signature(&self, _message: &[u8], _cert: &CertificateDer<'_>, _dss: &DigitallySignedStruct) -> Result<HandshakeSignatureValid, rustls::Error> {
        Ok(HandshakeSignatureValid::assertion())
    }
    fn verify_tls13_signature(&self, _message: &[u8], _cert: &CertificateDer<'_>, _dss: &DigitallySignedStruct) -> Result<HandshakeSignatureValid, rustls::Error> {
        Ok(HandshakeSignatureValid::assertion())
    }
    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        rustls::crypto::ring::default_provider().signature_verification_algorithms.supported_schemes()
    }
}

pub fn connect(cfg: &Config) -> Result<Conn, String> {
    let imap = &cfg.imap;
    if imap.host.is_empty() {
        return Err("[imap] host is not set in the config".into());
    }
    if !imap.ssl {
        return Err("STARTTLS/plain IMAP is not supported; set ssl = true".into());
    }
    let password = cfg.read_password()?;
    let _ = rustls::crypto::ring::default_provider().install_default();
    let config = if imap.tls_verify {
        let mut roots = RootCertStore::empty();
        roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
        ClientConfig::builder().with_root_certificates(roots).with_no_client_auth()
    } else {
        ClientConfig::builder().dangerous().with_custom_certificate_verifier(Arc::new(NoVerifier)).with_no_client_auth()
    };
    let tcp = TcpStream::connect((imap.host.as_str(), imap.port)).map_err(|e| format!("IMAP connect failed: {e}"))?;
    let server_name = ServerName::try_from(imap.host.clone()).map_err(|e| format!("invalid IMAP hostname: {e}"))?;
    let conn = ClientConnection::new(Arc::new(config), server_name).map_err(|e| format!("TLS setup failed: {e}"))?;
    let stream = StreamOwned::new(conn, tcp);
    let mut client = imap::Client::new(stream);
    client.read_greeting().map_err(|e| format!("IMAP greeting failed: {e}"))?;
    let session = client.login(&imap.username, password).map_err(|(e, _)| format!("IMAP login failed: {e}"))?;
    Ok(session)
}

pub fn flags_to_string(flags: &[Flag<'_>]) -> String {
    flags.iter().map(|f| match f {
        Flag::Seen => "\\Seen".to_string(),
        Flag::Answered => "\\Answered".to_string(),
        Flag::Flagged => "\\Flagged".to_string(),
        Flag::Deleted => "\\Deleted".to_string(),
        Flag::Draft => "\\Draft".to_string(),
        Flag::Recent => "\\Recent".to_string(),
        Flag::MayCreate => "\\*".to_string(),
        Flag::Custom(c) => c.to_string(),
    }).collect::<Vec<_>>().join(" ")
}

pub fn extract_flags(meta: &[u8]) -> String {
    if let Some(pos) = meta.windows(7).position(|w| w.eq_ignore_ascii_case(b"FLAGS (")) {
        let start = pos + 7;
        if let Some(end_rel) = meta[start..].iter().position(|&b| b == b')') {
            return String::from_utf8_lossy(&meta[start..start + end_rel]).to_string();
        }
    }
    String::new()
}

/// Fetch one full raw message (read-only) and its flags.
pub fn fetch_raw(client: &mut Conn, uid: u32) -> Result<Option<(String, Vec<u8>)>, String> {
    let fetches = client.uid_fetch(uid.to_string(), "(FLAGS BODY.PEEK[])")
        .map_err(|e| format!("FETCH uid {uid} failed: {e}"))?;
    for f in fetches.iter() {
        if let Some(body) = f.body() {
            return Ok(Some((flags_to_string(f.flags()), body.to_vec())));
        }
    }
    Ok(None)
}

pub fn uid_search_all(client: &mut Conn) -> Result<Vec<u32>, String> {
    let set = client.uid_search("ALL").map_err(|e| format!("SEARCH failed: {e}"))?;
    let mut uids: Vec<u32> = set.into_iter().map(|u| u as u32).collect();
    uids.sort_unstable();
    Ok(uids)
}

pub fn uid_search_since(client: &mut Conn, since: &str) -> Result<Vec<u32>, String> {
    let set = client.uid_search(format!("SINCE {since}")).map_err(|e| format!("SEARCH failed: {e}"))?;
    let mut uids: Vec<u32> = set.into_iter().map(|u| u as u32).collect();
    uids.sort_unstable();
    Ok(uids)
}

pub fn status(client: &mut Conn, folder: &str) -> Result<(Option<u32>, Option<u32>), String> {
    let raw = client.run_command_and_read_response(format!("STATUS \"{folder}\" (UIDVALIDITY UIDNEXT)"))
        .map_err(|e| format!("STATUS {folder} failed: {e}"))?;
    let text = String::from_utf8_lossy(&raw);
    let grab = |key: &str| -> Option<u32> {
        let idx = text.find(key)?;
        let rest = text[idx + key.len()..].trim_start();
        let digits: String = rest.chars().take_while(|c| c.is_ascii_digit()).collect();
        digits.parse::<u32>().ok()
    };
    Ok((grab("UIDVALIDITY"), grab("UIDNEXT")))
}

pub fn select(client: &mut Conn, folder: &str, readonly: bool) -> Result<(), String> {
    if readonly {
        client.examine(folder).map_err(|e| format!("EXAMINE {folder} failed: {e}"))?;
    } else {
        client.select(folder).map_err(|e| format!("SELECT {folder} failed: {e}"))?;
    }
    Ok(())
}

pub fn fetch_flags(client: &mut Conn, uid: u32) -> Result<Option<String>, String> {
    let fetches = client.uid_fetch(uid.to_string(), "(FLAGS)")
        .map_err(|e| format!("FETCH FLAGS uid {uid} failed: {e}"))?;
    for f in fetches.iter() {
        return Ok(Some(flags_to_string(f.flags())));
    }
    Ok(None)
}

pub fn fetch_flags_batch(client: &mut Conn, uids: &[u32]) -> Result<Vec<(u32, String)>, String> {
    if uids.is_empty() { return Ok(vec![]); }
    let set = uids.iter().map(|u| u.to_string()).collect::<Vec<_>>().join(",");
    let fetches = client.uid_fetch(set, "(FLAGS)")
        .map_err(|e| format!("FETCH FLAGS failed: {e}"))?;
    let mut out = Vec::new();
    for f in fetches.iter() {
        let uid = f.uid.map(|u| u as u32).unwrap_or(f.message as u32);
        out.push((uid, flags_to_string(f.flags())));
    }
    Ok(out)
}

pub fn fetch_part(client: &mut Conn, uid: u32, part_key: &str) -> Result<Option<Vec<u8>>, String> {
    let raw = client.run_command_and_read_response(format!("UID FETCH {uid} (BODY.PEEK[{part_key}])"))
        .map_err(|e| format!("FETCH part failed: {e}"))?;
    // Locate "BODY[<part>] {<len>}\r\n" and take exactly len bytes.
    let marker = format!("BODY[{part_key}]");
    let bytes = &raw;
    let mut search_from = 0usize;
    while let Some(rel) = find_subslice(&bytes[search_from..], marker.as_bytes()) {
        let pos = search_from + rel + marker.len();
        let rest = &bytes[pos..];
        if let Some(open) = rest.iter().position(|&b| b == b'{') {
            if let Some(close_rel) = rest[open..].iter().position(|&b| b == b'}') {
                let len_str = std::str::from_utf8(&rest[open + 1..open + close_rel]).unwrap_or("");
                if let Ok(len) = len_str.trim().parse::<usize>() {
                    let mut start = pos + open + close_rel + 1;
                    if bytes.get(start) == Some(&b'\r') { start += 1; }
                    if bytes.get(start) == Some(&b'\n') { start += 1; }
                    let end = (start + len).min(bytes.len());
                    return Ok(Some(bytes[start..end].to_vec()));
                }
            }
        }
        search_from = pos;
    }
    Ok(None)
}

fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || haystack.len() < needle.len() { return None; }
    haystack.windows(needle.len()).position(|w| w == needle)
}

pub fn set_flag(client: &mut Conn, uid: u32, add: bool) -> Result<(), String> {
    let op = if add { "+FLAGS" } else { "-FLAGS" };
    client.uid_store(uid.to_string(), format!("{op} (\\Flagged)"))
        .map_err(|e| format!("STORE uid {uid} failed: {e}"))?;
    Ok(())
}

// Keep imports used even when compiling tests/helpers.
#[allow(dead_code)]
fn _uid_type(_u: Uid) {}
