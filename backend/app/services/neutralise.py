"""Lock 5 of ADR-110 (§7): foreign images and links in a sealed place's
chats are neutralised on the SERVER, at the emit point — whatever client
shows the text afterwards (web, phone, record export).

One module, two functions (ADR-110 §7, ADR-113 §5 "one neutraliser"):

* :func:`neutralise` — text in, text out. An image whose target is not an
  MC file route becomes ``[image from <host> — not loaded]``; a link
  becomes plain text with its host, except chat permalinks and MC file
  routes. The rule goes by the SHAPE of the target: a link into
  ``/api/v1/…`` with a query becomes text too, and so does every relative,
  ``data:``, ``javascript:`` or protocol-relative target.
* :func:`seal_text` — the strict emit-point gate. ``seal_text(sealed,
  text)`` raises :class:`SealStateUnknown` unless ``sealed`` is a real
  ``bool``; ``True`` neutralises, ``False`` returns the text unchanged. A
  missing value is loud, never a silent "not sealed".

:func:`seal_event` applies :func:`seal_text` to every string of a chat
event (nested dicts and lists included) — the parser wrapper of every
transcript adapter (emit point 1), the live preview poll of a further chat
(2) and the two task-view preview readers (3) use it. ADR-113 PR W imports
this module for emit points 4 and 5 (``write_card()``, ``/cards/resolve``);
there is no second sanitiser.

What is covered (the vectors of ADR-110 §7): inline, reference-style and
auto links and images, raw ``<img>`` / ``<a>`` (and every other raw tag
that carries a URL attribute), ``data:`` and protocol-relative targets, an
image pointing at a probe host, a link into ``/api/v1/…``, bare ``http(s)``
and ``www.`` addresses (GFM autolinks them). A last pass breaks any ``](``
and any reference definition the patterns above did not consume, so a
construct the patterns miss renders as text, never as a link.

The page CSP and the narrow session cookie (#1137) are the second layer for
every chat; this module is the first, and the only one for non-web clients.
"""
from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

__all__ = [
    "SealStateUnknown",
    "is_mc_file_route",
    "is_chat_permalink",
    "neutralise",
    "seal_event",
    "seal_text",
]


class SealStateUnknown(RuntimeError):
    """``sealed`` was not a real ``bool`` at an emit point (ADR-110 §7).

    Raised instead of guessing "not sealed": a code path that forgot to
    carry the flag breaks loudly."""


# ── allowed targets (by shape) ───────────────────────────────────────────

#: MC's own file routes — the same templates the session cookie may
#: authenticate (``auth.COOKIE_FILE_ROUTES``), as path regexes. A segment
#: is one path piece without ``/``, ``?``, ``#``, ``%`` or ``\``.
_SEG = r"[A-Za-z0-9._~-]+"


def _template_regex(template: str) -> re.Pattern[str]:
    out = []
    for part in template.split("/"):
        out.append(_SEG if part.startswith("{") and part.endswith("}") else re.escape(part))
    return re.compile("/".join(out))


def _file_route_patterns() -> tuple[re.Pattern[str], ...]:
    from app.auth import COOKIE_FILE_ROUTES

    return tuple(_template_regex(t) for t in sorted(COOKIE_FILE_ROUTES))


_FILE_ROUTES: tuple[re.Pattern[str], ...] | None = None


def is_mc_file_route(target: str) -> bool:
    """A relative path onto one of MC's own file routes, without a query,
    fragment, encoding or dot segment. ``/api/v1/files/content?path=…``
    therefore does NOT count (a query is never allowed)."""
    global _FILE_ROUTES
    if _FILE_ROUTES is None:
        _FILE_ROUTES = _file_route_patterns()
    if not target.startswith("/api/v1/") or any(c in target for c in "?#%\\ \t\n\"'<>"):
        return False
    if "/../" in target or "/./" in target or target.endswith(("/..", "/.")):
        return False
    return any(p.fullmatch(target) for p in _FILE_ROUTES)


_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
#: Query keys of a chat link (``frontend-v2/src/lib/chatHistory.ts``
#: ``chatUrl`` / ``chatEntryHref``: ``/sessions?<kind>=<id>[&chat=<id>][&enter=1]``).
_PERMALINK_ID_KEYS = frozenset({"agent", "chat", "group", "head"})


def is_chat_permalink(target: str) -> bool:
    """A relative link to one chat on the sessions page: ``/sessions?`` with
    only chat keys whose values are UUIDs (plus ``enter=1``)."""
    if not target.startswith("/sessions?") or any(c in target for c in "#\\ \t\n\"'<>"):
        return False
    query = target[len("/sessions?"):]
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return False
    if not pairs:
        return False
    for key, value in pairs:
        if key == "enter":
            if value != "1":
                return False
        elif key not in _PERMALINK_ID_KEYS or not _UUID.fullmatch(value):
            return False
    return True


