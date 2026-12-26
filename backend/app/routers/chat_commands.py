"""What a client may ask of a chat (ADR-117 §8, ``docs/specs/chat-commands.md``).

Every route names a chat, never an agent. Two rules hold for every answer: it
says that a command was taken, not what became of it (that comes as an entry
or in the state document); and below 500 it is certain. A server that cannot
tell whether something was done says 503.

The routes by agent (``routers/agent_chat.py``) stay beside these until the
old view goes (ADR-117 §10). Both call the same services; the codes differ,
because this contract has its own.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.auth import Role, require_role
from app.database import get_session, release_session
from app.routers.chat_files import MAX_LIMIT, chat_folders, list_files
from app.services import agent_chat_input as chat_input
from app.services import chat_attachment_shelf, chat_messages, chat_record, chat_stops
from app.services.acp_chat_transport import AcpChatUnreachableError, headless_chat_kind, transport_for
from app.services.chat_core import home, read
from app.services.chat_place import Place, Refused, place_of, reaching, ready, refusal, waited_too_long
from app.services.chat_reset_audit import CHAT_SESSION_RESET_EVENT, actor_label, actor_of
from app.services.claude_chat_runner import MAX_WARM_CHATS, ClaudeChatRunnerError
from app.services.reference_cleanup import CHAT_DRAFT
from app.services.reference_ingest import (
    ReferenceIngestError,
    ReferenceOwnerGoneError,
    ReferenceTooLargeError,
    store_reference,
)

logger = logging.getLogger(__name__)

_QUESTION = re.compile(rf"req:({chat_input.REQUEST_ID})")
_MAX_ANSWER_BYTES = 32 * 1024


def _no(reason: str, **more: Any) -> HTTPException:
    refused = Refused(reason, **more)
    return HTTPException(refused.status, detail={"reason": refused.reason, **refused.more})


class _CodedRoute(APIRoute):
    """A request of the wrong shape gets a code too, not the framework's own
    422, which no client can read."""

    def get_route_handler(self) -> Callable:
        handle = super().get_route_handler()

        async def coded(request: Request) -> Response:
            try:
                return await handle(request)
            except RequestValidationError as exc:
                logger.info("chat command of the wrong shape: %s", [e.get("loc") for e in exc.errors()])
                raise _no("bad_request") from exc

        return coded


router = APIRouter(prefix="/api/v1/chat-record/chats/{chat_id}", tags=["chat-record"], route_class=_CodedRoute)


@asynccontextmanager
async def _said_as_a_code(place: Place | None = None) -> AsyncIterator[None]:
    """Every "no" of the services below in the words of the contract."""
    try:
        yield
    except Refused as exc:
        raise _no(exc.reason, **exc.more) from exc
    except (chat_input.AgentBusyError, chat_input.QuestionOpenError) as exc:
        raise _no("agent_busy") from exc
    except chat_input.AgentStartingError as exc:
        raise _no("agent_busy") from exc
    except chat_input.InstallCommandBlockedError as exc:
        raise _no("install_blocked") from exc
    except chat_input.SessionCommandBlockedError as exc:
        raise _no("session_command_blocked") from exc
    except chat_input.ChatPausedError as exc:
        raise _no("chat_paused") from exc
    except chat_input.InputNotSupportedError as exc:
        raise _no("unsupported") from exc
    except chat_input.ElicitationNotPendingError as exc:
        raise _no("conflict") from exc
    except chat_input.AcpChatRefusedError as exc:
        if chat_messages.not_open(exc):
            raise _no("agent_unreachable") from exc
        if exc.code == "chats_busy" and place is not None:
            raise _no("chats_busy", **await chat_messages.who_is_busy(place, exc.answer)) from exc
        logger.info("chat command refused by the agent: %s", exc.code)
        raise _no("agent_refused") from exc
    except (AcpChatUnreachableError, chat_input.BossDeliveryError, ClaudeChatRunnerError) as exc:
        if isinstance(exc, ClaudeChatRunnerError) and exc.code == "chats_busy":
            raise _no("chats_busy", limit=MAX_WARM_CHATS, chats=[]) from exc  # before anything was typed
        # It may have arrived: nobody can say "nothing was done".
        logger.warning("chat command: no answer from the agent: %s", str(exc)[:300])
        raise _no("agent_unreachable") from exc


def _given_up(request: Request) -> Callable[[], Any]:
    """Whether the request's browser has gone, for a wait for the place
    (``place_locks``). It listens on the request's own channel from the first
    question on; ``request.is_disconnected`` cannot tell behind MC's
    middleware (it asks under a cancelled scope, and that ends at the
    middleware's first await). The body is read before any dependency, and
    once the answer is out the channel says ``http.disconnect``, so the
    listener ends with the request."""
    listening: asyncio.Future | None = None

    async def listen() -> None:
        try:
            while (await request.receive()).get("type") != "http.disconnect":
                pass
        except Exception:  # noqa: BLE001 — a channel that breaks is gone too
            pass

    async def gone() -> bool:
        nonlocal listening
        if listening is None:
            listening = asyncio.ensure_future(listen())
        return listening.done()

    return gone


async def acting_on(
    chat_id: uuid.UUID,
    request: Request,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> Place:
    """Who may: admins, and only on a chat they may see. The request's
    connection goes back to the pool at once: a command can wait for its
    place's lock or for a place that starts, and none is held meanwhile (the
    services take their own, for a moment each)."""
    if not chat_record.enabled():
        raise _no("chat_record_disabled")
    async with _said_as_a_code():
        place = await place_of(session, current_user, chat_id)
    await release_session(session, route=request.url.path)
    return replace(place, gone=_given_up(request))


async def holding_the_words(
    chat_id: uuid.UUID,
    request: Request,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> Place:
    """The same, also when no program can run the chat any more: MC gives back
    what it has."""
    if not chat_record.enabled():
        raise _no("chat_record_disabled")
    async with _said_as_a_code():
        place = await place_of(session, current_user, chat_id, program=False)
    await release_session(session, route=request.url.path)
    return replace(place, gone=_given_up(request))


class MessageBody(BaseModel):
    messageId: uuid.UUID
    text: str = ""
    attachments: list[uuid.UUID] = Field(default_factory=list, max_length=200)


@router.post("/messages")
async def send_message(
    body: MessageBody, request: Request, response: Response, place: Place = Depends(acting_on),
    current_user=Depends(require_role(Role.ADMIN)), session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Sends a message. MC has it on disk before anything leaves
    (``services/chat_messages.py``), and the same id again never makes a
    second one. ``/new`` and ``/clear`` answer 201 with the new chat."""
    message_id = str(body.messageId)
    async with _said_as_a_code(place):
        try:
            sent = await chat_messages.send(place, current_user, message_id, body.text, body.attachments)
        except SQLAlchemyError as exc:
            # The commit may have gone through; nothing was sent.
            logger.exception("message %s not stored", message_id)
            raise _no("not_stored") from exc
    if sent.new_chat is None:
        return {"messageId": message_id, "duplicate": sent.duplicate, "delivery": sent.delivery, **_place_of(sent)}
    response.status_code = 201
    if not sent.duplicate:
        await _record_new_chat(session, place, sent, actor_of(current_user, request))
    return {"messageId": message_id, "duplicate": sent.duplicate, "newChat": sent.new_chat}


