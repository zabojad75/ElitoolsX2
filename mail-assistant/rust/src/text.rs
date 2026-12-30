use regex::Regex;
use rusqlite::{params, Connection};
use std::collections::{HashMap, HashSet};
use std::sync::OnceLock;

fn prefix_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)^(re|fw|fwd|tr|odp|aw|sv)\s*:\s*").unwrap())
}
fn url_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)(?:https?://|www\.)\S+").unwrap())
}
fn addr_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"[\w.+-]+@[\w.-]+").unwrap())
}
fn ws_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\s+").unwrap())
}
fn word_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"[^\W\d_]+").unwrap())
}
fn reply_header_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i).*(?:wrote:|napsal(?:a)?:|napisał(?:a)?:|original message|původní zpráva|wiadomość oryginalna).*$").unwrap())
}
fn quote_separator_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\s*_{8,}\s*$").unwrap())
}
fn quote_from_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\s*(?:From|Od|De|Von|Van|Da)\s*:").unwrap())
}
fn quote_when_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\s*(?:Sent|Wysłano|Datum|Gesendet|Date|Envoyé|Enviado)\s*:").unwrap())
}
fn auto_res() -> &'static [Regex; 2] {
    static RE: OnceLock<[Regex; 2]> = OnceLock::new();
    RE.get_or_init(|| [
        Regex::new(r"(?i)^\[?autoresponder\]?").unwrap(),
        Regex::new(r"(?i)^(automatyczna\s+odpowied|automatic\s+reply|auto\s*-?\s*reply|out\s+of\s+office|auto\s*:|nieobecno|nepřítomn)").unwrap(),
    ])
}

pub fn truncate_chars(s: &str, max: usize) -> String {
    s.chars().take(max).collect()
}

pub fn my_role_for(to_hdr: &str, cc_hdr: &str, me: &str, my_names: &[String]) -> String {
    let me = me.trim().to_lowercase();
    if me.is_empty() {
        return String::new();
    }
    let names: Vec<String> = my_names.iter()
        .map(|n| n.trim().to_lowercase())
        .filter(|n| !n.is_empty())
        .collect();
    let hit = |hdr: &str| -> bool {
        let low = hdr.to_lowercase();
        if addr_re().find_iter(&low).any(|m| m.as_str().to_lowercase() == me) {
            return true;
        }
        names.iter().any(|n| low.contains(n))
    };
    if hit(to_hdr) {
        "to".to_string()
    } else if hit(cc_hdr) {
        "cc".to_string()
    } else {
        "neither".to_string()
    }
}

pub fn addressing_note(my_role: &str) -> String {
    if my_role == "cc" {
        "\nAddressing: you are only in the Cc list of this email (not in To).".to_string()
    } else {
        String::new()
    }
}

pub fn clean_subject(subject: &str) -> String {
    let mut s = subject.trim().to_string();
    loop {
        let next = prefix_re().replace(&s, "").to_string();
        if next == s {
            break;
        }
        s = next;
    }
    ws_re().replace_all(&s, " ").trim().to_string()
}

pub fn thread_key(subject: &str) -> String {
    clean_subject(subject).to_lowercase()
}

pub fn asks_question(body: &str) -> i64 {
    let cleaned = clean_text(body);
    let own = url_re().replace_all(&cleaned, " ");
    if own.contains('?') { 1 } else { 0 }
}

pub fn own_text(body: &str) -> String {
    let own = clean_text(body).trim().to_string();
    if own.is_empty() { body.to_string() } else { own }
}

pub fn is_auto_reply(subject: &str) -> bool {
    let s = clean_subject(subject);
    let s = s.trim_start_matches(|c| c == '[' || c == '(').trim();
    auto_res().iter().any(|rx| rx.is_match(s))
}

#[derive(Debug, Clone)]
pub struct ReplyInfo {
    pub received: String,
    pub asks_question: i64,
    pub id: i64,
}

pub fn reply_context(state: &str, reply: Option<&ReplyInfo>) -> String {
    let Some(r) = reply else { return String::new() };
    match state {
        "closed" => format!(
            "\nThe recipient already replied to this email on {} and that reply closed the conversation. No further reply from the recipient is expected.",
            r.received
        ),
        "awaiting" => format!(
            "\nThe recipient replied with a question on {} and is still waiting for an answer. The thread is open pending the counterpart's response.",
            r.received
        ),
        _ => String::new(),
    }
}

