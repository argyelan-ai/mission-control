"""What is said aloud of an answer.

An answer is Markdown. The voice must hear the words, not the markup, so the
text is cleaned here, in code, before any voice sees it:

* a code block and a table are announced ("Here is a code block with 12
  lines"), never read;
* a link is read by its words, a bare address is "a link", a path is its file
  name, a commit hash is "a hash";
* headings, list marks, quotes, emphasis, tags and emoji are dropped, and a
  line ends like a sentence so the voice pauses;
* abbreviations are spelled out ("z. B." is "zum Beispiel");
* English words in German text get the spelling in ``pronunciation``.

What was said is shorter than the Markdown, so the length limit counts this
text, not the source.
"""
from __future__ import annotations

import re

from app.services.speech.pronunciation import respell

# What the voice says in place of what it does not read. German and English;
# any other language gets English.
_SAY = {
    "de": {  # lang-de-ok
        "code": ("Hier steht ein Codeblock mit einer Zeile.", "Hier steht ein Codeblock mit {n} Zeilen."),  # lang-de-ok
        "table": ("Hier steht eine Tabelle mit einer Zeile.", "Hier steht eine Tabelle mit {n} Zeilen."),  # lang-de-ok
        "table0": "Hier steht eine Tabelle.",  # lang-de-ok
        "link": "ein Link",
        "image": "ein Bild",
        "hash": "ein Hash",
    },
    "en": {
        "code": ("Here is a code block with 1 line.", "Here is a code block with {n} lines."),
        "table": ("Here is a table with 1 row.", "Here is a table with {n} rows."),
        "table0": "Here is a table.",
        "link": "a link",
        "image": "an image",
        "hash": "a hash",
    },
}

_ABBREVIATIONS = {
    "de": [  # lang-de-ok
        (r"\bz\.\s?B\.", "zum Beispiel"),
        (r"\bd\.\s?h\.", "das heisst"),
        (r"\bu\.\s?a\.", "unter anderem"),
        (r"\bz\.\s?T\.", "zum Teil"),
        (r"\bv\.\s?a\.", "vor allem"),
        (r"\busw\.", "und so weiter"),
        (r"\bbzw\.", "beziehungsweise"),
        (r"\bbspw\.", "beispielsweise"),
        (r"\bggf\.", "gegebenenfalls"),
        (r"\bevtl\.", "eventuell"),
        (r"\binkl\.", "inklusive"),
        (r"\bvgl\.", "vergleiche"),
        (r"\bca\.", "circa"),
        (r"\bNr\.", "Nummer"),
        (r"\betc\.", "et cetera"),
    ],
    "en": [
        (r"\be\.\s?g\.", "for example"),
        (r"\bi\.\s?e\.", "that is"),
        (r"\bvs\.", "versus"),
        (r"\bapprox\.", "approximately"),
        (r"\betc\.", "et cetera"),
    ],
}

_FENCE = re.compile(r"^[ \t]*(```|~~~).*?(?:^[ \t]*\1[ \t]*$|\Z)", re.S | re.M)
_TABLE_LINE = re.compile(r"^\s*\|.*\|?\s*$")
_RULE_CELL = re.compile(r":?-{2,}:?")
# Everything that looks for an end is bounded: an unclosed mark looks this far,
# not to the end of the text. Unbounded it took time quadratic in the length,
# and `re` holds the GIL: one text of the allowed length stopped the whole API.
_IMAGE = re.compile(r"!\[([^\]]{0,500})\]\([^)]{0,2000}\)")
_LINK = re.compile(r"\[([^\]]{1,500})\]\([^)]{0,2000}\)")
_REFLINK = re.compile(r"\[([^\]]{1,500})\]\[[^\]]{0,500}\]")
_AUTOLINK = re.compile(r"<(?:https?|ftp)://[^>\s]{1,2000}>")
_URL = re.compile(r"\bhttps?://[^\s<>)\]]+|\bwww\.[^\s<>)\]]+", re.I)
_TAG = re.compile(r"</?[A-Za-z][^>]{0,2000}>")
_CODE = re.compile(r"(?<!`)(`{1,3})(?!`)(.{1,500}?)(?<!`)\1(?!`)", re.S)
_HASH = re.compile(r"^[0-9a-f]{7,64}$", re.I)
# A whole run of path characters; which of them are paths is decided in `path`.
_PATH_WORD = re.compile(r"[\w.@+~/-]+")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d{1,3}[.)])\s+")
_QUOTE = re.compile(r"^\s*(?:>\s?)+")
_RULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_EMPHASIS = [
    re.compile(r"(\*\*|__)(?=\S)(.{1,500}?)(?<=\S)\1"),
    re.compile(r"(?<![\w*])\*(?=\S)(.{1,500}?)(?<=\S)\*(?![\w*])"),
    re.compile(r"(?<![\w_])_(?=\S)(.{1,500}?)(?<=\S)_(?![\w_])"),
    re.compile(r"~~(?=\S)(.{1,500}?)(?<=\S)~~"),
]
_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF\U0001F1E6-\U0001F1FF"
    "\U0000FE0F\U0000200D\U000020E3\U00002300-\U000023FF\U00002190-\U000021FF\U000025A0-\U000025FF]"
)
_ENDS_LIKE_A_SENTENCE = (".", "!", "?", ":", ";", ",", "…")


