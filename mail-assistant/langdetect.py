#!/usr/bin/env python3
"""Cheap CZ / PL / EN language detection for the translation feature.

Ported from the mail-digest pipeline's Czech heuristic (diacritics density +
stopword hits), extended with Polish and English sets. Heuristic only: no LLM
call, no network. The goal is not perfect detection but "do not translate into
the language the mail is already in", which is enough to skip no-op
translations and label results in the UI.

Thresholds come from config.toml [detection]; the predecessor's verify band is
intentionally not used (see README).
"""
import re

CZECH_CHARS = set("áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ")
POLISH_CHARS = set("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ")

CZECH_WORDS = {
    "a", "ale", "aneb", "bude", "buďte", "by", "chcete", "děkujeme", "dobrý",
    "jestli", "je", "ještě", "jsem", "kůň", "máte", "můžete", "na", "nebo",
    "nové", "o", "od", "po", "prosím", "před", "přes", "s", "se", "si", "také",
    "takto", "této", "ten", "tento", "tyto", "u", "vám", "vaše", "vaší",
    "ve", "viz", "však", "všechny", "z", "za", "zde", "že", "zdravím",
    "příloha", "přílohy", "smlouva", "termin", "termín", "děkuji",
}

POLISH_WORDS = {
    "i", "w", "we", "z", "ze", "na", "do", "nie", "się", "jest", "są", "to",
    "że", "jak", "co", "dla", "od", "po", "przez", "ale", "lub", "oraz",
    "tak", "już", "będzie", "może", "proszę", "dzień", "dobry", "dziękuję",
    "pozdrawiam", "ten", "ta", "te", "tego", "tej", "przy", "między",
    "który", "która", "które", "nas", "was", "ich", "jego", "jej", "można",
    "trzeba", "witam", "szanowni", "państwo", "załącznik", "załączniki",
    "umowa", "termin", "dziękujemy", "prosimy", "poniżej", "powyżej",
}

ENGLISH_WORDS = {
    "the", "and", "of", "to", "in", "is", "are", "was", "were", "for", "on",
    "with", "that", "this", "you", "we", "they", "it", "at", "be", "have",
    "has", "had", "from", "not", "will", "can", "could", "would", "should",
    "as", "but", "or", "if", "by", "your", "our", "their", "please", "thanks",
    "thank", "dear", "hi", "hello", "regards", "best", "attached", "attachment",
    "contract", "deadline", "meeting", "email", "mail", "today", "tomorrow",
}

# divisor: typical diacritic share for that language; hits: typical stopword
# share. Scores are capped at 1.0.
_PROFILES = {
    "cs": {"chars": CZECH_CHARS, "words": CZECH_WORDS,
           "diac_div": 0.10, "word_div": 0.18, "diac_w": 0.6},
    "pl": {"chars": POLISH_CHARS, "words": POLISH_WORDS,
           "diac_div": 0.08, "word_div": 0.16, "diac_w": 0.6},
    "en": {"chars": set(), "words": ENGLISH_WORDS,
           "diac_div": 0.01, "word_div": 0.25, "diac_w": 0.0},
}

WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
LANGUAGES = ("cs", "pl", "en")

# Reply headers and quoted lines carry the *original* language; ignoring them
# keeps a short English reply on a Czech thread from being read as Czech — and
# keeps quoted questions from making a reply look like it asks something.
_REPLY_HEADER = re.compile(
    r"(?i).*(?:wrote:|napsal(?:a)?:|napisał(?:a)?:|original message|"
    r"původní zpráva|wiadomość oryginalna).*$")
_QUOTE_SEPARATOR = re.compile(r"^\s*_{8,}\s*$")
_QUOTE_FROM = re.compile(r"^\s*(?:From|Od|De|Von|Van|Da)\s*:")
_QUOTE_WHEN = re.compile(
    r"^\s*(?:Sent|Wysłano|Datum|Gesendet|Date|Envoyé|Enviado)\s*:")


def clean_text(text):
    """Keep the message's own words: drop quoted lines and reply headers."""
    lines = (text or "").splitlines()
    out = []
    for i, line in enumerate(lines):
        if line.lstrip().startswith(">"):
            continue
        if _QUOTE_SEPARATOR.match(line) or _REPLY_HEADER.match(line):
            break
        # Outlook quote block: "From: …" followed by "Sent:" within a few lines.
        if _QUOTE_FROM.match(line) and any(
                _QUOTE_WHEN.match(l) for l in lines[i + 1:i + 6]):
            break
        out.append(line)
    return "\n".join(out)[:2500]


def language_score(text, lang):
    """0..1 heuristic score that ``text`` is written in ``lang``."""
    if not text:
        return 0.0
    profile = _PROFILES[lang]
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return 0.0
    diac = sum(1 for ch in letters if ch in profile["chars"]) / len(letters)
    tokens = WORD_RE.findall(text.lower())
    if not tokens:
        return round(min(1.0, (diac / profile["diac_div"]) * profile["diac_w"]), 3)
    hits = sum(1 for tok in tokens if tok in profile["words"]) / len(tokens)
    word_w = 1.0 - profile["diac_w"]
    score = ((diac / profile["diac_div"]) * profile["diac_w"]
             + (hits / profile["word_div"]) * word_w)
    return round(min(1.0, score), 3)


def scores(text):
    return {lang: language_score(text, lang) for lang in LANGUAGES}


def detect_language(text, threshold=0.35, margin=1.4):
    """Return (lang, scores).

    ``lang`` is 'und' when the best heuristic score is below ``threshold`` or
    is not ``margin`` times the runner-up — i.e. when the evidence is too weak
    to tell, in which case the caller translates rather than skipping.
    """
    all_scores = scores(clean_text(text))
    ranked = sorted(all_scores.values(), reverse=True)
    lang = max(all_scores, key=all_scores.get)
    if all_scores[lang] >= threshold and all_scores[lang] >= margin * max(ranked[1], 0.01):
        return lang, all_scores
    return "und", all_scores


if __name__ == "__main__":
    import sys
    text = " ".join(sys.argv[1:]) or sys.stdin.read()
    lang, all_scores = detect_language(text)
    print(lang, all_scores)
