#!/usr/bin/env python3
"""mail-assistant web server: single-page dashboard over the local mail store."""
import base64
import json
import os
import quopri
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote

import fetch_imap
import mailutil
from ingest import extract_flags
from langdetect import detect_language
from schema import init_db as schema_init_db

ROOT = Path(__file__).resolve().parent
DB = str(ROOT / "mailstore.db")
STATIC = ROOT / "static"
CONFIG = ROOT / "config.toml"
GATEWAY = "http://127.0.0.1:8080"  # OpenAI-compatible router for every backend
GEMMA = GATEWAY                    # legacy name (NPU geniex / translation calls)
JUDGE_MODEL = "tev1-4b"            # GPU judge model; the panel may load it on
                                   # any GPU slot
DECIDE_MODEL = os.environ.get("JUDGE_DECIDE_MODEL",
                              "LiquidAI/d1-2B-GGUF:Q4_0")  # NPU decision lane
SENT_FOLDER = "INBOX/Sent"
TARGET_LANGS = {"en": "English", "pl": "Polish", "cs": "Czech"}
PROPOSAL_DAYS = 7          # judge suggestions only cover recent mail
PROPOSAL_LIMIT = 50
MAX_REQUEST_BYTES = 1024 * 1024
# Local-only by default. Use MAIL_ASSISTANT_HOST only when deliberate LAN
# exposure is wanted, and pair it with authenticated network controls.
SERVER_HOST = os.environ.get("MAIL_ASSISTANT_HOST", "127.0.0.1")
_ALLOWED_HOSTS = {
    "localhost", "127.0.0.1", "::1",
    *[h.strip().lower() for h in
      os.environ.get("MAIL_ASSISTANT_ALLOWED_HOSTS", "").split(",") if h.strip()],
}
if SERVER_HOST not in ("0.0.0.0", "::"):
    _ALLOWED_HOSTS.add(SERVER_HOST.lower())

# New Outlook for Windows registers only ms-outlook/mailto/webcal protocols and
# has no documented search or per-message URI; OWA deep links are undocumented
# and the OWA endpoints are blocked on this network. So double-click launches
# the app and puts the exact subject on the clipboard: Ctrl+E, Ctrl+V, Enter.
OUTLOOK_APP_URI = "ms-outlook:"

# Judge suggestions: recent, active, judged as needing attention, not yet
# flagged in Outlook, not in Sent, not removed by the user, and addressed
# directly (my_role <> 'cc' — mail where the user is only in Cc is never
# proposed; the TODO list stays purely flag-driven, so a Cc-only mail the
# user flags in Outlook still shows up there). Replies are filtered separately
# (reply_state), because "answered" is not the same as "closed" — a reply that
# asks a question keeps the thread open.
_PROPOSAL_BASE = """m.status = 'active'
    AND m.folder <> ?
    AND m.received >= ?
    AND COALESCE(cl.dismissed, 0) = 0
    AND instr(lower(m.flags), '\\flagged') = 0
    AND m.my_role <> 'cc'"""

_VERDICT_WHERE = """cl.needs_reply IS NOT NULL
    AND (cl.needs_reply = 1 OR cl.due = 'today' OR cl.urgency = 'hi')"""

_PROPOSAL_COLS = """m.id, m.received, m.from_name, m.from_addr, m.subject,
                    m.thread_key, cl.needs_reply, cl.due, cl.urgency,
                    cl.reason, cl.summary"""


def proposal_rows(db):
    """Proposed-for-TODO candidates, with the reply state resolved.

    Two sources, deduplicated and capped:
      * verdict-qualifying mail whose thread isn't closed;
      * "awaiting answer" threads (our reply asked a question and nothing came
        back) — proposed even if the judge saw no action, because the user
        explicitly wants open questions tracked.
    """
    args = (SENT_FOLDER, _proposal_cutoff())
    verdict = [dict(r) for r in db.execute(
        f"""SELECT {_PROPOSAL_COLS}
            FROM messages m LEFT JOIN classify cl ON cl.msg_rowid = m.id
            WHERE {_PROPOSAL_BASE} AND {_VERDICT_WHERE}
            ORDER BY CASE cl.urgency WHEN 'hi' THEN 0 WHEN 'md' THEN 1 ELSE 2 END,
                     cl.needs_reply DESC, m.received DESC
            LIMIT ?""", args + (PROPOSAL_LIMIT,))]
    pending = [dict(r) for r in db.execute(
        f"""SELECT {_PROPOSAL_COLS}
            FROM messages m LEFT JOIN classify cl ON cl.msg_rowid = m.id
            WHERE {_PROPOSAL_BASE}
            ORDER BY m.received DESC LIMIT 200""", args)]

    out, seen = [], set()
    for source, only_awaiting in ((verdict, False), (pending, True)):
        for m in source:
            if m["id"] in seen:
                continue
            if mailutil.is_auto_reply(m["subject"]):
                continue  # out-of-office mail is never a TODO suggestion
            state, reply = mailutil.reply_state(db, m)
            if only_awaiting and state != "awaiting":
                continue
            if not only_awaiting and state == "closed":
                continue
            m["reply_state"] = state
            m["reply_date"] = reply["received"] if reply else None
            out.append(m)
            seen.add(m["id"])
            if len(out) >= PROPOSAL_LIMIT:
                break
        if len(out) >= PROPOSAL_LIMIT:
            break
    # Stable sort: newest first, then urgency / needs-reply rank.
    out.sort(key=lambda m: m["received"] or "", reverse=True)
    out.sort(key=lambda m: (
        0 if m.get("urgency") == "hi" else 1 if m.get("urgency") == "md" else 2,
        -(m.get("needs_reply") or 0)))
    return out


def _proposal_cutoff():
    return (datetime.now() - timedelta(days=PROPOSAL_DAYS)).strftime("%Y-%m-%d")


def _set_clipboard(text):
    """Put Unicode text on the Windows clipboard (PowerShell, base64-safe)."""
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    ps = ("[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('%s'))"
          " | Set-Clipboard" % encoded)
    argv = ["/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
            "-NoProfile", "-Command", ps]
    if not os.path.exists(argv[0]):
        return False
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=20)
        return proc.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def open_in_outlook(msg_id):
    """Bring new Outlook to the front with the message subject on the clipboard.

    There is no documented per-message URI for new Outlook and OWA is not
    reachable from this machine, so open the app (ms-outlook:) and preload the
    exact subject; the search is completed with Ctrl+E, Ctrl+V, Enter.
    """
    db = db_connect()
    msg = db.execute("SELECT subject FROM messages WHERE id = ?",
                     (msg_id,)).fetchone()
    db.close()
    if msg is None:
        return None
    query = mailutil.clean_subject(msg["subject"] or "") or " "
    clipboard = _set_clipboard(query)
    cmd = "/mnt/c/Windows/System32/cmd.exe"
    if not os.path.exists(cmd):
        return {"error": "cmd.exe is not reachable from WSL (interop disabled)"}
    try:
        proc = subprocess.run([cmd, "/c", "start", "", OUTLOOK_APP_URI],
                              capture_output=True, text=True, timeout=15)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"launch failed: {exc}"}
    if proc.returncode != 0:
        return {"error": f"launch failed (exit {proc.returncode}): "
                         f"{(proc.stderr or '').strip()[-200:]}"}
    return {"opened": True, "method": "ms-outlook", "query": query,
            "clipboard": clipboard}

# Manual "update mail" job (ingest, then judge when its backend is up).
_update_lock = threading.Lock()
JUDGE_BATCH = 100          # messages judged per update; the rest is reported
_update_state = {"running": False, "phase": "", "ok": None,
                 "output": "", "started": None, "finished": None,
                 "progress": {"done": 0, "total": None},
                 "judge_last": None, "judged_now": 0}


def db_connect():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


_TRANSLATIONS_DDL = """
    -- One row per (message, target language): CZ/PL/EN translations cache.
    CREATE TABLE IF NOT EXISTS translations (
        msg_rowid  INTEGER NOT NULL REFERENCES messages(id),
        lang       TEXT NOT NULL,          -- en | pl | cs
        subject    TEXT, body TEXT,
        created_at TEXT DEFAULT (datetime('now')),
        PRIMARY KEY (msg_rowid, lang)
    );
"""


def init_db(db):
    # Shared schema (messages/classify/FTS + sync triggers); server-only table on top.
    schema_init_db(db)
    _migrate_translations(db)
    db.commit()