def _place_of(sent: chat_messages.Sent) -> dict[str, Any]:
    """A chat's own place that was not ready: what it is doing (ADR-121).
    The message is stored all the same."""
    return {"place": sent.place} if sent.place is not None else {}


async def _record_new_chat(session: AsyncSession, place: Place, sent: chat_messages.Sent, who: dict[str, Any]) -> None:
    """On record like every ``/new``: who, and what became of it."""
    from app.services.activity import emit_event

    detail = {**who, "command": sent.command, "outcome": "new_chat", "new_chat_id": sent.new_chat["id"],
              "chat_id": str(place.chat.id)}
    try:
        await emit_event(session, CHAT_SESSION_RESET_EVENT,
                         f"{sent.command} by {actor_label(detail)} opened a new chat — the conversation it was "
                         "typed in stays as it is", agent_id=place.agent.id, detail=detail)
    except Exception:  # noqa: BLE001 — it has happened already
        logger.warning("a new chat is not on record", exc_info=True)


@router.post("/messages/{message_id}/again")
async def send_again(message_id: uuid.UUID, place: Place = Depends(acting_on)) -> dict[str, Any]:
    """Once more, with the words and files MC has: for a message that was
    lost or whose turn broke off. ``duplicate``: it is on its way or done."""
    async with _said_as_a_code(place):
        sent = await chat_messages.again(place, str(message_id))
    return {"messageId": str(message_id), "duplicate": sent.duplicate, "delivery": sent.delivery, **_place_of(sent)}


