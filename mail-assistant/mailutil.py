#!/usr/bin/env python3
"""Shared mail helpers: thread keys and reply-state detection.

Used by ingest (thread_key/asks_question columns), the dashboard proposals list
and the judge. Keeping this in one place means the UI grouping and the
"has this thread been dealt with?" logic cannot drift apart.
"""
import re

from langdetect import clean_text

_PREFIX_RE = re.compile(r"^(re|fw|fwd|tr|odp|aw|sv)\s*:\s*", re.I)
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.I)
_ADDR_RE = re.compile(r"[\w.+-]+@[\w.-]+")


def my_role_for(to_hdr, cc_hdr, me="", my_names=()):
    """Classify where the user's own address appears in the recipient headers.

    Returns 'to' (addressed directly, possibly also in Cc), 'cc' (only in
    Cc), 'neither' (not found: Bcc, mailing list, server-expanded group
    address) or '' when no address of the user's is known to compare against.
    Matching is case-insensitive on email addresses; a display-name fallback
    (my_names) covers headers that carry names only. Single source of truth
    for ingest and backfill so the two cannot drift apart.
    """
    me = (me or "").strip().lower()
    if not me:
        return ""
    if isinstance(my_names, str):
        my_names = [my_names]
    names = [n.strip().lower() for n in my_names if n and n.strip()]

    def hit(hdr):
        hdr = hdr or ""
        low = hdr.lower()
        if me in {a.lower() for a in _ADDR_RE.findall(low)}:
            return True
        return any(n in low for n in names)

    if hit(to_hdr):
        return "to"
    if hit(cc_hdr):
        return "cc"
    return "neither"


def addressing_note(my_role):
    """Prompt-ready sentence for the judge when the user is only in Cc.

    Appended to the reply-state context so all three verdicts (needs_reply,
    due, urgency) take the addressing into account. Empty for every other
    role, so direct mail keeps its prompt unchanged.
    """
    if my_role == "cc":
        return ("\nAddressing: you are only in the Cc list of this email "
                "(not in To).")
    return ""


def clean_subject(subject):
    """Subject with Re:/Fwd:/TR:/Odp:/... prefixes stripped, case preserved."""
    s = (subject or "").strip()
    prev = None
    while prev != s:
        prev = s
        s = _PREFIX_RE.sub("", s)
    return re.sub(r"\s+", " ", s).strip()


def thread_key(subject):
    """Normalize a subject into a thread key (prefix-free, lowercased)."""
    return clean_subject(subject).lower()


def asks_question(body):
    """1 when the message's own text (quotes removed) contains a question mark.

    Deliberately generous: a missed question would wrongly hide a still-open
    thread, while a footer false positive only keeps one visible. URLs are
    stripped first — "story.php?..." is not a question.
    """
    own = _URL_RE.sub(" ", clean_text(body or ""))
    return 1 if "?" in own else 0


def own_text(body):
    """The message's own words, quoted history removed (raw body as fallback).

    Reply mails quote the whole thread below the signature. The judge reading
    the raw body would verdict on the quoted request instead of the new
    sentence on top — a "thanks, indeed" reply on a thread quoting "…deadline
    today" came back needs_reply=1 due=today. Falls back to the raw body when
    cleaning leaves nothing (pure quotes / bare forwards) so the judge is
    never left blind.
    """
    own = clean_text(body or "").strip()
    return own if own else (body or "")


_AUTO_REPLY_RES = (
    re.compile(r"^\[?autoresponder\]?", re.I),
    re.compile(r"^(automatyczna\s+odpowied|automatic\s+reply|auto\s*-?\s*"
               r"reply|out\s+of\s+office|auto\s*:|nieobecno|nepřítomn)", re.I),
)


def is_auto_reply(subject):
    """True for out-of-office / autoresponder mail, by its subject marker.

    Re:/Fwd: prefixes are stripped first so markers buried under forwarding
    ("Re: Fwd: [Autoresponder] ...") are caught too. Patterns are the ones
    seen in the corpus (PL "Automatyczna odpowiedź", EN "Out of office",
    "Automatic reply", "[Autoresponder]", CZ "Auto:"); deliberately specific
    so real mail ("Automatic transmission ...") is never caught.
    """
    s = clean_subject(subject or "").lstrip("[(").strip()
    return any(rx.match(s) for rx in _AUTO_REPLY_RES)


def reply_context(state, reply=None):
    """Prompt-ready sentence describing the reply state of a thread."""
    if reply is None:
        return ""
    if state == "closed":
        return (f"\nThe recipient already replied to this email on "
                f"{reply['received']} and that reply closed the conversation. "
                "No further reply from the recipient is expected.")
    if state == "awaiting":
        return (f"\nThe recipient replied with a question on "
                f"{reply['received']} and is still waiting for an answer. "
                "The thread is open pending the counterpart's response.")
    return ""


def reply_state(db, row):
    """Classify a message row's thread: no_reply | closed | awaiting.

    ``row`` needs thread_key and received. The newest reply in INBOX/Sent
    after the message decides: a reply closes the thread unless it asks a
    question that is still unanswered; mail arriving after our reply means
    the conversation moved on (also closed).
    """
    reply = db.execute(
        """SELECT received, asks_question, id FROM messages
           WHERE folder = 'INBOX/Sent' AND thread_key = ?
             AND datetime(received) > datetime(?)
           ORDER BY datetime(received) DESC LIMIT 1""",
        (row["thread_key"], row["received"])).fetchone()
    if reply is None:
        return "no_reply", None
    newer = db.execute(
        """SELECT 1 FROM messages
           WHERE folder <> 'INBOX/Sent' AND thread_key = ?
             AND datetime(received) > datetime(?)
           LIMIT 1""",
        (row["thread_key"], reply["received"])).fetchone()
    if newer:
        return "closed", reply
    return ("awaiting" if reply["asks_question"] else "closed"), reply