def _says(language: str | None) -> tuple[str, dict]:
    lang = "de" if (language or "de") == "de" else "en"
    return lang, _SAY[lang]


def _is_table_rule(line: str) -> bool:
    cells = line.strip().removeprefix("|").removesuffix("|").split("|")
    return all(_RULE_CELL.fullmatch(c.strip()) for c in cells)


def _announce_tables(text: str, table: tuple[str, str], table0: str) -> str:
    out: list[str] = []
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        # A table is a header line, then a rule line of dashes, then rows.
        if _TABLE_LINE.match(lines[i]) and "|" in lines[i]:
            j = i
            while j < len(lines) and _TABLE_LINE.match(lines[j]) and "|" in lines[j]:
                j += 1
            block = lines[i:j]
            if len(block) >= 2 and _is_table_rule(block[1]):
                rows = len(block) - 2
                out += ["", (table[0] if rows == 1 else table[1].format(n=rows)) if rows else table0, ""]
            else:
                # No table: the whole run is done, not looked at again per line.
                out += block
            i = j
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def _code_words(m: re.Match, say: dict) -> str:
    code = m.group(2).strip()
    if _HASH.match(code):
        return say["hash"]
    if "/" in code and " " not in code:
        return code.rstrip("/").rsplit("/", 1)[-1]
    return code


def clean_for_speech(text: str, language: str | None = "de") -> str:
    lang, say = _says(language)
    t = text.replace("\r\n", "\n").replace("\r", "\n")

    def fence(m: re.Match) -> str:
        body = m.group(0).strip("\n").split("\n")
        # The opening line (and a closing fence, if there is one) are not code.
        inner = [ln for ln in body[1:] if ln.strip() and not re.match(r"^\s*(```|~~~)\s*$", ln)]
        n = len(inner)
        word = say["code"][0] if n == 1 else say["code"][1].format(n=n)
        return f"\n\n{word}\n\n"

    t = _FENCE.sub(fence, t)
    t = _announce_tables(t, say["table"], say["table0"])
    t = _IMAGE.sub(lambda m: m.group(1).strip() or say["image"], t)
    t = _LINK.sub(r"\1", t)
    t = _REFLINK.sub(r"\1", t)
    t = _AUTOLINK.sub(say["link"], t)
    t = _URL.sub(say["link"], t)
    t = _CODE.sub(lambda m: _code_words(m, say), t).replace("`", "")
    t = _TAG.sub(" ", t)

    # A bare path in the text is its file name.
    def path(m: re.Match) -> str:
        word = m.group(0)
        if "/" not in word:
            return word
        name = word.rstrip("/").rsplit("/", 1)[-1]
        looks_like_a_path = word.startswith(("/", "~", ".")) or "." in name
        return name if looks_like_a_path and name else word

    t = _PATH_WORD.sub(path, t)

    lines: list[str] = []
    for raw in t.split("\n"):
        if _RULE.match(raw):
            continue
        line = _HEADING.sub("", raw)
        line = _QUOTE.sub("", line)
        line = _BULLET.sub("", line)
        for rule in _EMPHASIS:
            line = rule.sub(lambda m: m.group(m.lastindex), line)
        line = _EMOJI.sub("", line)
        line = re.sub(r"(?<=\w)_(?=\w)", " ", line)
        line = re.sub(r"[ \t]+", " ", line).strip()
        if line and not any(ch.isalnum() for ch in line):
            continue
        if line and not line.endswith(_ENDS_LIKE_A_SENTENCE):
            line += "."
        lines.append(line)

    t = "\n".join(lines)
    for pattern, spoken in _ABBREVIATIONS[lang]:
        t = re.sub(pattern, spoken, t)
    t = respell(t, lang)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    return t if any(ch.isalnum() for ch in t) else ""