def _migrate_translations(db):
    """Upgrade the old English-only cache to one row per (message, language)."""
    cols = [r[1] for r in db.execute("PRAGMA table_info(translations)")]
    if not cols:
        db.executescript(_TRANSLATIONS_DDL)
        return
    if "lang" in cols:
        return
    db.execute("ALTER TABLE translations RENAME TO translations_legacy")
    db.executescript(_TRANSLATIONS_DDL)
    db.execute("""INSERT OR IGNORE INTO translations
                      (msg_rowid, lang, subject, body, created_at)
                  SELECT msg_rowid, 'en', subject_en, body_en, created_at
                  FROM translations_legacy""")
    db.execute("DROP TABLE translations_legacy")


def get_kpis():
    db = db_connect()
    total = db.execute("SELECT COUNT(*) c FROM messages WHERE status = 'active'").fetchone()["c"]
    judged = db.execute("""SELECT COUNT(*) c FROM messages m
                           JOIN classify cl ON cl.msg_rowid = m.id
                           WHERE m.status = 'active'
                             AND cl.needs_reply IS NOT NULL""").fetchone()["c"]
    needs_reply = db.execute("""SELECT COUNT(*) c FROM messages m
                                JOIN classify cl ON cl.msg_rowid = m.id
                                WHERE cl.needs_reply = 1 AND m.status = 'active'""").fetchone()["c"]
    flagged = db.execute("""SELECT COUNT(*) c FROM messages
                            WHERE status = 'active' AND folder <> ?
                              AND instr(lower(flags), '\\flagged') > 0""",
                         (SENT_FOLDER,)).fetchone()["c"]
    proposals = len(proposal_rows(db))
    folders = [dict(r) for r in db.execute(
        "SELECT folder, COUNT(*) count FROM messages WHERE status = 'active' GROUP BY folder ORDER BY count DESC")]
    recent = [dict(r) for r in db.execute(
        """SELECT m.id, m.received, m.from_name, m.from_addr, m.subject,
                  (SELECT needs_reply FROM classify cl WHERE cl.msg_rowid = m.id) needs_reply,
                  (SELECT summary FROM classify cl WHERE cl.msg_rowid = m.id) summary
           FROM messages m WHERE m.status = 'active'
           ORDER BY received DESC LIMIT 60""")]
    if recent:
        ids = [r["id"] for r in recent]
        marks = ",".join("?" * len(ids))
        by_msg = {}
        for a in db.execute(
                f"""SELECT id, msg_rowid, filename, content_type, size
                    FROM attachments WHERE msg_rowid IN ({marks})
                    ORDER BY id""", ids):
            by_msg.setdefault(a["msg_rowid"], []).append(dict(a))
        for r in recent:
            r["attachments"] = by_msg.get(r["id"], [])
    db.close()
    return {"total": total, "judged": judged, "needs_reply": needs_reply,
            "flagged": flagged, "proposed": proposals, "folders": folders,
            "recent": _group_threads(recent), "judge": _judge_status()}


def _detection_settings():
    """[detection] threshold/margin from config (heuristic source detection)."""
    try:
        with open(CONFIG, "rb") as fh:
            det = tomllib.load(fh).get("detection", {})
        return float(det.get("threshold", 0.35)), float(det.get("margin", 1.4))
    except Exception:  # noqa: BLE001
        return 0.35, 1.4


def _translate_settings():
    """[llm.translate] backend settings, with Hy-MT2-on-NPU defaults.

    The gateway on :8080 routes any ``NPU/`` model id to the Hexagon NPU.
    Keeping this in config lets the translation backend be swapped without a
    code change (e.g. back to NPU/Qwen3-8B or a GPU model).
    """
    defaults = {
        "url": GATEWAY,
        "model": "NPU/Hy-MT2-1.8B:Q4_0",
        "max_body_chars": 4000,
        "temperature": 0.0,
        "top_p": 0.6,
        "top_k": 20,
        "repetition_penalty": 1.05,
        "max_tokens": 1800,
    }
    try:
        with open(CONFIG, "rb") as fh:
            cfg = tomllib.load(fh).get("llm", {}).get("translate", {})
    except Exception:  # noqa: BLE001
        cfg = {}
    out = dict(defaults)
    for key in ("url", "model"):
        if isinstance(cfg.get(key), str) and cfg[key].strip():
            out[key] = cfg[key].strip()
    for key in ("max_body_chars", "max_tokens"):
        try:
            out[key] = int(cfg[key])
        except (KeyError, TypeError, ValueError):
            pass
    for key in ("temperature", "top_p", "top_k", "repetition_penalty"):
        try:
            out[key] = float(cfg[key])
        except (KeyError, TypeError, ValueError):
            pass
    out["top_k"] = int(out["top_k"])
    return out


def translate_message(msg_id, target_lang="en"):
    """Translate subject + body to en/pl/cs with the local model, cached.

    A light heuristic detects the source language first: translating a message
    into the language it is already in is a no-op reported as ``already``.
    The backend (Hy-MT2 on the NPU by default) is configured in [llm.translate].
    """
    target_lang = (target_lang or "en").lower()
    if target_lang not in TARGET_LANGS:
        return {"error": f"unsupported target_lang {target_lang!r} (use en, pl or cs)"}
    settings = _translate_settings()
    db = db_connect()
    cached = db.execute(
        "SELECT subject, body FROM translations WHERE msg_rowid = ? AND lang = ?",
        (msg_id, target_lang)).fetchone()
    if cached:
        db.close()
        return {"lang": target_lang, "subject": cached["subject"],
                "body": cached["body"], "cached": True}
    msg = db.execute("SELECT subject, body_text FROM messages WHERE id = ?",
                     (msg_id,)).fetchone()
    if msg is None:
        db.close()
        return None

    threshold, margin = _detection_settings()
    source_lang, _scores = detect_language(
        (msg["subject"] or "") + "\n" + (msg["body_text"] or ""),
        threshold, margin)
    if source_lang == target_lang:
        db.close()
        return {"lang": target_lang, "subject": msg["subject"],
                "body": msg["body_text"], "cached": False,
                "source_lang": source_lang, "already": True}

    language = TARGET_LANGS[target_lang]
    subj_marker = f"SUBJECT_{target_lang.upper()}"
    body_marker = f"BODY_{target_lang.upper()}"
    # Keep the prompt inside the NPU's fixed 4096-token window: the source
    # comes first, then the translation instruction and the output markers.
    # This is the format that reliably yields both markers from Hy-MT2.
    payload = {
        "model": settings["model"],
        "messages": [
            {"role": "user", "content": (
                f"Subject: {msg['subject']}\n\n"
                f"Body:\n{(msg['body_text'] or '')[:settings['max_body_chars']]}\n\n"
                f"Translate this email to {language}. Reply in exactly "
                f"this format:\n{subj_marker}: <translated subject>\n"
                f"{body_marker}:\n<translated body>")}],
        "temperature": settings["temperature"],
        "top_p": settings["top_p"],
        "top_k": settings["top_k"],
        "repetition_penalty": settings["repetition_penalty"],
        "max_tokens": settings["max_tokens"]}
    req = urllib.request.Request(settings["url"] + "/v1/chat/completions",
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read())
        content = data["choices"][0]["message"]["content"].strip()
    except Exception as exc:  # noqa: BLE001
        db.close()
        return {"error": f"translation backend failed: {exc}"}
    # Drop any think block; then parse the markers on the original-case output
    # so the translation keeps its casing (see README known issue 3).
    content = re.sub(r"<\s*think\s*>.*?(?:<\s*/\s*think\s*>|$)", "",
                     content, flags=re.S).strip()

    subject_t, body_t = msg["subject"], content
    subj_m = re.search(rf"(?i)\b{subj_marker}\s*:\s*", content)
    body_m = re.search(rf"(?i)\b{body_marker}\s*:\s*", content)
    if subj_m and body_m and body_m.start() > subj_m.end():
        subject_t = " ".join(content[subj_m.end():body_m.start()].split())
        body_t = content[body_m.end():].strip()
    elif subj_m:
        subject_t = " ".join(content[subj_m.end():].split())
    elif body_m:
        body_t = content[body_m.end():].strip()

    db.execute("""INSERT OR REPLACE INTO translations
                      (msg_rowid, lang, subject, body)
                  VALUES (?, ?, ?, ?)""",
               (msg_id, target_lang, subject_t, body_t))
    db.commit()
    db.close()
    return {"lang": target_lang, "subject": subject_t, "body": body_t,
            "cached": False, "source_lang": source_lang}