@router.get("/messages/{message_id}")
async def get_message(message_id: uuid.UUID, place: Place = Depends(acting_on)) -> dict[str, Any]:
    """What became of a message. 404 ``message_unknown``: it was never
    accepted, for certain."""
    async with _said_as_a_code(place):
        return {"messageId": str(message_id), "delivery": await chat_messages.look_up(place, str(message_id))}


@router.delete("/messages/{message_id}")
async def take_message_back(message_id: uuid.UUID, place: Place = Depends(holding_the_words)) -> dict[str, Any]:
    """Takes back a message the agent does not have, for good, and gives the
    whole text back, as often as it is asked. 409 ``already_running``."""
    async with _said_as_a_code(place):
        return await chat_messages.take_back(place, str(message_id))


@router.post("/messages/{message_id}/dismiss")
async def dismiss_message(message_id: uuid.UUID, place: Place = Depends(holding_the_words)) -> dict[str, Any]:
    """The operator has seen that nobody knows what became of this message
    (``outcome_unknown``): it leaves the queue. Repeatable."""
    async with _said_as_a_code(place):
        await chat_messages.dismiss(place, str(message_id))
    return {}


#: So many ids of each list count; far fewer can wait.
_NAMED = 200
#: What the agent's program takes as an id, and calls one that came without.
_MESSAGE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _ids(listed: list[Any]) -> list[str]:
    """The entries that can be the name of a message. The others are left out:
    a Stop always stops, whatever stands beside it."""
    found = []
    for one in listed[:_NAMED]:
        if isinstance(one, str):
            try:
                found.append(str(uuid.UUID(one)))
            except ValueError:
                if _MESSAGE_ID.fullmatch(one):
                    found.append(one)
    return found


class CancelBody(BaseModel):
    #: Read by :func:`_ids`, not refused here.
    takeBack: bool | list[Any] = False
    others: list[Any] | None = None
    stopId: uuid.UUID | None = None
    turn: str | None = Field(default=None, min_length=1, max_length=80)

    @model_validator(mode="after")
    def _others_beside_mine(self) -> CancelBody:
        if self.others is not None and not isinstance(self.takeBack, list):
            raise ValueError("others counts only beside a list in takeBack")
        return self


@router.post("/cancel", status_code=202)
async def cancel(
    response: Response, body: CancelBody | None = None, place: Place = Depends(acting_on),
) -> dict[str, Any]:
    """Ends everything of the chat that works, helpers after the reply
    included. 202: the stop is under way; that it is over says the state's
    ``lastStop``. 409 ``nothing_running``. ``takeBack``: in the same step the
    waiting messages are taken back, and ``withdrawn`` has their texts; ``kept`` names
    those that could not be taken back and still wait. As a list of ids: only
    these come back, and ``lost`` names the others, which can be sent again.
    ``others``, beside such a list: the ids of the others that waited when Stop
    was pressed. Only these are lost, and what is in neither list was written
    later and runs. An entry nobody can read is left out and counted in
    ``ignored``: the stop is carried out all the same.
    ``turn``: only while that turn runs, else 409 ``turn_over`` and nothing is
    touched; with a list in ``takeBack`` the lists count all the same, and the
    answer is 200 with ``stopped: false`` and ``reason``. ``stopId``: carried
    out once; the same id again gets the first answer, or 503
    ``stop_unknown`` when nobody has it."""
    body = body or CancelBody()
    # A repeat waits for the first one: no connection is held meanwhile
    # (``acting_on`` gave it back).
    if body.stopId is None:
        said = await _stop(place, body)
    else:
        async with _said_as_a_code(place):
            said = await chat_stops.once(place.chat.id, body.stopId, lambda: _stop(place, body))
    if said.get("stopped") is False:
        response.status_code = 200  # nothing is under way
    return said


