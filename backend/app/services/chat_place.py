"""Where a chat's harness is (ADR-117 §8): the one place that turns a chat
into an agent. A command names a chat; nothing else of the core takes an
agent id. ADR-117 §12 replaces the inside of :func:`place_of`, not its
callers.

A chat with a place of its own (ADR-121, ``chats.place_id``) has no agent's
container: its program is :func:`program_for`, a stand-in read from the chat
row alone, and every reader that turns a program into a container, a folder
or a shelf asks it for its ``place_id`` first. Its container is reached only
through :func:`place_transport`, and only while :func:`_holding` says the
place is held (ADR-121 §2: one lock, the place ready, no ``docker exec`` into
a paused or stopped place).
"""
from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role, has_role
from app.models.chat_record import Chat
from app.services import chat_record
from app.services.acp_chat_transport import DockerCtlTransport, PlaceNotHeldError


#: Every "no" of a command and its status: the table of
#: ``docs/specs/chat-commands.md``, held to it by a test. 503 is no "no":
#: nobody knows whether it was done.
REFUSALS: dict[str, int] = {
    "chat_gone": 404, "chat_record_disabled": 404, "file_unknown": 404, "message_unknown": 404, "no_workspace": 404,
    "chat_archived": 409, "unsupported": 409, "agent_refused": 409, "agent_busy": 409, "chats_busy": 409, "nothing_running": 409, "turn_over": 409, "turn_not_alone": 409,
    "nothing_to_open": 409, "no_computer": 409, "turn_running": 409, "install_running": 409,
    "place_off": 409, "place_waiting": 409, "place_deferred": 409, "place_failed": 409,
    "conflict": 409, "attachments_unsupported": 409, "attachment_not_delivered": 409, "already_running": 409, "too_early": 409, "outcome_unknown": 409, "earlier_unproven": 409, "message_id_conflict": 409, "message_withdrawn": 409, "queue_full": 409, "question_changed": 409, "question_gone": 409, "chat_paused": 409,
    "too_large": 413, "unsupported_file": 415,
    "bad_request": 422, "bad_answer": 422, "empty_file": 422, "empty": 422, "bad_text": 422, "too_long": 422,
    "attachment_unknown": 422, "install_blocked": 422, "session_command_blocked": 422,
    "agent_unreachable": 503, "not_stored": 503, "stop_unknown": 503,
}


class Refused(Exception):
    """The command was not carried out; ``reason``: a key of :data:`REFUSALS`.
    ``more``: what the client gets beside it."""

    def __init__(self, reason: str, **more: Any) -> None:
        super().__init__(reason)
        self.status, self.reason, self.more = REFUSALS[reason], reason, more


@dataclass(frozen=True)
class Place:
    chat: Chat
    #: ``None`` only where the caller asked for it (``program=False``). For a
    #: chat with a place of its own: :func:`program_for`.
    agent: Any
    #: The chat's id when it is one of several in its place, ``None`` for the
    #: place's own chat: what the services below call ``chat_id``.
    further: str | None
    #: The chat's own place (ADR-121); ``None``: it runs in its agent's container.
    place_id: uuid.UUID | None = None
    #: ``True`` once nobody waits for the answer any more (the request's
    #: browser has gone): a wait for the place ends then.
    gone: Any = None

    @property
    def chat_kw(self) -> dict[str, str]:
        return {"chat_id": self.further} if self.further else {}


# ── a chat with a place of its own (ADR-121) ─────────────────────────────


def program_for(chat: Chat) -> SimpleNamespace:
    """The program of a chat with a place of its own, read from the chat row
    alone. The agent the chat was begun on is only where its harness and its
    runtime default came from (copied into the chat when it was made); a
    later step can drop that link for such a chat. ``id`` stays that
    agent's only for what is filed by agent (the files a message names, its
    pictures); ``slug`` is no agent's, so a path still built from it reaches
    no agent's container or folder."""
    return SimpleNamespace(
        id=chat.legacy_agent_id, name=None, slug=f"place:{chat.place_id}", harness=chat.harness,
        runtime_id=chat.runtime_id, model=chat.model, workspace_path=None, agent_runtime="cli-bridge",
        sealed=False, place_id=chat.place_id, place_chat_id=chat.id,
    )


def place_id_of(program: Any) -> uuid.UUID | None:
    """The place of a program, ``None`` for an agent."""
    return getattr(program, "place_id", None)


class _Hold:
    """One hold of one place. It ends with the block that took it, also for
    a task that copied the context inside the block and runs on after it."""

    __slots__ = ("place_id", "live")

    def __init__(self, place_id: uuid.UUID) -> None:
        self.place_id, self.live = place_id, True


#: The places whose lock this task holds while the place is ready.
_HELD: ContextVar[tuple[_Hold, ...]] = ContextVar("chat_place_held", default=())