def summarize_message(msg_id):
    """One-sentence summary of a message via the local NPU model. Cached.

    On demand only (never during screening): the result is stored in
    classify.summary and reused on later clicks. Works for any message, judged
    or not; a summary-only classify row is valid (judge fills verdicts later).
    """
    db = db_connect()
    cached = db.execute("SELECT summary FROM classify WHERE msg_rowid = ?",
                        (msg_id,)).fetchone()
    if cached and cached["summary"]:
        db.close()
        return {"summary": cached["summary"], "cached": True}
    msg = db.execute("SELECT subject, body_text FROM messages WHERE id = ?",
                     (msg_id,)).fetchone()
    if msg is None:
        db.close()
        return None

    payload = {
        "model": "NPU/Qwen3-8B:W4A16",
        "messages": [
            {"role": "system", "content": "You summarize emails in one short sentence."},
            {"role": "user", "content": (
                f"Subject: {msg['subject']}\n\n{msg['body_text'][:4000]}\n\n"
                "/no_think\nSummarize this email in one short sentence (max 25 "
                "words): what it asks, announces or requires. Reply with the "
                "sentence only.")}],
        "temperature": 0.0, "max_tokens": 80}
    req = urllib.request.Request(GEMMA + "/v1/chat/completions",
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read())
        content = data["choices"][0]["message"]["content"].strip()
    except Exception as exc:  # noqa: BLE001
        db.close()
        return {"error": f"summary backend failed: {exc}"}
    summary = re.sub(r"<\s*think\s*>.*?(?:<\s*/\s*think\s*>|$)", "",
                     content, flags=re.S).strip()
    if not summary:
        db.close()
        return {"error": "the summary model returned an empty response"}
    db.execute("""INSERT INTO classify (msg_rowid, summary, judged_at)
                  VALUES (?, ?, datetime('now'))
                  ON CONFLICT(msg_rowid) DO UPDATE SET summary = excluded.summary""",
               (msg_id, summary))
    db.commit()
    db.close()
    return {"summary": summary, "cached": False}


def _fts_query(raw, joiner=" "):
    """Quote each whitespace token so user input can't inject FTS5 syntax."""
    tokens = []
    for tok in raw.split():
        tokens.append('"' + tok.replace('"', '""') + '"')
    return joiner.join(tokens)


def search_messages(query, limit=50):
    """Full-text search over subject/from/body via the msg_fts index."""
    db = db_connect()
    try:
        rows = db.execute(
            """SELECT m.id, m.folder, m.received, m.from_name, m.from_addr,
                      m.subject,
                      snippet(msg_fts, 3, '[', ']', '…', 12) AS snippet
               FROM msg_fts
               JOIN messages m ON m.id = msg_fts.rowid
               WHERE msg_fts MATCH ?
               ORDER BY rank
               LIMIT ?""", (_fts_query(query), limit)).fetchall()
        return {"query": query, "results": [dict(r) for r in rows]}
    except sqlite3.OperationalError as exc:
        return {"error": f"invalid query: {exc}"}
    finally:
        db.close()


_DATE_WORDS = r"(today|this morning|yesterday|this week)"
_TEMPORAL_PATTERNS = (
    # "emails received today", "mail from yesterday", "what did I get today"
    r"\b(?:received|receive|got|get|sent|send|arrived|arrive|from)\b"
    r"[^?.!]{0,40}\b" + _DATE_WORDS + r"\b",
    # "today's emails", "yesterday's mail"
    r"\b" + _DATE_WORDS + r"'s\s+(?:emails?|mail|messages?)\b",
    # "emails today", "messages from today", "mail received this week"
    r"\b(?:emails?|mail|messages?)\s+(?:(?:received|sent|from)\s+)?"
    + _DATE_WORDS + r"\b",
)


def _temporal_window(question):
    """Map receipt-time words to an inclusive-start/exclusive-end date window.

    Only phrases about when mail was *received* ("emails received today",
    "what did I get today") narrow the search. Questions like "which emails
    should I deal with today?" are about deadlines, not arrival, so they keep
    the whole mailbox in scope.
    """
    q = question.lower()
    today = datetime.now().date()
    word = None
    for pattern in _TEMPORAL_PATTERNS:
        match = re.search(pattern, q)
        if match:
            word = match.group(1)
            break
    if word in ("today", "this morning"):
        start, end = today, today + timedelta(days=1)
    elif word == "yesterday":
        start, end = today - timedelta(days=1), today
    elif word == "this week":
        start = today - timedelta(days=today.weekday())
        end = today + timedelta(days=1)
    else:
        return None
    return start.isoformat(), end.isoformat()


# Words that carry no retrieval signal in mail questions ("did I already
# reply to David Philipp's UTK letter" -> david, philipp, utk, letter).
_ASK_STOPWORDS = {
    "a", "an", "and", "any", "are", "as", "at", "be", "been", "but", "can",
    "couple", "did", "do", "does", "for", "from", "got", "had", "has",
    "have", "he", "her", "here", "him", "his", "how", "i", "if", "in",
    "into", "is", "it", "its", "just", "last", "me", "my", "no", "not",
    "of", "on", "or", "our", "please", "said", "say", "says", "she",
    "should", "so", "some", "tell", "than", "that", "the", "their", "them",
    "then", "there", "these", "they", "this", "those", "to", "too", "us",
    "was", "we", "were", "what", "when", "which", "who", "why", "will",
    "with", "would", "you", "your",
    # universal quantifiers carry no retrieval signal
    "all", "each", "every",
    # mail nouns that match almost every row
    "about", "already", "answer", "answers", "ask", "asked", "asking",
    "asks", "back", "because", "come", "could", "day", "days", "email",
    "emails", "few", "find", "get", "give", "know", "letter", "letters",
    "mail", "mails", "many", "message", "messages", "more", "most",
    "much", "note", "notes", "number", "question", "questions", "reply",
    "replied", "replies", "respond", "responded", "response", "responses",
    "send", "sent", "several", "still", "tell", "thanks", "thing",
    "things", "think", "today", "total", "want", "way", "week", "weeks",
    "morning", "wrote", "yes", "yesterday",
    # attachment words belong to the attachments table, not body search
    "attached", "attachment", "attachments", "document", "documents",
    "file", "files", "priloha", "prilohy", "příloha", "přílohy",
    "zalacznik", "zalaczniki", "załącznik", "załączniki",
}

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _ask_terms(question):
    """Split a question into (email addresses, keyword terms).

    Addresses get a direct from/to lookup (from_addr is not in the FTS
    index); the remaining words are FTS keywords, minus stopwords and
    possessives ("Philipp's" -> philipp). Keeps quoted phrases intact so
    "Odstawienie skladu" can match as a phrase when it survives cleaning.
    """
    emails = [e.lower() for e in _EMAIL_RE.findall(question)]
    rest = _EMAIL_RE.sub(" ", question)
    terms = []
    for tok in rest.split():
        low = tok.lower().strip(".,;:!?\"'()")
        if low.endswith("'s") or low.endswith("\u2019s"):
            low = low[:-2]
        if len(low) < 2 or low in _ASK_STOPWORDS:
            continue
        terms.append(low)
    return emails, terms


def _person_rows(db, emails, window, limit=40):
    """Messages to/from the given addresses, newest first.
    Covers both directions: incoming (from_addr) and the user's own sent
    replies (to_cc), so "did I reply to X?" retrieves the whole exchange.
    Sent rows often carry the recipient as a display name rather than an
    address, so the address local part ("someone") is also matched
    as a name pattern.
    """
    rows, seen = [], set()
    for addr in emails:
        cond = ["from_addr = ?", "to_cc LIKE ?"]
        args = [addr, f"%{addr}%"]
        local = addr.split("@", 1)[0]
        if len(local) >= 4 and ("." in local or "_" in local or "-" in local):
            namepat = "%" + re.sub(r"[._-]+", "%", local) + "%"
            cond.append("to_cc LIKE ?")
            args.append(namepat)
        sql = ("SELECT id, folder, thread_key, received, from_name, from_addr, "
               "subject, body_text, to_cc, '' AS ctx FROM messages "
               "WHERE (" + " OR ".join(cond) + ")")
        if window:
            sql += " AND received >= ? AND received < ?"
            args.extend(window)
        sql += " ORDER BY received DESC LIMIT ?"
        args.append(limit)
        for r in db.execute(sql, args):
            if r["id"] not in seen:
                seen.add(r["id"])
                rows.append(r)
    return rows