pub fn reply_state(conn: &Connection, thread_key: &str, received: &str) -> rusqlite::Result<(String, Option<ReplyInfo>)> {
    let reply: Option<ReplyInfo> = conn.query_row(
        "SELECT received, asks_question, id FROM messages
         WHERE folder = 'INBOX/Sent' AND thread_key = ?
           AND datetime(received) > datetime(?)
         ORDER BY datetime(received) DESC LIMIT 1",
        params![thread_key, received],
        |r| Ok(ReplyInfo { received: r.get(0)?, asks_question: r.get(1)?, id: r.get(2)? }),
    ).ok();
    let Some(reply) = reply else { return Ok(("no_reply".into(), None)) };
    let newer: Option<i64> = conn.query_row(
        "SELECT 1 FROM messages
         WHERE folder <> 'INBOX/Sent' AND thread_key = ?
           AND datetime(received) > datetime(?)
         LIMIT 1",
        params![thread_key, reply.received],
        |r| r.get(0),
    ).ok();
    let state = if newer.is_some() {
        "closed"
    } else if reply.asks_question != 0 {
        "awaiting"
    } else {
        "closed"
    };
    Ok((state.to_string(), Some(reply)))
}

// ---------------- language detection ----------------

const CZECH_CHARS: &str = "áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ";
const POLISH_CHARS: &str = "ąćęłńóśźżĄĆĘŁŃÓŚŹŻ";

fn cz_words() -> &'static HashSet<&'static str> {
    static S: OnceLock<HashSet<&'static str>> = OnceLock::new();
    S.get_or_init(|| [
        "a","ale","aneb","bude","buďte","by","chcete","děkujeme","dobrý","jestli","je","ještě","jsem","kůň","máte","můžete","na","nebo","nové","o","od","po","prosím","před","přes","s","se","si","také","takto","této","ten","tento","tyto","u","vám","vaše","vaší","ve","viz","však","všechny","z","za","zde","že","zdravím","příloha","přílohy","smlouva","termin","termín","děkuji",
    ].into_iter().collect())
}
fn pl_words() -> &'static HashSet<&'static str> {
    static S: OnceLock<HashSet<&'static str>> = OnceLock::new();
    S.get_or_init(|| [
        "i","w","we","z","ze","na","do","nie","się","jest","są","to","że","jak","co","dla","od","po","przez","ale","lub","oraz","tak","już","będzie","może","proszę","dzień","dobry","dziękuję","pozdrawiam","ten","ta","te","tego","tej","przy","między","który","która","które","nas","was","ich","jego","jej","można","trzeba","witam","szanowni","państwo","załącznik","załączniki","umowa","termin","dziękujemy","prosimy","poniżej","powyżej",
    ].into_iter().collect())
}
fn en_words() -> &'static HashSet<&'static str> {
    static S: OnceLock<HashSet<&'static str>> = OnceLock::new();
    S.get_or_init(|| [
        "the","and","of","to","in","is","are","was","were","for","on","with","that","this","you","we","they","it","at","be","have","has","had","from","not","will","can","could","would","should","as","but","or","if","by","your","our","their","please","thanks","thank","dear","hi","hello","regards","best","attached","attachment","contract","deadline","meeting","email","mail","today","tomorrow",
    ].into_iter().collect())
}

pub fn clean_text(text: &str) -> String {
    let lines: Vec<&str> = text.split('\n').map(|l| l.strip_suffix('\r').unwrap_or(l)).collect();
    let mut out: Vec<&str> = Vec::new();
    for (i, line) in lines.iter().enumerate() {
        if line.trim_start().starts_with('>') {
            continue;
        }
        if quote_separator_re().is_match(line) || reply_header_re().is_match(line) {
            break;
        }
        if quote_from_re().is_match(line) {
            let end = (i + 6).min(lines.len());
            if lines[i + 1..end].iter().any(|l| quote_when_re().is_match(l)) {
                break;
            }
        }
        out.push(line);
    }
    truncate_chars(&out.join("\n"), 2500)
}

fn round3(x: f64) -> f64 { (x * 1000.0).round() / 1000.0 }

