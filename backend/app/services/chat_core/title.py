"""What a chat is called: worked out when it is read, stored nowhere.

1. the name a person gave it,
2. the title its program gave it,
3. the beginning of the first message of the operator that has content,
4. nothing: a client says "new chat" in its own language.

An agent's own chat is called like the agent. What somebody else said (a task,
the voice, a request, a message nobody has a record of) never names a chat. A
line of an old chat that has no record of who said it names nothing either:
the old parsers write the same shape for a dispatched task text, a routed
message and a typed line, and nothing in it tells them apart.

**One title everywhere.** The chat list, the chat's header, the state
document and the search all ask this module (:func:`titles_of` for many chats,
:func:`title_of` for one), so a chat has one name wherever it is shown.

**What "content" means (step 3).** A message that is only an opening ("hey",
"Guten Morgen", "hello there") says nothing about the chat. Such a message is
*weak*: a name that has at most two words, or that begins with an opening word
and has at most four words (:func:`weak`). The first message that is not weak
names the chat; when every message is weak, the first of them does (so a chat
is never called like nobody only because it began with "hey"). The only list
is the opening words below, a closed set of a few greetings of the two UI
languages; the rest is the shape of the message, never a vocabulary.

**When the title changes.** Never because something was said later, with one
exception: a weak title gives way, once, to the first message with content.
After that it stays. Besides that it changes when somebody renames the chat
(always wins), when the program gives a title, when the history is cleared, or
when the message that named the chat is withdrawn (a withdrawn message names
nothing, so the next one does).

**What never becomes a title.** A message with a secret anywhere in its head
names nothing, so a list that is seen over a shoulder shows no more than the
chat does. The secret is looked for in the text as it was written, with its
line breaks taken out, and as it is once the markdown is gone, before the
title is cut from it (a key can hide behind bold marks or a line break, and a
cut can split one); the shapes are those ``heads.redact`` knows, plus a secret word followed
by its value. After ":" or "=" that is always a secret ("token: …" names
nothing, even as a question; the next message names the chat); after "is" it is
one only when the value looks like one (six characters or more with letters and
digits, or with a sign inside) or stands alone in its line, so "The token is
expired" keeps its title. Not recognised: "the password is sunflower and …".
The same holds for the name of an
attachment and for a title the program gave. Code (a fenced block, or text that
is mostly signs) names nothing; a link of any kind (``https://``, ``redis://``
…) is called by its host only.
"""
from __future__ import annotations

import re
import uuid
from typing import Any, Iterable, Sequence
from urllib.parse import urlsplit

from sqlalchemy import func, or_
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.chat_record import Chat, ChatEvent
from app.services.chat_core import values, words

#: So many characters of the first message.
CHARS = 60
#: Among so many first messages the operator's is looked for.
_LOOK = 30
#: Of a message, however long it is.
_HEAD = 4000

#: The opening words of a message that has no content of its own: greetings in
#: English, German and Swiss German. Closed on purpose (see :func:`weak`).
_OPENERS = frozenset({
    "hi", "hey", "hello", "hallo", "hoi", "hej", "moin", "servus", "salut", "ciao", "yo", "hiya", "howdy", "sali",
    "grüezi", "gruezi", "grüss", "gruss", "good", "guten", "gm", "morning", "mahlzeit",  # lang-de-ok
})
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_URL = re.compile(r"[a-z][a-z0-9+.-]*://[^\s<>\"')\]]+", re.IGNORECASE)
_WORD = re.compile(r"[^\W_]+")
#: Less than this share of letters, digits and spaces: signs, not words.
_WORDY = 0.6
_COMMAND = re.compile(r"/[A-Za-z][\w:-]*(\s|$)")
_FILE = re.compile(r"\[(?:Attachment|Anhang): [^\n]*\]\s*$")
_LINE = re.compile(r"^\s*(?:(?:#{1,6}|>|[-*+]|\d{1,3}[.)])\s+)+(?:\[[ xX]\]\s+)?")
_RULE = re.compile(r"^\s*(?:`{3,}.*|~{3,}.*|[-*_=]{3,}|\|?[\s:|-]+\|?)\s*$")
_LINK = re.compile(r"!?\[([^\[\]\n]*)\]\([^()\s]*(?:\s\"[^\"\n]*\")?\)")
_MARKS = re.compile(r"(\*{1,3}|~~|`+)(?=\S)(.+?)(?<=\S)\1")


