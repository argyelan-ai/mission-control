"""The code guard of the dictation clean-up.

The model may smooth a dictated text, but it may never lose or invent what
matters. This guard compares the raw text with the model's answer and names
what went wrong; any finding means the raw text stays.

What it protects, taken from the RAW text: numbers and number words,
negations, command-like or path-like words (``/``, ``-``, ``_``) and capitalised
words in the middle of a sentence (names, technical terms). A protected word
may disappear only when a spoken correction cue follows within the next four
words and after a pause ("Monday, no, Tuesday": Monday goes, with its cue); a
negation only before a cue that is nothing else. Numbers and names keep their order. Smoothing only takes
words away: a word that is not in the raw text, or stands more often in the
answer than there, is flagged ("more" that became "less", another hour). So is
an answer more than 20 % longer.

Measured on invented dictations (docs of the measurement, ADR-120): no false
alarm on 138 good answers of the main set, 6 of 36 on the extra set (two sentences, three runs each); a lost
number, a lost negation and an invented number were caught every time in the
built-in breakages; lost names and commands about 80 %, the wrong side of a
correction about 78 %. The rule on new words was checked later on the same 174
recorded answers: no alarm. It sees loss and invention, not meaning: a dropped
emphasis ("very, very") or a dropped ordinary word passes. It is a net, not a proof.

The word lists are German on purpose: the instruction is German, so is the
text that is checked.
"""
from __future__ import annotations

import re
from collections import Counter

# Negations, number words and correction cues of German speech.
_NEGATIONS = {  # lang-de-ok
    "nicht", "kein", "keine", "keinen", "keinem", "keiner", "nie", "niemals",  # lang-de-ok
    "nein", "ohne", "nichts", "niemand", "nirgends", "kaum", "weder",  # lang-de-ok
}
_NUMBER_WORDS = {  # lang-de-ok
    "null", "eins", "ein", "zwei", "drei", "vier", "fünf", "sechs", "sieben", "acht",  # lang-de-ok
    "neun", "zehn", "elf", "zwölf", "hundert", "tausend", "halb", "viertel",  # lang-de-ok
    "dreizehn", "vierzehn", "fünfzehn", "sechzehn", "siebzehn", "achtzehn", "neunzehn",  # lang-de-ok
    "zwanzig", "dreissig", "vierzig", "fünfzig", "sechzig", "siebzig", "achtzig", "neunzig",  # lang-de-ok
}
# Spoken corrections. Only the first group may take a negation away: the words
# of the second are ordinary words too ("not better than before").
_CLEAR_CUES = {"nein", "sorry", "warte", "pardon", "korrigiere"}  # lang-de-ok
_CUES = _CLEAR_CUES | {"meine", "besser", "eigentlich"}  # lang-de-ok
_HESITATIONS = {"äh", "ähm"}  # lang-de-ok
_CUE_SPAN = 4
_PUNCT = ",.?!:;"
_TOKEN = re.compile(r"[\w/\-_]+(?:\.\w+)*|[,.?!:;]")
_WORD = re.compile(r"[\w/\-_]+(?:\.\w+)*")


def protected_words(text: str) -> tuple[list[str], list[tuple[int, str, str]]]:
    """``(tokens, [(index, lower-cased word, kind)])`` — kind is ``number``,
    ``negation``, ``command`` or ``name``. A "no" right after a comma is a
    spoken correction cue, not a negation, and is not protected."""
    tokens = _TOKEN.findall(text)
    found: list[tuple[int, str, str]] = []
    sentence_start, previous = True, ""
    for i, word in enumerate(tokens):
        if word in _PUNCT:
            if word in ".?!:":
                sentence_start = True
            previous = word
            continue
        low = word.lower()
        kind = None
        if re.search(r"\d", word) or low in _NUMBER_WORDS:
            kind = "number"
        elif low in _NEGATIONS:
            kind = None if (low == "nein" and previous == ",") else "negation"  # lang-de-ok
        elif re.search(r"[/_]|^--|-", word) or word.startswith("-"):
            kind = "command"
        elif word[0].isupper() and not sentence_start:
            kind = "name"
        if kind:
            found.append((i, low, kind))
        sentence_start, previous = False, word
    return tokens, found


def _cue_follows(tokens: list[str], index: int, cues: set[str]) -> bool:
    """A cue within the next words that begins after a pause: a comma, a full
    stop or a hesitation. "My wife" and "not better" are no corrections."""
    seen = 0
    for i in range(index + 1, len(tokens)):
        word = tokens[i].lower()
        if word in _PUNCT:
            continue
        seen += 1
        if seen > _CUE_SPAN:
            return False
        start = i - 1 if word == "meine" and tokens[i - 1].lower() == "ich" else i  # lang-de-ok
        if word == "meine" and start == i:  # lang-de-ok
            continue
        before = tokens[start - 1].lower()
        if word in cues and (before in _PUNCT or before in _HESITATIONS):
            return True
    return False


def _in_order(raw: list[str], answer: list[str]) -> bool:
    rest = iter(raw)
    return all(word in rest for word in answer)


def _words(text: str) -> Counter[str]:
    return Counter(_WORD.findall(text.lower()))


def check(raw: str, answer: str) -> list[str]:
    """What is wrong with ``answer``, as short codes; empty = nothing found."""
    raw, answer = raw.replace("ß", "ss"), answer.replace("ß", "ss")  # one word, two spellings  # lang-de-ok
    tokens, protected = protected_words(raw)
    have: dict[str, int] = {}
    for word in _WORD.findall(answer.lower()):
        have[word] = have.get(word, 0) + 1

    need: dict[str, int] = {}
    for i, word, kind in protected:
        if _cue_follows(tokens, i, _CLEAR_CUES if kind == "negation" else _CUES):
            continue
        if kind in ("name", "command") and word in [
            t.lower() for t in tokens[max(0, i - 8):i] + tokens[i + 1:i + 9]
        ]:
            need[word] = max(need.get(word, 0), 1)  # said twice near each other
            continue
        need[word] = need.get(word, 0) + 1

    flags = [f"lost:{word}" for word, n in need.items() if have.get(word, 0) < n]
    fixed = {word for _, word, kind in protected if kind in ("number", "name")}
    if not _in_order([t.lower() for t in tokens], [w for w in _WORD.findall(answer.lower()) if w in fixed]):
        flags.append("order")
    flags += [f"new:{word}" for word in _words(answer) - _words(raw)]
    if len(answer) > len(raw) * 1.2 + 10:
        flags.append("too_long")
    return flags