def _ask_fts_query(terms, joiner=" AND "):
    """FTS expression for ask retrieval.

    Czech/Polish questions carry case endings the mail may not share
    ("datovou schránku" vs "datová schránka"), so longer terms match by
    stem prefix (drop the last 1-2 chars, then *): "datovou" -> "datov*"
    still hits "datová". Short terms stay exact. Each term is quoted so
    user text can't inject FTS5 syntax.
    """
    parts = []
    for t in terms:
        q = '"' + t.replace('"', '""') + '"'
        if len(t) >= 6:
            parts.append('"' + t[:-2].replace('"', '""') + '"*')
        elif len(t) == 5:
            parts.append('"' + t[:-1].replace('"', '""') + '"*')
        else:
            parts.append(q)
    return joiner.join(parts)


def _fts_rows(db, question, window):
    """Excerpts for the question, restricted to a date window when asked.

    Retrieval strategy (fixes "one name word floods the answer"):
    1. Addresses in the question get a direct from/to match.
    2. Remaining keywords are AND-joined — every term must hit — so
       multi-word questions no longer rank any single-word match.
    3. If AND is too strict (or nothing matched), fall back to OR.
    A malformed query is treated as "no keyword hits" so callers fall back
    to the newest mail instead of failing the whole request.
    """
    emails, terms = _ask_terms(question)
    rows, fts_ids = [], set()

    def fts_match(joiner):
        sql = ("SELECT m.id, m.folder, m.thread_key, m.received, m.from_name, "
               "m.from_addr, m.subject, m.to_cc, m.body_text, "
               "snippet(msg_fts, 3, '', '', '…', 10) AS ctx "
               "FROM msg_fts JOIN messages m ON m.id = msg_fts.rowid "
               "WHERE msg_fts MATCH ?")
        args = [_ask_fts_query(terms, joiner=joiner)] if terms else None
        if not args:
            return []
        if window:
            sql += " AND m.received >= ? AND m.received < ?"
            args.extend(window)
        sql += " ORDER BY rank LIMIT ?"
        args.append(24)
        try:
            return db.execute(sql, args).fetchall()
        except sqlite3.OperationalError:
            return []

    if terms:
        rows = fts_match(" AND ")
        if not rows:
            rows = fts_match(" OR ")
    fts_ids = {r["id"] for r in rows}

    # person + topic: the person's rows come first — their topic-matching
    # rows, then their remaining rows by recency, then other topic hits
    # (bm25 order). A question naming a person is about that person.
    if emails:
        person = _person_rows(db, emails, window)
        person_ids = {r["id"] for r in person}
        both = [r for r in person if r["id"] in fts_ids]
        topic = [r for r in rows if r["id"] not in person_ids]
        rest = [r for r in person if r["id"] not in fts_ids]
        rows = both + rest + topic

    return rows[:16]


def _count_facts(db, question, emails, terms, window):
    """Authoritative aggregate facts for "how many" questions about a person.

    Excerpt-only answers cannot count (retrieval caps at ~16 rows), so
    counting questions get exact numbers computed here and injected into
    the prompt. Returns (fact line, answer-set rows for citation).
    """
    if not re.search(r"\bhow many\b|\bhow much\b|\bcount\b|\bnumber of\b",
                     question.lower()):
        return "", []
    pats = [a for a in emails]
    for a in emails:
        local = a.split("@", 1)[0]
        if len(local) >= 4 and re.search(r"[._-]", local):
            pats.append(re.sub(r"[._-]+", "%", local))
    if not pats and len(terms) >= 2:
        # name terms ("david", "philipp") as a to_cc/from_name pattern
        pats.append(re.sub(r"[^a-z0-9]+", "%", " ".join(terms[:2])))
    if not pats:
        return "", []
    like = " OR ".join(["to_cc LIKE ?"] * len(pats))
    args = [f"%{p}%" for p in pats]
    window_sql = " AND received >= ? AND received < ?" if window else ""
    window_args = list(window) if window else []
    sent = db.execute(
        f"""SELECT id, folder, thread_key, received, from_name, from_addr,
                   subject, to_cc, body_text, '' AS ctx
            FROM messages WHERE folder = ? AND ({like}){window_sql}""",
        [SENT_FOLDER] + args + window_args).fetchall()
    incoming = []
    if emails:
        incoming = db.execute(
            f"""SELECT id, folder, thread_key, received, from_name, from_addr,
                       subject, to_cc, body_text, '' AS ctx
                FROM messages WHERE folder <> ? AND (from_addr = ?
                   OR {' OR '.join(['to_cc LIKE ?'] * len(emails))})"""
            + window_sql,
            [SENT_FOLDER, emails[0]] + [f"%{a}%" for a in emails]
            + window_args).fetchall()
    if not sent and not incoming:
        return "", []

    def has_followup(r):
        return db.execute(
            """SELECT 1 FROM messages WHERE thread_key = ? AND folder <> ?
               AND received >= ? AND id <> ? LIMIT 1""",
            (r["thread_key"], SENT_FOLDER, r["received"], r["id"])).fetchone()

    no_reply = [r for r in sent if not has_followup(r)]
    who = (emails[0] if emails
           else " ".join(terms[:2]) if len(terms) >= 2 else "this person")
    parts = []
    if sent:
        parts.append(f"you sent {len(sent)} indexed email(s) addressed to {who}")
        parts.append(f"{len(no_reply)} of them have no later incoming message "
                     "in their thread")
    if incoming:
        parts.append(f"{len(incoming)} indexed email(s) were received from {who}")
    facts = ("Known from the mail index (authoritative, use these numbers): "
             + "; ".join(parts) + ".")
    return facts, no_reply[:8]


_ATTACH_WORDS = re.compile(r"attach|załącznik|zalacznik|příloh|priloh", re.I)


def _attachment_facts(db, question, terms, window):
    """Authoritative facts for "emails with X as attachment" questions.

    The truth lives in the attachments table (filenames), not in body
    text: "emails discussing attachments" is a different (wrong) set.
    Returns (fact line, answer-set message rows for citation).
    """
    if not _ATTACH_WORDS.search(question) or not terms:
        return "", []
    conds = " AND ".join(["a.filename LIKE ?"] * len(terms))
    args = [f"%{t}%" for t in terms]
    window_sql = " AND m.received >= ? AND m.received < ?" if window else ""
    window_args = list(window) if window else []
    rows = db.execute(
        f"""SELECT m.id, m.folder, m.thread_key, m.received, m.from_name,
                   m.from_addr, m.subject, m.to_cc, m.body_text, '' AS ctx,
                   (SELECT GROUP_CONCAT(a2.filename, '; ') FROM attachments a2
                    WHERE a2.msg_rowid = m.id
                      AND {' AND '.join(['a2.filename LIKE ?'] * len(terms))})
                    AS att_names
            FROM messages m JOIN attachments a ON a.msg_rowid = m.id
            WHERE {conds}{window_sql}
            GROUP BY m.id ORDER BY m.received DESC""",
        args + args + window_args).fetchall()
    match_kind = "filename"
    if not rows:
        # Filenames don't carry the words: fall back to messages that have
        # any attachment and match ALL the terms in the subject. Keep this
        # provenance explicit so the answer never claims the filename matched.
        match_kind = "subject"
        sconds = " AND ".join(["m.subject LIKE ?"] * len(terms))
        rows = db.execute(
            f"""SELECT m.id, m.folder, m.thread_key, m.received, m.from_name,
                       m.from_addr, m.subject, m.to_cc, m.body_text, '' AS ctx,
                       (SELECT GROUP_CONCAT(a2.filename, '; ') FROM attachments a2
                        WHERE a2.msg_rowid = m.id) AS att_names
                FROM messages m JOIN attachments a ON a.msg_rowid = m.id
                WHERE ({sconds}){window_sql}
                GROUP BY m.id ORDER BY m.received DESC""",
            [f"%{t}%" for t in terms] + window_args).fetchall()
        if not rows:
            return "", []
    received = sum(1 for r in rows if r["folder"] != SENT_FOLDER)
    sent_n = len(rows) - received
    listing = []
    for r in rows[:6]:
        who = ("you sent" if r["folder"] == SENT_FOLDER
               else (r["from_name"] or r["from_addr"] or "someone")[:24])
        subj = (r["subject"] or "no subject")[:44]
        att = (r["att_names"] or "").split(";")[0][:44]
        listing.append(f'{r["received"][:10]} {who} "{subj}"'
                       + (f' [{att}]' if att else ""))
    if match_kind == "filename":
        matched = (f"{len(rows)} message(s) carry an attachment whose filename "
                   f"contains {' '.join(terms)}")
    else:
        matched = (f"{len(rows)} message(s) have an attachment and a subject "
                   f"containing {' '.join(terms)} (the match is in the "
                   "subject, not verified in the filename)")
    facts = ("Known from the mail index (authoritative): " + matched
             + f" ({received} received, {sent_n} sent by you). Newest: "
             + " | ".join(listing) + ".")
    return facts, rows[:8]