async def _stop(place: Place, body: CancelBody) -> dict[str, Any]:
    take_back = _ids(body.takeBack) if isinstance(body.takeBack, list) else body.takeBack
    others = None if body.others is None else _ids(body.others)
    ignored = sum(len(sent) - len(read_) for sent, read_ in ((body.takeBack, take_back), (body.others, others)) if isinstance(sent, list))
    async with _said_as_a_code(place):
        if headless_chat_kind(place.agent) is None:
            if body.turn is not None:
                raise Refused("unsupported")  # nobody can say which turn runs
            await chat_input.send_keys(place.agent, ["Escape"], **place.chat_kw)
            return {"withdrawn": [], "kept": []}
        # A Stop never starts a place; it waits only for a hand over, never
        # for an answer (the hold of a send ends when the daemon has it).
        async with reaching(place, wake=False) as outcome:
            if not ready(outcome):
                if outcome.status != "asleep":
                    raise refusal(outcome)
                said = await chat_messages.stop_asleep(place, take_back, body.turn, others)
                return {**said, **({"ignored": ignored} if ignored else {})}
            return await _stop_running(place, body, take_back, others, ignored)


async def _stop_running(place: Place, body: CancelBody, take_back: bool | list[str], others: list[str] | None,
                        ignored: int) -> dict[str, Any]:
    transport = transport_for(place.agent, **place.chat_kw)
    async with database.async_session_maker() as session:
        state = await read.state_of(session, place.chat)
        back = take_back is not False and await chat_messages.anything_waits(session, place.chat.id)
    if state["canStop"] == "no" and body.turn is None:
        # The document is a moment behind: a message sent just now may
        # have begun a turn it does not know yet. The daemon knows.
        now = await transport.state()
        if not (now.get("busy") or now.get("queue") or now.get("opening") or back):
            raise Refused("nothing_running")
    if take_back is not False or body.turn is not None:
        withdrawn, kept, lost, not_stopped = await chat_messages.stop_and_take_back(
            place, take_back, body.turn, others)
        return {**({"stopped": False, "reason": not_stopped} if not_stopped else {}),
                "withdrawn": withdrawn, "kept": kept, **({"lost": lost} if isinstance(take_back, list) else {}),
                **({"ignored": ignored} if ignored else {})}
    await transport.cancel()
    return {"withdrawn": [], "kept": []}


@router.post("/open", status_code=202)
async def open_now(place: Place = Depends(acting_on)) -> dict[str, Any]:
    """The program of this chat does not start, and it is tried again after a
    pause (``state.notOpen.nextTry``): the next try comes now. How it went
    says the state. 409 ``nothing_to_open``: no try is waited for."""
    async with _said_as_a_code(place), reaching(place, wake=False) as outcome:
        if waited_too_long(outcome):
            raise refusal(outcome)
        if not ready(outcome):
            raise Refused("nothing_to_open")  # its program does not run: no try is waited for
        try:
            await chat_input.open_now(place.agent, **place.chat_kw)
        except chat_input.AcpChatRefusedError as exc:
            if exc.code == "nothing_to_open":
                raise Refused("nothing_to_open") from exc
            raise
    return {}