def _site(url: re.Match[str]) -> str:
    """A bare link in a title is its site: a path or a query can carry what
    nobody meant to put in a list."""
    try:
        return urlsplit(url.group()).hostname or ""
    except ValueError:
        return ""


#: A word that says what a secret is.
_SECRET_WORD = (
    r"\b(?:pass(?:wor[dt])?|passwd|pwd|kennwort|secret|token|api[ _-]?key|schl[uü]ssel|private[ _-]?key)\b"  # lang-de-ok
)
#: The word, then ":" or "=" or "lautet" (always followed by a value).
_GIVEN = re.compile(_SECRET_WORD + r"\s*(?:lautet\b|[:=])", re.IGNORECASE)  # lang-de-ok
#: The word, then a form of "to be" in the two UI languages, and the rest of the line.
_STATED = re.compile(_SECRET_WORD + r"\s+(?:ist|is|are|sind)\b[ \t]*([^\n]*)", re.IGNORECASE)  # lang-de-ok


def _looks_like_a_value(token: str) -> bool:
    """Six characters or more that mix letters and digits, or that have a
    sign inside: what a key or a password looks like, as opposed to a word."""
    token = token.strip(".,;:!?)\"'")
    return len(token) >= 6 and (
        (any(c.isalpha() for c in token) and any(c.isdigit() for c in token)) or bool(re.search(r"\w[^\w\s]+\w", token)))


def _says_a_secret(text: str) -> bool:
    """A secret word followed by its value.

    After ":" or "=" (or "lautet") it is ALWAYS a secret, whatever follows:
    "password=sunflower" cannot be told from a sentence otherwise. The price is
    accepted: "Token: how many does the bench use?" gets no title of its own,
    and the next message names the chat.

    After a form of "to be" ("is", "are" and the German ones) only a value counts: the next word looks
    like one (:func:`_looks_like_a_value`), or it is the only thing left of the
    line. "The token is expired" says no secret. Known rest: "the password is
    sunflower and …" is not recognised, since a plain word cannot be told from
    an ordinary sentence."""
    if _GIVEN.search(text):
        return True
    for found in _STATED.finditer(text):
        rest = found.group(1).split()
        if rest and (_looks_like_a_value(rest[0]) or len(rest) == 1):
            return True
    return False


def _holds_secret(text: str) -> bool:
    """A secret in ``text``: the shapes ``heads.redact`` knows, as it stands,
    with its line breaks and its invisible characters taken out (a key can be
    split by either), or a secret word with its value behind it."""
    from app.services.heads.redact import mask_text

    plain = values._HIDDEN.sub("", text)
    tries = (text, re.sub(r"\s*\n\s*", "", text), plain, re.sub(r"\s*\n\s*", "", plain))
    return any(mask_text(t) != t for t in tries) or _says_a_secret(text) or _says_a_secret(plain)