def _reply_note(db, row):
    """Thread reply state for one retrieved message (wired reply detection).

    For incoming mail: the user's own sent reply in the same thread, at or
    after this message. For the user's sent mail: the counterpart's next
    message in the thread. Returns a short annotation for the passage header,
    or '' when the thread key is unknown.
    """
    tk = row["thread_key"]
    if not tk:
        return ""
    if row["folder"] == SENT_FOLDER:
        nxt = db.execute(
            f"""SELECT received, from_name FROM messages
                WHERE thread_key = ? AND folder <> ?
                  AND received >= ? AND id <> ?
                ORDER BY received LIMIT 1""",
            (tk, SENT_FOLDER, row["received"], row["id"])).fetchone()
        if nxt:
            who = nxt["from_name"] or "the counterpart"
            return f"Follow-up: {who} answered on {nxt['received'][:10]}."
        return "Follow-up: no answer received after this email so far."
    nxt = db.execute(
        f"""SELECT received FROM messages
            WHERE thread_key = ? AND folder = ?
              AND received >= ? AND id <> ?
            ORDER BY received LIMIT 1""",
        (tk, SENT_FOLDER, row["received"], row["id"])).fetchone()
    if nxt:
        return f"Reply: you replied on {nxt['received'][:10]}."
    return "Reply: no reply from you found after this email."


def _newest_received():
    """Timestamp of the newest message, or None when the store is empty."""
    db = db_connect()
    try:
        row = db.execute("SELECT MAX(received) AS newest FROM messages").fetchone()
        return row["newest"] if row and row["newest"] else None
    finally:
        db.close()


def _citation_label(source):
    """Short human-readable identifier for one source, used inline in answers."""
    subject = " ".join((source.get("subject") or "").split()) or "no subject"
    sender = " ".join((source.get("from_name") or "").split())
    label = f"{subject} — {sender}" if sender else subject
    return label if len(label) <= 90 else label[:89].rstrip() + "…"


def _label_citations(answer, sources):
    """Name cited emails inline and renumber [1], [2]… contiguously.

    The model cites by retrieval rank but often skips some, leaving gaps like
    [1], [3], [4]. Renumber in order of first mention and reorder the sources
    list to match, so each citation maps to the same entry in the UI list.
    Uncited retrieved emails are dropped from the list.
    Returns (answer, sources).
    """
    order, seen = [], set()
    for idx in re.findall(r"\[(\d+)\]", answer):
        n = int(idx)
        if 1 <= n <= len(sources) and n not in seen:
            seen.add(n)
            order.append(n)
    if not order:
        return answer, sources

    renumber = {old: new for new, old in enumerate(order, 1)}
    labels = {old: _citation_label(sources[old - 1]) for old in order}

    def expand(match):
        old = int(match.group(1))
        if old not in renumber:
            return match.group(0)
        return f"[{renumber[old]} — {labels[old]}]"

    return (re.sub(r"\[(\d+)\]", expand, answer),
            [sources[old - 1] for old in order])


_TODO_COLS = """m.id, m.received, m.from_name, m.from_addr, m.subject,
               cl.needs_reply, cl.due, cl.urgency, cl.reason, cl.todos,
               cl.summary"""


_thread_key = mailutil.thread_key   # shared with ingest/judge/reply detection


def _group_threads(rows):
    """Group message rows into discussion threads by normalized subject."""
    groups = {}
    order = []
    for r in rows:
        key = _thread_key(r["subject"])
        if key not in groups:
            groups[key] = {"thread": re.sub(r"^(re|fw|fwd|tr|odp|aw|sv)\s*:\s*", "",
                                            (r["subject"] or "").strip(), flags=re.I),
                           "count": 0, "messages": []}
            order.append(key)
        groups[key]["count"] += 1
        groups[key]["messages"].append(r)
    return [groups[k] for k in order]


def get_todos():
    """Single TODO list: active mail flagged in Outlook (IMAP \\Flagged).

    The flag is the source of truth: anything unflagged in Outlook drops out of
    the list, and marking a task DONE clears the flag on the server. Judge
    verdicts (needs_reply / due / urgency) and extracted action items are
    decorations on the flagged rows, not a separate list.
    """
    db = db_connect()
    urg = "CASE cl.urgency WHEN 'hi' THEN 0 WHEN 'md' THEN 1 ELSE 2 END"
    rows = [dict(r) for r in db.execute(
        f"""SELECT {_TODO_COLS} FROM messages m
            LEFT JOIN classify cl ON cl.msg_rowid = m.id
            WHERE m.status = 'active'
              AND m.folder <> ?
              AND instr(lower(m.flags), '\\flagged') > 0
            ORDER BY CASE WHEN cl.due = 'today' THEN 0 ELSE 1 END,
                     {urg}, m.received DESC LIMIT 200""", (SENT_FOLDER,))]
    if rows:
        ids = [r["id"] for r in rows]
        marks = ",".join("?" * len(ids))
        by_msg = {}
        for a in db.execute(
                f"""SELECT id, msg_rowid, filename, content_type, size
                    FROM attachments WHERE msg_rowid IN ({marks})
                    ORDER BY id""", ids):
            by_msg.setdefault(a["msg_rowid"], []).append(dict(a))
        for r in rows:
            r["attachments"] = by_msg.get(r["id"], [])
    db.close()
    return {"flagged": _group_threads(rows)}


def get_proposals():
    """Judge suggestions for the TODO list (flag / remove in the UI).

    Only the last PROPOSAL_DAYS of judged mail is offered, so the list stays a
    screening aid instead of resurfacing the whole archive.
    """
    db = db_connect()
    rows = proposal_rows(db)
    db.close()
    return {"window_days": PROPOSAL_DAYS, "proposals": _group_threads(rows)}


_imap_write_lock = threading.Lock()


def _imap_connect():
    """Open a fresh IMAP connection from config.toml (caller must logout)."""
    with open(CONFIG, "rb") as fh:
        cfg = tomllib.load(fh)
    password = fetch_imap.read_password(Path(cfg["imap"]["password_file"]))
    return fetch_imap.connect(cfg, password)


def _without_flagged(flags):
    """Return an IMAP flag string with \\Flagged removed, keeping the rest."""
    parts = []
    for tok in (flags or "").replace("\\", " ").split():
        if tok.lower() != "flagged":
            parts.append("\\" + tok)
    return " ".join(parts)


def mark_done(msg_ids):
    """Clear Outlook's follow-up flag for messages and archive them here.

    The TODO list is derived from server flags, so unflagging over IMAP is what
    "remembers" DONE: the message cannot reappear at the next screening unless
    it is deliberately flagged again in Outlook. A local archive keeps the
    normal lists slim without touching the message on the server.
    """
    ids = sorted({i for i in msg_ids if isinstance(i, int)})
    if not ids:
        return {"error": "msg_ids (non-empty list of integers) required"}
    db = db_connect()
    marks = ",".join("?" * len(ids))
    rows = db.execute(
        f"""SELECT id, folder, uid, flags FROM messages
            WHERE id IN ({marks})""", ids).fetchall()
    if not rows:
        db.close()
        return {"error": "no matching messages"}

    by_folder = {}
    for r in rows:
        by_folder.setdefault(r["folder"], []).append(r)

    with _imap_write_lock:
        done, errors = [], []
        try:
            conn = _imap_connect()
        except Exception as exc:  # noqa: BLE001
            db.close()
            return {"error": f"IMAP connection failed: {exc}"}
        try:
            for folder, items in by_folder.items():
                status, _ = conn.select(folder, readonly=False)
                if status != "OK":
                    errors.append(f"{folder}: select failed")
                    continue
                for r in items:
                    typ, _data = conn.uid("STORE", str(r["uid"]), "-FLAGS",
                                          "(\\Flagged)")
                    if typ == "OK":
                        done.append(r)
                    else:
                        errors.append(f"{folder} uid {r['uid']}: STORE failed")
        finally:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass

        for r in done:
            db.execute(
                "UPDATE messages SET flags = ?, status = 'archived' WHERE id = ?",
                (_without_flagged(r["flags"]), r["id"]))
        db.commit()
    db.close()
    return {"done": len(done), "errors": errors}