class AnswerBody(BaseModel):
    action: Literal["accept", "decline", "cancel"]
    content: dict[str, Any] | None = None
    question: str | None = Field(default=None, max_length=64)


@router.post("/requests/{key:path}/answer")
async def answer(key: str, body: AnswerBody, place: Place = Depends(acting_on)) -> dict[str, Any]:
    """Answers a request by the key of its entry. 409 ``conflict``: it is not
    open any more. 422 ``bad_answer``: it does not fit the question.
    ``question``: the ``fingerprint`` of the entry as the operator saw it; 409
    ``question_changed`` when another question or other choices stand there.
    A permission is answered the same way: ``accept`` with the ``id`` of one
    of its choices in ``content.choice``, or ``decline``. ``accept`` only
    with ``question``: nobody allows what he may not have seen."""
    question = _QUESTION.fullmatch(key)
    if question is None:
        raise _no("conflict")  # no such request is open
    if body.content is not None and len(json.dumps(body.content, ensure_ascii=False).encode()) > _MAX_ANSWER_BYTES:
        raise _no("bad_answer")
    async with _said_as_a_code(place), reaching(place, wake=False) as outcome:
        if waited_too_long(outcome):
            raise refusal(outcome)
        if not ready(outcome):
            raise Refused("conflict")  # its program does not run: no request is open
        try:
            await chat_input.answer_elicitation(
                place.agent, question.group(1), body.action, body.content, seen=body.question, **place.chat_kw)
        except ValueError as exc:
            raise Refused("bad_answer") from exc
    return {}


class ModeBody(BaseModel):
    mode: str = Field(min_length=1, max_length=64)


@router.post("/mode")
async def set_mode(body: ModeBody, place: Place = Depends(acting_on)) -> dict[str, Any]:
    """Switches to one of ``state.mode.options``. 409 ``agent_busy`` while a
    turn runs or a question is open, ``unsupported`` for a mode this chat
    does not offer."""
    async with _said_as_a_code(place), reaching(place, wake=True) as outcome:
        if not ready(outcome):
            raise refusal(outcome)
        try:
            await chat_input.set_mode(place.agent, body.mode, **place.chat_kw)
        except ValueError as exc:
            raise Refused("unsupported") from exc
    return {}