def _allowed_image(target: str) -> bool:
    return is_mc_file_route(target)


def _allowed_link(target: str) -> bool:
    return is_mc_file_route(target) or is_chat_permalink(target)


# ── how a foreign target is shown ────────────────────────────────────────

_HOST_OK = re.compile(r"[A-Za-z0-9.\-\[\]:]{1,253}")


def host_of(target: str) -> str:
    """A short, plain name for where ``target`` points: the host of an
    absolute or protocol-relative address (``www.`` dropped, so GFM does
    not autolink it again), the scheme of a ``data:`` / ``javascript:`` /
    ``mailto:`` address, ``MC`` for a relative one."""
    raw = html.unescape(target).strip().strip("<>").strip()
    if raw.startswith("//") or re.match(r"[A-Za-z][A-Za-z0-9+.\-]*://", raw):
        try:
            netloc = urlsplit(raw if not raw.startswith("//") else "http:" + raw).hostname or ""
        except ValueError:
            netloc = ""
        netloc = netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]
        return netloc if netloc and _HOST_OK.fullmatch(netloc) else "unknown host"
    m = re.match(r"([A-Za-z][A-Za-z0-9+.\-]*):", raw)
    if m and not raw.startswith("/"):
        return f"{m.group(1).lower()} address"
    return "MC"


def _image_marker(target: str) -> str:
    return f"[image from {host_of(target)} — not loaded]"


def _link_text(text: str, target: str) -> str:
    label = text.strip()
    host = host_of(target)
    return f"{label} ({host})" if label else f"(link to {host})"


# ── patterns ─────────────────────────────────────────────────────────────

#: Bracketed text with one level of nested brackets (``[a [b] c]``).
_BRACKET = r"\[((?:[^\[\]\\]|\\.|\[(?:[^\[\]\\]|\\.){0,500}\]){0,1000})\]"
#: An inline destination: ``<…>`` or a run without spaces and with balanced
#: parentheses one level deep, then an optional title.
_DEST = (
    r"\(\s*(<[^<>\n]{0,2000}>|(?:[^\s()\\]|\\.|\((?:[^\s()\\]|\\.){0,500}\)){0,2000})"
    r"(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^()\n]*\)))?\s*\)"
)
_INLINE_IMAGE = re.compile(r"!" + _BRACKET + _DEST)
_INLINE_LINK = re.compile(_BRACKET + _DEST)
_REF_IMAGE = re.compile(r"!" + _BRACKET + r"(?:\[[^\[\]\n]*\])?")
_REF_DEF = re.compile(r"(?m)^[ \t]{0,3}\[([^\]\n]+)\]:[ \t]*(\S+)[^\n]*$")
_AUTOLINK = re.compile(r"<([A-Za-z][A-Za-z0-9+.\-]{1,31}:[^\s<>]*|[^\s<>@]+@[^\s<>@]+)>")
#: Tag bodies are bounded ({0,N}): an unclosed ``<a `` repeated thousands
#: of times must not make every start scan to the end of the text.
_HTML_IMG = re.compile(r"<img\b[^>]{0,2000}>?", re.IGNORECASE)
_HTML_A = re.compile(r"<a\b([^>]{0,2000})>(.{0,2000}?)</a\s*>", re.IGNORECASE | re.DOTALL)
_HTML_A_OPEN = re.compile(r"<a\b[^>]{0,2000}>?", re.IGNORECASE)
#: Any other raw tag that carries an address in an attribute (or a CSS
#: ``url(``): ``<iframe src>``, ``<video poster>``, ``<object data>``,
#: ``<form action>``, ``<svg><image href>``, ``<meta … url=…>``, ``style``.
_HTML_URL_TAG = re.compile(
    r"<[A-Za-z][A-Za-z0-9:-]{0,64}\b[^>]{0,2000}?"
    r"(?:\b(?:src|srcset|href|xlink:href|action|formaction|data|poster|background|cite|ping|lowsrc|dynsrc|content)\s*="
    r"|url\s*\()[^>]{0,2000}>?",
    re.IGNORECASE,
)
_ATTR = re.compile(r"""\b(?:src|href|xlink:href|data|poster|action)\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)""", re.IGNORECASE)
_BARE_URL = re.compile(r"(?i)\b(?:https?|ftp)://[^\s<>()\[\]\"'`]+|\bwww\.[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+[^\s<>()\[\]\"'`]*")
_STASH = "\x00"


def _attr_target(attrs: str) -> str:
    m = _ATTR.search(attrs)
    return m.group(1).strip("\"'") if m else ""