def beginning(text: str) -> str:
    """The first words of a message, without its markdown. Empty for a
    command, for one that has no words, for code, and for one that carries a
    secret."""
    text = text.strip()[:_HEAD]
    if _COMMAND.match(text) or _holds_secret(text):
        return ""
    kept, fenced = [], False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if fenced or _FILE.match(line) or _RULE.match(line):
            continue
        line = _URL.sub(_site, _LINK.sub(r"\1", _LINE.sub("", line)))
        kept.append(_MARKS.sub(r"\2", line))
    said = values.shown(" ".join(" ".join(kept).split()))
    if _holds_secret(said):
        return ""  # a key that markdown or a line break had hidden; the title is a cut of this text, so it holds none
    if said and sum(c.isalnum() or c.isspace() for c in said[:CHARS * 2]) < _WORDY * len(said[:CHARS * 2]):
        return ""  # signs, not words
    if len(said) <= CHARS:
        return said
    head = said[:CHARS + 1]
    cut = head.rfind(" ")
    return (head[:cut] if cut >= CHARS // 2 else said[:CHARS]).rstrip(" ,;:.-–") + "…"


def weak(name: str) -> bool:
    """A name that says nothing of the chat: an opening, a greeting, a word
    like "test" (two words or fewer), or a few words that begin with one."""
    found = _WORD.findall(name)
    return len(found) <= 2 or (len(found) <= 4 and found[0].casefold() in _OPENERS)


def _pick(messages: Iterable[dict[str, Any]]) -> str | None:
    """The first name with content; else the first name there is."""
    names = [name for m in messages if (name := _of(m))]
    return next((n for n in names if not weak(n)), names[0] if names else None)


def _of(message: dict[str, Any]) -> str:
    """What this message would call the chat: what the operator said, with a
    record of it. A line with no record names nothing (see the module
    docstring), and neither does a withdrawn one."""
    if message.get("origin") != "operator" or message.get("withdrawn") or message.get("record") not in (words.MC, words.BEFORE):
        return ""
    if named := beginning(str(message.get("text") or "")):
        return named
    if str(message.get("text") or "").strip():
        return ""  # a command
    files = message.get("attachments")
    first = files[0] if isinstance(files, list) and files and isinstance(files[0], dict) else {}
    name = values.shown(str(first.get("name") or ""))[:CHARS]
    return "" if _holds_secret(name) else name


def _program(title: Any) -> str | None:
    """The title a program gave, unless it carries a secret (a title must not
    lift one into the list more than the message already does)."""
    text = title.strip() if isinstance(title, str) else ""
    return text if text and not _holds_secret(text) else None


def _by_hand(chat: Chat, agent: Agent | None, first: str | None) -> str | None:
    """The name a person gave the chat. MC writes the agent's name into a new
    chat, and notes nowhere whose name it is: a title that is the agent's name,
    its slug, the name of the agent's own chat or "Chat" was not given by hand.
    (An agent that was renamed: its own chat still has the old name.)"""
    if chat.agent_default or not chat.title or (chat.legacy_agent_id is None and chat.place_id is None):
        return chat.title or None
    made = {"Chat", first, *((agent.name, agent.slug) if agent is not None else ())}
    return None if chat.title in {str(n)[:200] for n in made if n} else chat.title


def _choose(chat: Chat, agent: Agent | None, first: str | None, said: Iterable[dict[str, Any]], queue: Iterable[dict[str, Any]],
            program: Any = None) -> str | None:
    """THE rule, for one chat: by hand, else the program's, else the first
    message with content (what was said, then what waits). Both
    :func:`title_of` and :func:`titles_of` only fetch what this needs."""
    if named := _by_hand(chat, agent, first):
        return named
    if named := _program(program):
        return named
    return _pick([*said, *queue])


async def _agents_of(session: AsyncSession, chats: Sequence[Chat]) -> tuple[dict[uuid.UUID, Agent], dict[uuid.UUID, str]]:
    """The agents and the names of the agents' own chats that :func:`_by_hand`
    needs, for many chats in two questions."""
    ids = {c.legacy_agent_id for c in chats if c.legacy_agent_id is not None and not c.agent_default and c.title}
    if not ids:
        return {}, {}
    agents = {a.id: a for a in (await session.exec(select(Agent).where(Agent.id.in_(ids)))).all()}
    firsts = {aid: t for aid, t in (await session.exec(select(Chat.legacy_agent_id, Chat.title).where(
        Chat.legacy_agent_id.in_(ids), Chat.agent_default.is_(True)))).all()}
    return agents, firsts


async def name_of(session: AsyncSession, chat: Chat) -> str | None:
    """:func:`title_of` for whoever has only the chat: the same name as in
    its state document."""
    from app.services import chat_messages

    held = chat.state or {}
    queue = await chat_messages.waiting(session, chat.id, held.get("queue") or [])
    return await title_of(session, chat, (held.get("settings") or {}).get("title"), queue)


async def title_of(session: AsyncSession, chat: Chat, program: str | None, queue: Iterable[dict[str, Any]]) -> str | None:
    """``program``: the title the program gave. ``queue``: what waits, for a
    chat whose first message is no entry yet."""
    from app.services.chat_core.read import after_point

    agents, firsts = await _agents_of(session, [chat])
    agent, first = agents.get(chat.legacy_agent_id), firsts.get(chat.legacy_agent_id)
    if named := _choose(chat, agent, first, [], [], program):
        return named
    q = select(ChatEvent.payload).where(ChatEvent.chat_id == chat.id, ChatEvent.kind == "message", ChatEvent.role == "user")
    if chat.cleared_at is not None:
        q = q.where(after_point(chat.cleared_at))
    said = (await session.exec(q.order_by(ChatEvent.ts, ChatEvent.seq).limit(_LOOK))).all()
    return _choose(chat, agent, first, said, queue, program)


async def titles_of(session: AsyncSession, chats: Sequence[Chat]) -> dict[uuid.UUID, str | None]:
    """:func:`title_of` for many chats in a fixed number of questions (a
    list must not ask once per chat): the same rule (:func:`_choose`), the
    same window of the first :data:`_LOOK` messages. Only a chat whose entries
    give no name with content (none, "hey", a command) asks for what waits in
    its queue, all of them in one question, so the list says what the header says."""
    from app.services import chat_messages
    from app.services.chat_core.read import after_point

    chats = list(chats)
    agents, firsts = await _agents_of(session, chats)

    def of(chat: Chat) -> tuple[Agent | None, str | None]:
        return agents.get(chat.legacy_agent_id), firsts.get(chat.legacy_agent_id)

    out: dict[uuid.UUID, str | None] = {}
    open_: list[Chat] = []
    for chat in chats:
        program = ((chat.state or {}).get("settings") or {}).get("title")
        out[chat.id] = _choose(chat, *of(chat), [], [], program)
        if out[chat.id] is None:
            open_.append(chat)
    if not open_:
        return out
    rank = func.row_number().over(partition_by=ChatEvent.chat_id, order_by=(ChatEvent.ts, ChatEvent.seq)).label("n")
    inner = (
        select(ChatEvent.chat_id.label("chat_id"), ChatEvent.payload.label("payload"), rank)
        .join(Chat, Chat.id == ChatEvent.chat_id)
        .where(ChatEvent.chat_id.in_([c.id for c in open_]), ChatEvent.kind == "message", ChatEvent.role == "user",
               or_(Chat.cleared_at.is_(None), after_point(Chat.cleared_at)))
        .subquery()
    )
    rows = (await session.exec(select(inner.c.chat_id, inner.c.payload).where(inner.c.n <= _LOOK).order_by(inner.c.chat_id, inner.c.n))).all()
    said: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for chat_id, payload in rows:
        said.setdefault(chat_id, []).append(payload)
    # What waits is looked at whenever what was said gives no name with content
    # ("hey", a command, nothing): the header does the same.
    thin = [c for c in open_ if (name := _pick(said.get(c.id, []))) is None or weak(name)]
    empty = {c.id: (c.state or {}).get("queue") or [] for c in thin}
    waiting = await chat_messages.waiting_of(session, empty) if empty else {}
    for chat in open_:
        out[chat.id] = _choose(chat, *of(chat), said.get(chat.id, []), waiting.get(chat.id, []))
    return out