def _server_flags(conn, uid):
    """Current FLAGS for one message, straight from the IMAP server."""
    typ, data = conn.uid("FETCH", str(uid), "(FLAGS)")
    if typ != "OK" or not data:
        return None
    meta = data[0][0] if isinstance(data[0], tuple) else data[0]
    return extract_flags(meta)


def flag_messages(msg_ids):
    """Flag proposals in Outlook and confirm the server accepted the change.

    The local flags (the TODO source of truth) are set from the server's
    response, not assumed, so a silently refused STORE shows up as an error.
    """
    ids = sorted({i for i in msg_ids if isinstance(i, int)})
    if not ids:
        return {"error": "msg_ids (non-empty list of integers) required"}
    db = db_connect()
    marks = ",".join("?" * len(ids))
    rows = db.execute(
        f"SELECT id, folder, uid FROM messages WHERE id IN ({marks})",
        ids).fetchall()
    if not rows:
        db.close()
        return {"error": "no matching messages"}

    by_folder = {}
    for r in rows:
        by_folder.setdefault(r["folder"], []).append(r)

    flagged, errors = [], []
    with _imap_write_lock:
        try:
            conn = _imap_connect()
        except Exception as exc:  # noqa: BLE001
            db.close()
            return {"error": f"IMAP connection failed: {exc}"}
        try:
            for folder, items in by_folder.items():
                status, _ = conn.select(folder, readonly=False)
                if status != "OK":
                    errors.append(f"{folder}: select failed")
                    continue
                for r in items:
                    typ, _data = conn.uid("STORE", str(r["uid"]), "+FLAGS",
                                          "(\\Flagged)")
                    if typ != "OK":
                        errors.append(f"{folder} uid {r['uid']}: STORE failed")
                        continue
                    flags = _server_flags(conn, r["uid"])
                    if flags and "\\flagged" in flags.lower():
                        flagged.append((r["id"], flags))
                    else:
                        errors.append(
                            f"{folder} uid {r['uid']}: flag not confirmed")
        finally:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass
        for rid, flags in flagged:
            db.execute("UPDATE messages SET flags = ? WHERE id = ?",
                       (flags, rid))
            # A deliberate flag overrides an earlier "remove".
            db.execute("UPDATE classify SET dismissed = 0 WHERE msg_rowid = ?",
                       (rid,))
        db.commit()
    db.close()
    return {"flagged": len(flagged), "errors": errors}


def dismiss_proposals(msg_ids):
    """Remove judge suggestions permanently (the message stays unflagged)."""
    ids = sorted({i for i in msg_ids if isinstance(i, int)})
    if not ids:
        return {"error": "msg_ids (non-empty list of integers) required"}
    db = db_connect()
    # "Awaiting clarification" proposals can exist without a classify row.
    # UPDATE alone would affect zero rows and the proposal would reappear;
    # INSERT ... ON CONFLICT makes dismissal work for both cases.
    dismissed = 0
    for msg_id in ids:
        cur = db.execute(
            """INSERT INTO classify (msg_rowid, dismissed)
               VALUES (?, 1)
               ON CONFLICT(msg_rowid) DO UPDATE SET dismissed = 1""",
            (msg_id,))
        dismissed += max(cur.rowcount, 0)
    db.commit()
    db.close()
    return {"dismissed": dismissed}


MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024


def _decode_attachment(payload, encoding):
    """Undo the MIME transfer encoding of a fetched part (IMAP returns it raw)."""
    enc = (encoding or "").lower()
    if enc == "base64":
        try:
            return base64.b64decode(payload)
        except Exception:  # noqa: BLE001
            return payload
    if enc == "quoted-printable":
        return quopri.decodestring(payload)
    return payload


def fetch_attachment(att_id):
    """Fetch one attachment's bytes from IMAP on demand (read-only peek).

    Only metadata lives in SQLite; the raw part is pulled from the server each
    time, so the local store stays small and the download reflects the mailbox.
    """
    db = db_connect()
    row = db.execute(
        """SELECT a.part_key, a.filename, a.content_type, a.encoding,
                  m.folder, m.uid
           FROM attachments a JOIN messages m ON m.id = a.msg_rowid
           WHERE a.id = ?""", (att_id,)).fetchone()
    db.close()
    if row is None:
        return None
    conn = _imap_connect()
    try:
        status, _ = conn.select(row["folder"], readonly=True)
        if status != "OK":
            return {"error": f"cannot open folder {row['folder']}"}
        typ, data = conn.uid("FETCH", str(row["uid"]),
                             f"(BODY.PEEK[{row['part_key']}])")
        if typ != "OK" or not data or data[0] is None:
            return {"error": "attachment part not found on the server"}
        payload = data[0][1]
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass
    if not payload:
        return {"error": "empty attachment"}
    # Guard before decoding too: base64 inflates by ~4/3 and decoding is done
    # in memory.
    if len(payload) > MAX_ATTACHMENT_BYTES * 2:
        return {"error": "attachment too large to download here"}
    data = _decode_attachment(payload, row["encoding"])
    return {"filename": row["filename"] or "attachment",
            "content_type": row["content_type"] or "application/octet-stream",
            "data": data}


def _build_passages(rows, notes, budget):
    """Pack the retrieved rows into prompt passages within a char budget.
    Returns (context, sources). The budget covers the whole passage —
    header lines included — because the NPU model's context window is
    small (~2k tokens)."""
    sources, passages = [], []
    for i, r in enumerate(rows, 1):
        body = (r["body_text"] or "").strip()
        excerpt = ((r["ctx"] or "") + " … " + body)[:800]
        header = [f"[{i}] From: {r['from_addr']}"]
        if r["to_cc"]:
            to = r["to_cc"]
            header.append(f"To: {to[:90]}{'…' if len(to) > 90 else ''}")
        header.append(f"Date: {r['received']}")
        header.append(f"Subject: {r['subject']}")
        if "att_names" in r.keys() and r["att_names"]:
            names = r["att_names"]
            header.append(f"Attachments: {names[:110]}"
                          + ("…" if len(names) > 110 else ""))
        note = notes.get(r["id"], "")
        if note:
            header.append(note)
        head = "\n".join(header)
        if len(head) + 1 + len(excerpt) > budget:
            excerpt = excerpt[:max(0, budget - len(head) - 1)]
        budget -= len(head) + 1 + len(excerpt)
        passages.append(head + f"\nExcerpt:\n{excerpt}")
        sources.append({"id": r["id"], "received": r["received"],
                        "from_name": r["from_name"], "subject": r["subject"]})
        if budget <= 0:
            break
    return "\n\n---\n\n".join(passages), sources