@contextmanager
def _holding(place_id: uuid.UUID) -> Iterator[None]:
    """Only in :func:`reaching`, inside the manager's lock of the place with
    the outcome ``ready``."""
    hold = _Hold(place_id)
    token = _HELD.set((*_HELD.get(), hold))
    try:
        yield
    finally:
        hold.live = False
        _HELD.reset(token)


def _live_hold(place_id: uuid.UUID) -> _Hold | None:
    return next((h for h in _HELD.get() if h.live and h.place_id == place_id), None)


def place_transport(program: Any, chat_id: str | None = None) -> Any:
    """The one builder of a transport into a chat's place: its container from
    the chat's ``place_id`` only, the daemon's own session (the place's chat is
    its default session, which is also what ``places.daemon_state`` asks).
    Outside a held place: :class:`~app.services.acp_chat_transport.PlaceNotHeldError`,
    before anything is sent. The transport keeps its hold and refuses every
    call once that hold has ended."""
    from app.services import places
    from app.services.agent_chat_input import InputNotSupportedError

    place_id = place_id_of(program)
    if chat_id is not None and chat_id != str(program.place_chat_id):
        raise InputNotSupportedError()  # a place holds one chat
    hold = _live_hold(place_id)
    if hold is None:
        raise PlaceNotHeldError(f"place {place_id} is not held")
    return _HeldPlaceTransport(hold, container=f"{places.PREFIX}{place_id}")


class _HeldPlaceTransport(DockerCtlTransport):
    """A place's transport, good only while the hold it was built in lasts.
    Every ``docker exec`` is built in ``_request``, right before it runs."""

    def __init__(self, hold: _Hold, *, container: str) -> None:
        super().__init__("place", container=container)
        self._hold = hold

    def _request(self, op: str, payload: dict[str, Any] | None) -> tuple[list[str], bytes | None]:
        if not self._hold.live:
            raise PlaceNotHeldError(f"place {self._hold.place_id} is no longer held")
        return super()._request(op, payload)


@asynccontextmanager
async def reaching(place: Place, *, wake: bool, wait: bool = True) -> AsyncIterator[Any]:
    """Seam B (ADR-121 §2): the one way to the program of a chat's place.
    An agent's chat: ``None``, and nothing else happens. A chat's own place:
    the manager's ``Outcome`` with the place's lock held for the block; only
    with ``ready`` may the block reach the place (:func:`place_transport`).
    ``wake``: a send starts or unpauses it (``PlaceManager.holding``); else
    it is only looked at and never woken (``asleep``). The block is a hand
    over, never a whole answer: the turn keeps the place on by itself
    (the daemon says it is busy). ``wait=False``: ``refused``/``locked`` at
    once while another holds it; else ``deferred``/``lock_wait`` after
    ``places.REQUEST_WAIT_S``, or once ``place.gone`` says nobody waits for
    the answer. Never nested: a lock is held once."""
    if place.place_id is None:
        yield None
        return
    from app.services import places

    manager = places.manager()
    opened = (manager.holding if wake else manager.looking)(place.place_id, wait=wait, gone=place.gone)
    async with opened as outcome:
        if outcome.status != "ready":
            yield outcome
            return
        with _holding(place.place_id):
            yield outcome


def ready(outcome: Any) -> bool:
    """The program can be reached: an agent's, or a place that is held ready."""
    return outcome is None or outcome.status == "ready"


def waited_too_long(outcome: Any) -> bool:
    """Its lock was not had in time (or the request was given up): nothing
    is known about the place, and nothing was done."""
    return outcome is not None and outcome.status == "deferred" and outcome.reason == "lock_wait"


def refusal(outcome: Any) -> Refused:
    """A command that needs the program, and the place cannot give it now.
    Nothing was done, for certain."""
    status, reason = outcome.status, outcome.reason
    if status == "waiting" and not reason:
        return Refused("place_waiting", working=outcome.working)
    if status in ("waiting", "deferred"):  # for the disk: "none is free" would be wrong
        return Refused("place_deferred")
    if status == "failed":
        return Refused("place_failed", **({"why": reason} if reason else {}))
    if status == "disabled":
        return Refused("place_off")
    if status == "gone":
        return Refused("chat_gone")
    return Refused("agent_busy")  # locked: another holds it right now


def outcome_said(outcome: Any) -> dict[str, Any] | None:
    """What a send answers beside the delivery when the place was not ready."""
    if ready(outcome):
        return None
    return {"status": outcome.status, **({"reason": outcome.reason} if outcome.reason else {}),
            **({"working": outcome.working} if outcome.working is not None else {})}


#: How long the word of an agent's program about itself is good enough to show.
_SAID_FOR_S = 5.0
_said: dict[uuid.UUID, tuple[float, frozenset[str]]] = {}