@router.get("/files")
async def get_files(
    q: str = Query("", max_length=200),
    limit: int = Query(50, ge=1, le=MAX_LIMIT),
    place: Place = Depends(acting_on),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Files of THIS chat's working folder matching ``q``: ``{"root",
    "files": [{"path", "name"}], "truncated"}``. 404 ``no_workspace`` when
    the chat has no readable folder. Read-only."""
    folders = await chat_folders(place.chat, place.agent, session)
    result = await asyncio.to_thread(list_files, folders, q, limit)
    if result is None:
        raise _no("no_workspace")
    return result


class EffortBody(BaseModel):
    level: str = Field(min_length=1, max_length=64)


@router.post("/effort")
async def set_effort(body: EffortBody, place: Place = Depends(acting_on)) -> dict[str, Any]:
    """Sets the thinking level of this chat to one of the levels its program
    offers (``state.options``, the row of category ``thought_level``). It
    counts from the next answer on: a turn that runs is not touched, and the
    program may take another level than the one asked for, so the switch
    follows ``state.effort.confirmed``, never this answer. 409 ``unsupported``
    for a level this chat does not offer, or when it offers none,
    ``agent_refused`` when the program says no, ``chat_paused``."""
    if home.paused(place.chat):
        raise _no("chat_paused")
    async with _said_as_a_code(place):
        if chat_input.headless_chat_kind(place.agent) is None:
            raise Refused("unsupported")  # else it would be typed into a terminal
    async with _said_as_a_code(place), reaching(place, wake=True) as outcome:
        if not ready(outcome):
            raise refusal(outcome)
        try:
            await chat_input.set_effort(place.agent, body.level, **place.chat_kw)
        except ValueError as exc:
            raise Refused("unsupported") from exc
        except chat_input.EffortSwitchRejectedError as exc:
            raise Refused("agent_refused") from exc
    return {}


#: Commands the chat's field handles itself: not offered as plain slash commands.
_NOT_OURS = frozenset({"new", "clear", "context"})
#: What a command name may be: the word after the `/` that the field takes.
_COMMAND_NAME = re.compile(r"[A-Za-z0-9_:-]{1,64}")
#: So many commands count; a longer list is cut.
_MAX_COMMANDS = 300
#: The longest description that is shown; the rest is cut.
_MAX_COMMAND_DESCRIPTION = 200


def _commands_of(reported: object) -> list[dict[str, str | None]]:
    """The usable rows of ``slash_command_capabilities``: nothing that the
    field handles itself, no name twice (in any case), and limits that keep a
    row readable."""
    rows = reported.get("slashCommands") if isinstance(reported, dict) else None
    commands: list[dict[str, str | None]] = []
    seen: set[str] = set()
    for row in rows if isinstance(rows, list) else []:
        if len(commands) >= _MAX_COMMANDS:
            break
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            continue
        name = row["name"].strip().lstrip("/").strip()
        key = name.lower()
        if not _COMMAND_NAME.fullmatch(name) or key in _NOT_OURS or key in seen:
            continue
        seen.add(key)
        description = row.get("description")
        words = description.strip()[:_MAX_COMMAND_DESCRIPTION] if isinstance(description, str) else ""
        commands.append({"name": name, "description": words or None})
    return commands


@router.get("/commands")
async def get_commands(place: Place = Depends(acting_on)) -> dict[str, Any]:
    """The slash commands of THIS chat's program: ``{"commands": [{"name",
    "description"}]}``, the name without its slash. ``new``, ``clear`` and
    ``context`` are MC's own and left out; no name comes twice. Read-only."""
    return {"commands": _commands_of(await chat_input.slash_command_capabilities(place.agent))}


@router.post("/attachments", status_code=201)
async def attach(
    file: UploadFile = File(...),
    place: Place = Depends(acting_on),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Puts a file where the chat's agent can read it. The message names the
    ``id``; no path leaves the server. 413 ``too_large``, 415
    ``unsupported_file``, 422 ``empty_file``."""
    return await store_attachment(place, file, session)


def _a_picture(contents: bytes, declared: str | None) -> bool:
    from app.services.chat_media import sniff_mime

    return (declared or "").lower().startswith("image/") or sniff_mime(contents) is not None


async def store_attachment(
    place: Place, file: UploadFile, session: AsyncSession, *, no_pictures: bool = False,
) -> dict[str, Any]:
    """The upload of :func:`attach`, also for a chat that is not made yet: the
    file belongs to the agent, not to a chat. ``no_pictures``: a chat that is
    not made yet will get a place."""
    if not chat_input.can_receive_input(place.agent):
        raise _no("unsupported")
    if chat_attachment_shelf.shelf_of(place.agent) is None:
        raise _no("attachments_unsupported")  # said now, not only when the message is sent
    contents = await file.read()
    if not contents:
        raise _no("empty_file")
    if (place.place_id is not None or no_pictures) and _a_picture(contents, file.content_type):
        raise _no("images_unsupported")  # before it is stored: a place's way out takes no picture yet
    try:
        ref = await store_reference(
            session, contents=contents, filename=file.filename or "", mime=file.content_type,
            # A chat with a place of its own files them by the place (ADR-121).
            **({"place_id": place.place_id} if place.place_id is not None else {"agent_id": place.agent.id}),
            uploaded_by=CHAT_DRAFT, allowed_mimes=None, max_files=None,
        )
    except ReferenceOwnerGoneError as exc:
        raise _no("chat_gone") from exc  # its place went while the file came: nothing was written
    except ReferenceTooLargeError as exc:
        raise _no("too_large") from exc
    except ReferenceIngestError as exc:
        raise _no("unsupported_file") from exc
    return {"id": str(ref.id), "name": ref.original_name, "size": ref.size, "mime": ref.mime}