def _dest(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("<") and raw.endswith(">"):
        raw = raw[1:-1]
    return raw


def neutralise(text: str) -> str:
    """``text`` with every foreign image and link turned into plain text.

    Allowed constructs (an image onto an MC file route, a link onto an MC
    file route or a chat permalink) stay exactly as written. Idempotent:
    the markers are plain text and match no pattern again."""
    if not isinstance(text, str) or not text:
        return text
    text = text.replace(_STASH, "")
    kept: list[str] = []

    def keep(s: str) -> str:
        kept.append(s)
        return f"{_STASH}{len(kept) - 1}{_STASH}"

    # An allowed construct is rebuilt from its parts — its label
    # neutralised too (raw HTML inside the brackets of an allowed link must
    # not survive), its title dropped — and kept out of the later passes.
    def inline_image(m: re.Match[str]) -> str:
        target = _dest(m.group(2))
        if _allowed_image(target):
            return keep(f"![{neutralise(m.group(1))}]({target})")
        return _image_marker(target)

    def inline_link(m: re.Match[str]) -> str:
        label, target = m.group(1), _dest(m.group(2))
        if _allowed_link(target):
            return keep(f"[{neutralise(label)}]({target})")
        return _link_text(label, target)

    def html_link(m: re.Match[str]) -> str:
        target = _attr_target(m.group(1))
        inner = re.sub(r"<[^>]{0,2000}>", "", m.group(2))
        if _allowed_link(target):
            return keep(f"[{neutralise(inner)}]({target})")
        return _link_text(inner, target)

    # Images first, so a linked image ``[![x](a)](b)`` loses its image
    # before the link around it is read.
    text = _INLINE_IMAGE.sub(inline_image, text)
    text = _INLINE_LINK.sub(inline_link, text)
    # Reference definitions go: without a definition no reference-style
    # link or image resolves. The definition line keeps its label and host.
    text = _REF_DEF.sub(lambda m: f"({m.group(1).strip()}: {host_of(m.group(2))})", text)
    text = _REF_IMAGE.sub(lambda m: f"[image: {m.group(1).strip() or 'untitled'} — not loaded]", text)
    text = _AUTOLINK.sub(lambda m: f"(link to {host_of(m.group(1))})", text)
    # Raw HTML: <img> → marker, <a>…</a> → its text + host, any other tag
    # with an address in an attribute → a plain marker.
    text = _HTML_IMG.sub(lambda m: _image_marker(_attr_target(m.group(0))), text)
    text = _HTML_A.sub(html_link, text)
    text = _HTML_A_OPEN.sub(lambda m: f"(link to {host_of(_attr_target(m.group(0)))})", text)
    text = _HTML_URL_TAG.sub("[embedded element — not loaded]", text)
    text = _BARE_URL.sub(lambda m: host_of(m.group(0) if "://" in m.group(0) else "http://" + m.group(0)), text)
    # Last wall: whatever bracket syntax survived the patterns can no longer
    # form a link. ``] (`` is no inline link; ``]\:`` is no reference
    # definition — wherever it stands (a blockquote, a list item, a table
    # cell, a multi-line or escaped label), so no reference-style link or
    # image can resolve.
    text = text.replace("](", "] (").replace("]:", "]\\:")
    if kept:
        text = re.sub(f"{_STASH}(\\d+){_STASH}", lambda m: kept[int(m.group(1))], text)
    return text


def seal_text(sealed: Any, text: Any) -> Any:
    """The strict gate of every emit point (ADR-110 §7).

    ``sealed`` must be a real ``bool`` — ``None``, ``0``, ``"false"`` or any
    other value raises :class:`SealStateUnknown`. ``True`` neutralises a
    string; ``False`` returns ``text`` unchanged. Non-string ``text`` passes
    through (after the check)."""
    if type(sealed) is not bool:
        raise SealStateUnknown(f"sealed must be a bool at an emit point, got {type(sealed).__name__}")
    if not sealed or not isinstance(text, str):
        return text
    return neutralise(text)


def seal_event(sealed: Any, event: Any) -> Any:
    """:func:`seal_text` over every string of an event (dicts and lists
    recursively; keys stay). The check runs even for an event without any
    string, so a missing flag is loud on every path."""
    if type(sealed) is not bool:
        raise SealStateUnknown(f"sealed must be a bool at an emit point, got {type(sealed).__name__}")
    if not sealed:
        return event
    return _seal_tree(event)


def _seal_tree(obj: Any) -> Any:
    if isinstance(obj, str):
        return neutralise(obj)
    if isinstance(obj, dict):
        return {k: _seal_tree(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_seal_tree(v) for v in obj]
    return obj