pub fn language_score(text: &str, lang: &str) -> f64 {
    if text.is_empty() { return 0.0; }
    let (chars, words, diac_div, word_div, diac_w): (HashSet<char>, &HashSet<&str>, f64, f64, f64) =
        match lang {
            "cs" => (CZECH_CHARS.chars().collect(), cz_words(), 0.10, 0.18, 0.6),
            "pl" => (POLISH_CHARS.chars().collect(), pl_words(), 0.08, 0.16, 0.6),
            _ => (HashSet::new(), en_words(), 0.01, 0.25, 0.0),
        };
    let letters: Vec<char> = text.chars().filter(|c| c.is_alphabetic()).collect();
    if letters.is_empty() { return 0.0; }
    let diac = letters.iter().filter(|c| chars.contains(c)).count() as f64 / letters.len() as f64;
    let low = text.to_lowercase();
    let tokens: Vec<&str> = word_re().find_iter(&low).map(|m| m.as_str()).collect();
    if tokens.is_empty() {
        return round3(((diac / diac_div) * diac_w).min(1.0));
    }
    let hits = tokens.iter().filter(|t| words.contains(*t)).count() as f64 / tokens.len() as f64;
    let word_w = 1.0 - diac_w;
    let score = (diac / diac_div) * diac_w + (hits / word_div) * word_w;
    round3(score.min(1.0))
}

pub fn scores(text: &str) -> HashMap<String, f64> {
    let mut m = HashMap::new();
    for lang in ["cs", "pl", "en"] {
        m.insert(lang.to_string(), language_score(text, lang));
    }
    m
}

pub fn detect_language(text: &str, threshold: f64, margin: f64) -> (String, HashMap<String, f64>) {
    let all = scores(&clean_text(text));
    let mut ranked: Vec<f64> = all.values().copied().collect();
    ranked.sort_by(|a, b| b.partial_cmp(a).unwrap_or(std::cmp::Ordering::Equal));
    let (lang, best) = all.iter().max_by(|a, b| a.1.partial_cmp(b.1).unwrap_or(std::cmp::Ordering::Equal))
        .map(|(k, v)| (k.clone(), *v)).unwrap_or(("und".into(), 0.0));
    let second = *ranked.get(1).unwrap_or(&0.0);
    if best >= threshold && best >= margin * second.max(0.01) {
        (lang, all)
    } else {
        ("und".into(), all)
    }
}

pub fn strip_think(text: &str) -> String {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| Regex::new(r"(?s)<\s*think\s*>.*?(?:<\s*/\s*think\s*>|$)").unwrap());
    re.replace_all(text, "").trim().to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn subject_and_thread_keys() {
        assert_eq!(clean_subject("Re: Fwd:  Project   X "), "Project X");
        assert_eq!(thread_key("RE: Project"), "project");
        assert_eq!(clean_subject("Odp: Faktura"), "Faktura");
    }

    #[test]
    fn addressing_roles() {
        let names = vec!["Fabien Courtellemont".to_string()];
        assert_eq!(my_role_for("Fabien <me@example.com>", "x@example.com", "me@example.com", &names), "to");
        assert_eq!(my_role_for("x@example.com", "Me <ME@example.com>", "me@example.com", &names), "cc");
        assert_eq!(my_role_for("x@example.com", "", "me@example.com", &names), "neither");
        assert_eq!(my_role_for("x@example.com", "", "", &names), "");
    }

    #[test]
    fn question_and_auto_reply_helpers() {
        assert_eq!(asks_question("Can you send it? https://x.test/a?b=1"), 1);
        assert_eq!(asks_question("See https://x.test/a?b=1"), 0);
        assert_eq!(asks_question("Can you help?\n\n> Was it done?"), 1);
        assert!(is_auto_reply("Re: Fwd: [Autoresponder] away"));
        assert!(is_auto_reply("Automatyczna odpowiedź: urlop"));
        assert!(!is_auto_reply("Automatic transmission report"));
    }

    #[test]
    fn clean_text_drops_quotes() {
        let body = "Thanks, done.\n\nOn Mon, Jan 1, 2026, Bob wrote:\n> deadline today\n> thanks";
        let own = own_text(body);
        assert_eq!(own.trim(), "Thanks, done.");
        assert_eq!(own_text("> only quote"), "> only quote");
        assert_eq!(clean_text("Hi\n________\nold"), "Hi");
        assert_eq!(clean_text("Hi\n\nFrom: A\nSent: today\nold"), "Hi\n");
    }

    #[test]
    fn language_detection_heuristics() {
        let s1 = "Dobrý den, prosím pošlete smlouvu a přílohu. Děkuji.";
        let (cs, sc) = detect_language(s1, 0.35, 1.4);
        assert_eq!(cs, "cs", "scores={sc:?} cleaned={:?}", clean_text(s1));
        let (pl, _) = detect_language("Dzień dobry, proszę przesłać umowę i załącznik. Dziękuję.", 0.35, 1.4);
        let (en, _) = detect_language("Hello, please send the contract and the attachment today. Thank you.", 0.35, 1.4);
        assert_eq!(pl, "pl");
        assert_eq!(en, "en");
    }
}