def ask_question(question):
    """Answer a natural-language question from the indexed mailbox.

    Retrieves the most relevant messages (FTS5, OR-ranked; restricted to a
    relative-date window when the question asks for one, falling back to the
    newest messages when keywords match nothing), then asks the local model to
    answer grounded in those excerpts with citations. Returns (answer, sources).
    """
    window = _temporal_window(question)
    db = db_connect()
    empty_window = False
    facts, fact_rows = "", []
    try:
        rows = _fts_rows(db, question, window)
        # Aggregate questions get exact facts from the index + the answer-set
        # rows first: "how many" counts, and attachment lookups by filename.
        emails, terms = _ask_terms(question)
        facts, fact_rows = _count_facts(db, question, emails, terms, window)
        att_facts, att_rows = _attachment_facts(db, question, terms, window)
        if att_facts:
            facts = (facts + " " + att_facts).strip()
        answer_set = att_rows + fact_rows
        if answer_set:
            have = {r["id"] for r in answer_set}
            rows = answer_set + [r for r in rows if r["id"] not in have]
        rows = rows[:16]
        if not rows and window:
            # Nothing matched in the date window: use the newest mail from
            # that window. If the window itself is empty, say so plainly
            # instead of letting the model mislabel older mail as recent.
            rows = db.execute(
                """SELECT id, folder, thread_key, received, from_name, from_addr,
                          subject, to_cc, body_text, '' AS ctx
                   FROM messages WHERE received >= ? AND received < ?
                   ORDER BY received DESC LIMIT 8""", window).fetchall()
            empty_window = not rows
        elif not rows:
            # No keyword hit (or an unusable FTS query): answer over the
            # newest mail instead.
            rows = db.execute(
                """SELECT id, folder, thread_key, received, from_name, from_addr,
                          subject, to_cc, body_text, '' AS ctx
                   FROM messages ORDER BY received DESC LIMIT 8""").fetchall()
    except sqlite3.OperationalError:
        rows = []
    # Reply-state lookup needs the connection while rows are resolved; after
    # that the passages are built from the fetched rows alone.
    try:
        notes = {r["id"]: _reply_note(db, r) for r in rows}
    except Exception:  # noqa: BLE001 - reply state is optional context
        notes = {}
    db.close()
    if empty_window:
        newest = _newest_received()
        when = f" The newest mail in the archive is from {newest}." if newest else ""
        return ("No email was received in the requested date window "
                f"({window[0]} through {window[1]}, end exclusive).{when}"), []
    if not rows:
        newest = _newest_received()
        hint = f" (newest mail in the archive: {newest})" if newest else ""
        return ("No emails matched this question"
                f"{hint}. Try rephrasing without a date word."), []

    # Query terms are already user-controlled text here; strip markers from
    # previews so the model reads mail text, not the knowledge marker syntax.
    # The NPU backend's context window is small (~2k tokens): keep passages
    # at ~3200 chars and halve on overflow (the retry loop below).
    facts = facts.strip()
    context, sources = _build_passages(rows, notes, 3200)
    tail = f"Question: {question}\n\n/no_think\nAnswer:"
    if facts:
        tail = (f"Note — facts computed from the mail index (authoritative; "
                f"the excerpts above are only a sample): {facts}\n"
                f"Begin your answer by stating these totals before listing "
                f"examples.\n\n" + tail)

    answer = None
    for attempt in (3200, 1600, 800):
        payload = {
            "model": "NPU/Qwen3-8B:W4A16",
            "messages": [
                {"role": "system", "content":
                    "You are a mail assistant. Answer the user's question using only "
                    "the provided email excerpts. Cite sources as [1], [2] etc. "
                    "Each excerpt carries From/To/Date/Subject and, where known, a "
                    "'Reply:' or 'Follow-up:' line stating whether the thread was "
                    "answered — use those lines for questions about replies. "
                    "When the context contains facts 'computed from the mail "
                    "index', those numbers are authoritative: state them in your "
                    "answer and make clear the excerpts show only a sample when "
                    "the facts say there are more. "
                    "If the excerpts do not contain the answer, say so plainly."},
                {"role": "user", "content": f"Emails:\n{context}\n\n{tail}"}],
            "temperature": 0.0, "max_tokens": 800}
        req = urllib.request.Request(GEMMA + "/v1/chat/completions",
                                     data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.loads(resp.read())
            content = data["choices"][0]["message"].get("content") or ""
            answer = re.sub(r"<\s*think\s*>.*?(?:<\s*/\s*think\s*>|$)", "",
                            content, flags=re.S).strip()
            break
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:200]
            except Exception:  # noqa: BLE001
                pass
            if "context_length" in detail and attempt > 800:
                # prompt too big for the model: halve the passage budget
                context, sources = _build_passages(rows, notes, attempt // 2)
                continue
            return {"error": f"answer backend failed: {exc}"
                    + (f" — {detail}" if detail else "")}, []
        except Exception as exc:  # noqa: BLE001
            return {"error": f"answer backend failed: {exc}"}, []
    if not answer:
        return ("The answer model returned an empty response. "
                "Please try again."), []
    return _label_citations(answer, sources)


def _host_ip():
    """Windows host address inside WSL2 NAT (the LLM backends live there)."""
    try:
        with open("/proc/net/route") as fh:
            for line in fh.readlines()[1:]:
                parts = line.split()
                if len(parts) > 2 and parts[1] == "00000000":
                    ip = ".".join(str(b) for b in reversed(bytes.fromhex(parts[2])))
                    return ip or "127.0.0.1"
    except OSError:
        pass
    return "127.0.0.1"


def _port_open(host, port, timeout=2):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _pending_judge_count():
    """Incoming active messages without a verdict (mirrors judge.pending_count)."""
    db = db_connect()
    n = db.execute(
        """SELECT COUNT(*) FROM messages m
           LEFT JOIN classify cl ON cl.msg_rowid = m.id
           WHERE m.status = 'active'
             AND m.folder <> ?
             AND (cl.msg_rowid IS NULL OR cl.needs_reply IS NULL)""",
        (SENT_FOLDER,)).fetchone()[0]
    db.close()
    return n


_judge_probe = {"ts": 0.0, "up": False, "detail": "unknown"}
_judge_probe_lock = threading.Lock()


def _judge_backend_up(max_age=10.0):
    """Is the judge model routable right now? Cached so UI polling stays cheap.

    Asks the gateway's merged model list rather than probing one GPU port: the
    panel may load tev1-4b on any slot (:8081/:8082/:8083).
    """
    now = time.time()
    with _judge_probe_lock:
        if now - _judge_probe["ts"] >= max_age:
            try:
                with urllib.request.urlopen(GATEWAY + "/v1/models",
                                            timeout=2) as resp:
                    items = json.loads(resp.read()).get("data", [])
                ids = [m.get("id") for m in items]
                if JUDGE_MODEL in ids:
                    _judge_probe.update(up=True, detail="ok (GPU judge)")
                elif DECIDE_MODEL in ids or any(i.startswith("LiquidAI/d1-")
                                                for i in ids):
                    _judge_probe.update(up=True, detail="ok (NPU decision lane)")
                else:
                    _judge_probe.update(
                        up=False,
                        detail=f"neither {JUDGE_MODEL} nor the d1 decision "
                               "model is available")
            except Exception as exc:  # noqa: BLE001
                _judge_probe.update(
                    up=False, detail=f"gateway unreachable ({exc})")
            _judge_probe["ts"] = now
        return _judge_probe["up"]


def _judge_status():
    """Idle/live judging state for the dashboard banner."""
    up = _judge_backend_up()
    return {"pending": _pending_judge_count(),
            "backend_up": up,
            "detail": _judge_probe.get("detail"),
            "last_result": _update_state.get("judge_last"),
            "judged_now": _update_state.get("judged_now", 0)}


def _judge_progress_line(line):
    """Parse judge.py's total= / done= lines into the shared update state."""
    m = re.match(r"total=(\d+)", line)
    if m:
        _update_state["progress"] = {"done": 0, "total": int(m.group(1))}
        return
    m = re.match(r"done=(\d+)", line)
    if m:
        progress = dict(_update_state.get("progress") or {})
        progress["done"] = int(m.group(1))
        _update_state["progress"] = progress


def _run_step(args, phase, timeout=900, on_line=None):
    """Run a pipeline step, streaming its output lines as they arrive."""
    _update_state["phase"] = phase
    proc = subprocess.Popen(args, cwd=str(ROOT), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1)
    timed_out = {"hit": False}

    def _kill():
        timed_out["hit"] = True
        proc.kill()

    timer = threading.Timer(timeout, _kill)
    timer.start()
    lines = []
    try:
        for line in proc.stdout:
            line = line.rstrip()
            lines.append(line)
            if on_line:
                try:
                    on_line(line)
                except Exception:  # noqa: BLE001 — progress is best-effort
                    pass
        rc = proc.wait()
    finally:
        timer.cancel()
        proc.stdout.close()
    out = "\n".join(lines).strip()
    if timed_out["hit"]:
        raise RuntimeError(f"{phase} timed out after {timeout}s:\n{out[-1500:]}")
    if rc != 0:
        raise RuntimeError(f"{phase} failed (exit {rc}):\n{out[-1500:]}")
    return out


def _update_worker():
    out = []
    try:
        out.append(_run_step([sys.executable, "ingest.py"], "ingest"))
        if _judge_backend_up():
            try:
                out.append(_run_step(
                    [sys.executable, "judge.py", str(JUDGE_BATCH)],
                    "judge", timeout=7200, on_line=_judge_progress_line))
                _update_state["judge_last"] = "ran"
                _update_state["judged_now"] = (
                    _update_state.get("progress") or {}).get("done", 0)
            except Exception:
                _update_state["judge_last"] = "failed"
                raise
        else:
            _update_state["judge_last"] = "skipped"
            out.append("judge skipped: judge model not available "
                       f"({_judge_probe.get('detail')})")
        # Action items for newly flagged mail run on the NPU via the gateway;
        # they are a bonus, so a failure here must not fail the whole update.
        try:
            out.append(_run_step([sys.executable, "todos.py"], "todos"))
        except Exception as exc:  # noqa: BLE001
            out.append(f"todos skipped: {exc}")
        # One-line summaries for the suggested TODO list (bounded per run).
        try:
            out.append(_run_step([sys.executable, "summaries.py", "--limit", "20"],
                                 "summaries"))
        except Exception as exc:  # noqa: BLE001
            out.append(f"summaries skipped: {exc}")
        _update_state["ok"] = True
    except Exception as exc:  # noqa: BLE001
        _update_state["ok"] = False
        out.append(str(exc))
    finally:
        _update_state["output"] = "\n".join(x for x in out if x)[-4000:]
        _update_state["running"] = False
        _update_state["finished"] = time.time()
        _update_lock.release()


def start_update():
    """Start a manual update in the background; False if one is already running."""
    if not _update_lock.acquire(blocking=False):
        return False
    _update_state.update(running=True, phase="ingest", ok=None, output="",
                         started=time.time(), finished=None,
                         progress={"done": 0, "total": None},
                         judge_last=None, judged_now=0)
    threading.Thread(target=_update_worker, daemon=True).start()
    return True


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(STATIC), **kw)

    def end_headers(self):
        # The dashboard is embedded in the llmnpu panel iframe; never let the
        # browser serve a stale copy of the UI.
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    @staticmethod
    def _hostname(value):
        try:
            return (urlparse("//" + value).hostname or "").lower()
        except ValueError:
            return ""

    def _host_allowed(self, host):
        return self._hostname(host) in _ALLOWED_HOSTS

    def _api_request_allowed(self):
        """Reject DNS-rebinding/foreign-origin requests to local APIs."""
        host = self.headers.get("Host", "")
        if not self._host_allowed(host):
            return False
        origin = self.headers.get("Origin")
        if origin:
            parsed = urlparse(origin)
            if parsed.scheme not in ("http", "https"):
                return False
            if f"{parsed.netloc}".lower() != host.lower():
                return False
            if not self._host_allowed(parsed.netloc):
                return False
        site = self.headers.get("Sec-Fetch-Site")
        if site and site not in ("same-origin", "none"):
            return False
        return True

    def do_GET(self):
        if self.path.startswith("/api/") and not self._api_request_allowed():
            self._json({"error": "forbidden host or origin"}, code=403)
            return
        if self.path == "/api/kpis":
            self._json(get_kpis())
        elif self.path == "/api/todos":
            self._json(get_todos())
        elif self.path == "/api/proposals":
            self._json(get_proposals())
        elif self.path.startswith("/api/search"):
            qs = parse_qs(urlparse(self.path).query)
            q = (qs.get("q") or [""])[0].strip()
            if not q:
                self._json({"error": "q parameter required"}, code=400)
            else:
                result = search_messages(q)
                self._json(result, code=400 if "error" in result else 200)
        elif self.path.startswith("/api/ask"):
            qs = parse_qs(urlparse(self.path).query)
            q = (qs.get("q") or [""])[0].strip()
            if not q:
                self._json({"error": "q parameter required"}, code=400)
                return
            answer, sources = ask_question(q)
            if isinstance(answer, dict) and "error" in answer:
                self._json(answer, code=502)
            else:
                self._json({"answer": answer, "sources": sources})
        elif self.path.startswith("/api/attachment"):
            qs = parse_qs(urlparse(self.path).query)
            try:
                att_id = int((qs.get("id") or ["0"])[0])
            except ValueError:
                att_id = 0
            if att_id <= 0:
                self._json({"error": "id parameter required"}, code=400)
                return
            result = fetch_attachment(att_id)
            if result is None:
                self._json({"error": "attachment not found"}, code=404)
            elif "error" in result:
                self._json(result, code=502)
            elif len(result["data"]) > MAX_ATTACHMENT_BYTES:
                self._json({"error": "attachment too large to download here"},
                           code=413)
            else:
                self._send_file(result)
        elif self.path == "/api/update":
            state = dict(_update_state)
            state["progress"] = dict(_update_state.get("progress") or {})
            state["judge"] = _judge_status()
            self._json(state)
        else:
            super().do_GET()

    def do_POST(self):
        if not self._api_request_allowed():
            self._json({"error": "forbidden host or origin"}, code=403)
            return
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0]
        if content_type.strip().lower() != "application/json":
            self._json({"error": "Content-Type application/json required"},
                       code=415)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0:
                raise ValueError
        except ValueError:
            self._json({"error": "invalid Content-Length"}, code=400)
            return
        if length > MAX_REQUEST_BYTES:
            self._json({"error": "request body too large"}, code=413)
            return
        try:
            body = json.loads(self.rfile.read(length)) if length else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json({"error": "invalid JSON body"}, code=400)
            return
        if not isinstance(body, dict):
            self._json({"error": "JSON object required"}, code=400)
            return
        if self.path == "/api/update":
            if start_update():
                self._json(dict(_update_state), code=202)
            else:
                self._json({"error": "update already running", **_update_state}, code=409)
        elif self.path == "/api/task_done":
            ids = body.get("msg_ids")
            if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
                self._json({"error": "msg_ids (list of integers) required"}, code=400)
                return
            result = mark_done(ids)
            if "error" in result:
                self._json(result, code=400)
            else:
                self._json(result)
        elif self.path == "/api/task_flag":
            ids = body.get("msg_ids")
            if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
                self._json({"error": "msg_ids (list of integers) required"}, code=400)
                return
            result = flag_messages(ids)
            if "error" in result:
                self._json(result, code=400)
            else:
                self._json(result)
        elif self.path == "/api/proposal_remove":
            ids = body.get("msg_ids")
            if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
                self._json({"error": "msg_ids (list of integers) required"}, code=400)
                return
            result = dismiss_proposals(ids)
            if "error" in result:
                self._json(result, code=400)
            else:
                self._json(result)
        elif self.path == "/api/open_in_outlook":
            msg_id = body.get("msg_id")
            if not isinstance(msg_id, int):
                self._json({"error": "msg_id (integer) required"}, code=400)
                return
            result = open_in_outlook(msg_id)
            if result is None:
                self._json({"error": f"message {msg_id} not found"}, code=404)
            elif "error" in result:
                self._json(result, code=502)
            else:
                self._json(result)
        elif self.path == "/api/summarize":
            msg_id = body.get("msg_id")
            if not isinstance(msg_id, int):
                self._json({"error": "msg_id (integer) required"}, code=400)
                return
            result = summarize_message(msg_id)
            if result is None:
                self._json({"error": f"message {msg_id} not found"}, code=404)
            elif "error" in result:
                self._json(result, code=502)
            else:
                self._json(result)
        elif self.path == "/api/translate":
            msg_id = body.get("msg_id")
            if not isinstance(msg_id, int):
                self._json({"error": "msg_id (integer) required"}, code=400)
                return
            target = body.get("target_lang", "en")
            if not isinstance(target, str) or target.lower() not in TARGET_LANGS:
                self._json({"error": "target_lang must be one of en, pl, cs"},
                           code=400)
                return
            result = translate_message(msg_id, target)
            if result is None:
                self._json({"error": f"message {msg_id} not found"}, code=404)
            elif "error" in result:
                self._json(result, code=502)
            else:
                self._json(result)
        else:
            self.send_error(404)

    def _json(self, obj, code=200):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(obj).encode())

    def _send_file(self, att):
        data = att["data"]
        filename = att["filename"] or "attachment"
        ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename) or "attachment"
        self.send_response(200)
        self.send_header("Content-Type", att["content_type"])
        self.send_header("Content-Disposition",
                         "attachment; filename=\"%s\"; filename*=UTF-8''%s"
                         % (ascii_name, quote(filename)))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    _db = sqlite3.connect(DB)
    init_db(_db)
    _db.close()
    server = ThreadingHTTPServer((SERVER_HOST, 8090), Handler)
    print(f"Serving on {SERVER_HOST}:8090")
    server.serve_forever()
