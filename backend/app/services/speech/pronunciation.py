"""English words in German text, written so the German voice says them right.

The voice reads every word with German sounds: "Branch" becomes "Branche".
This list gives such a word the spelling that makes it sound right. It is
data, not logic: add a word, add a line.

Where the entries come from: each was spoken by the voice and heard back by a
speech recogniser, with the plain word and with the respelling. Only
words that came back better are listed; words the voice already says well
(Container, Token, Release, Update, Browser, Prompt) stay out. The recogniser
is a stand-in for an ear, not an ear.
"""
from __future__ import annotations

import re

# The word as it appears -> what the voice is given. German text only.
GERMAN: dict[str, str] = {
    "Branch": "Brännsch",  # lang-de-ok
    "Deploy": "Diploi",
    "Healthcheck": "Hellth-Check",
    "Backend": "Bäckännd",  # lang-de-ok
    "Cache": "Käsch",  # lang-de-ok
}

_RULES = {
    "de": re.compile(r"\b(" + "|".join(sorted(map(re.escape, GERMAN), key=len, reverse=True)) + r")(s|es|e|en)?\b", re.I),
}


def respell(text: str, language: str) -> str:
    rule = _RULES.get(language)
    if rule is None:
        return text
    table = {k.lower(): v for k, v in GERMAN.items()}
    return rule.sub(lambda m: table[m.group(1).lower()] + (m.group(2) or ""), text)