async def confirms_ids(agent: Any) -> bool:
    """Does the program that runs *now* confirm a message by its id? An
    agent's image can be older than what its harness is declared to do.
    A chat's own place: its daemon, asked live while the place is held
    (there is no state file before its first start)."""
    if place_id_of(agent) is not None:
        said_now = await place_transport(agent).state()
        return isinstance(said_now, dict) and said_now.get("messageIds") is True
    return "messageIds" in await _says(agent)


async def _says(agent: Any) -> frozenset[str]:
    """What the program that runs now says it can."""
    from app.services import acp_chat_transport

    if agent is None or acp_chat_transport.headless_chat_kind(agent) is None:
        return frozenset()
    state = await asyncio.to_thread(acp_chat_transport.read_acp_chat_state, agent)
    return frozenset(w for w in ("messageIds", "opensNow") if isinstance(state, dict) and state.get(w) is True)


async def shows(session: AsyncSession, chat: Chat) -> frozenset[str]:
    """The same for the state document, which every open view asks for."""
    at, known = _said.get(chat.id, (float("-inf"), frozenset()))
    if time.monotonic() - at >= _SAID_FOR_S:
        known = await _says(await program_of(session, chat))
        _said[chat.id] = (time.monotonic(), known)
    return known


async def may_command(session: AsyncSession, user: Any, chat: Chat) -> bool:
    """Whether a view offers this user to send here. The commands themselves
    decide on their own (:func:`place_of`, and the role in front of them)."""
    return (user is not None and has_role(user, Role.ADMIN) and chat.archived_at is None
            and await program_of(session, chat) is not None)


async def program_of(session: AsyncSession, chat: Chat) -> Any:
    """What runs ``chat``: its agent's row, the stand-in of its place, or ``None``."""
    if chat.place_id is not None:
        return program_for(chat)
    from app.models.agent import Agent

    return await session.get(Agent, chat.legacy_agent_id) if chat.legacy_agent_id else None


async def place_of(
    session: AsyncSession, user: Any, chat_id: uuid.UUID, *, program: bool = True,
) -> Place:
    """The place of a chat that ``user`` may see and act on (the read path's
    own check), or :class:`Refused`. ``program=False``: also when no program
    can run it any more (``agent`` is ``None`` then): what MC itself has can
    still be given back."""
    from app.services import acp_chat_chats

    chat = await chat_record.get_chat(session, user, chat_id)
    if chat is None:
        raise Refused("chat_gone")
    if chat.archived_at is not None:
        raise Refused("chat_archived")
    if chat.place_id is not None:
        return Place(chat, program_for(chat), None, chat.place_id)
    agent = await program_of(session, chat)
    if agent is None:
        if not program:
            return Place(chat, None, None)
        raise Refused("unsupported")
    try:
        further = await acp_chat_chats.resolve_chat(session, user, agent, chat.id)
    except acp_chat_chats.ChatHarnessUnsupportedError as exc:
        if not program:
            return Place(chat, None, None)
        raise Refused("unsupported") from exc
    except (acp_chat_chats.ChatNotFoundError, acp_chat_chats.ChatRecordDisabledError) as exc:
        raise Refused("chat_gone") from exc  # it changed since the look above
    return Place(chat, agent, further)


#: The ``place`` of a chat that will get one: nothing of it exists yet.
NEW_PLACE = {"state": "new", "waiting": 0, "full": None, "working": None, "disk": None, "github": False,
             "renewedAt": None, "installing": None}


async def place_view(session: AsyncSession, chat: Chat) -> dict[str, Any] | None:
    """What the chat's view shows of its own place (``state.place``), from
    MC's rows and notes only: never its daemon, never Docker. None for a
    chat without one."""
    from sqlmodel import func, select

    from app.models.chat_place import ChatPlace
    from app.services import chat_messages, place_disk, places

    if chat.place_id is None:
        return None
    row = await session.get(ChatPlace, chat.place_id)
    manager = places.manager()
    if row is None:
        return {**NEW_PLACE, "state": "gone"}
    if not manager._enabled():
        state = "disabled"
    elif row.state == "off" and row.image is None:
        state = "new"  # made with the chat, never started
    else:
        state = row.state
    waiting = await chat_messages.waiting_count(session, chat.id)
    full = working = disk = None
    if waiting and state in ("new", "off", "failed"):  # it needs a free slot to start
        working = (await session.exec(select(func.count()).select_from(ChatPlace).where(
            ChatPlace.state.in_(places.HOLDS)))).one()
        full = working >= places.PLACE_LIMIT
        problem = await manager.disk_problem()
        disk = None if problem is None else "unknown" if problem == place_disk.UNKNOWN else "low"
    since = await manager.installs.since(row.id) if row.state == "on" else None
    return {
        "state": state, "waiting": waiting, "full": full, "working": working, "disk": disk, "github": row.github,
        "renewedAt": _iso(row.renewed_at), "installing": {"since": since} if since else None,
    }


def _iso(at: Any) -> str | None:
    from datetime import timezone

    if at is None:
        return None
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).isoformat()
