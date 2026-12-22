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

import json
import logging
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role, require_role
from app.database import get_session
from app.services import agent_chat_input as chat_input
from app.services import chat_record
from app.services.acp_chat_transport import AcpChatUnreachableError, headless_chat_kind, transport_for
from app.services.chat_core import read
from app.services.chat_place import Place, Refused, place_of
from app.services.claude_chat_runner import ClaudeChatRunnerError
from app.services.reference_ingest import ReferenceIngestError, ReferenceTooLargeError, store_reference

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/chat-record/chats/{chat_id}", tags=["chat-record"])

_QUESTION = re.compile(r"req:(el-[0-9a-f]{12})")
_PERMISSION = "req:perm:"
_MAX_ANSWER_BYTES = 32 * 1024


@asynccontextmanager
async def _said_as_a_code() -> AsyncIterator[None]:
    """Every "no" of the services below in the words of the contract."""
    try:
        yield
    except Refused as exc:
        raise HTTPException(exc.status, detail={"reason": exc.reason}) from exc
    except (chat_input.AgentBusyError, chat_input.QuestionOpenError) as exc:
        raise HTTPException(409, detail={"reason": "agent_busy"}) from exc
    except chat_input.InputNotSupportedError as exc:
        raise HTTPException(409, detail={"reason": "unsupported"}) from exc
    except chat_input.ElicitationNotPendingError as exc:
        raise HTTPException(409, detail={"reason": "conflict"}) from exc
    except chat_input.AcpChatRefusedError as exc:
        logger.info("chat command refused by the agent: %s", exc.code)
        raise HTTPException(409, detail={"reason": "agent_refused"}) from exc
    except (AcpChatUnreachableError, chat_input.BossDeliveryError, ClaudeChatRunnerError) as exc:
        # It may have arrived: nobody can say "nothing was done".
        logger.warning("chat command: no answer from the agent: %s", str(exc)[:300])
        raise HTTPException(503, detail={"reason": "agent_unreachable"}) from exc


async def acting_on(
    chat_id: uuid.UUID,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> Place:
    """Who may: admins, and only on a chat they may see."""
    if not chat_record.enabled():
        raise HTTPException(404, detail={"reason": "chat_record_disabled"})
    async with _said_as_a_code():
        return await place_of(session, current_user, chat_id)


@router.post("/cancel", status_code=202)
async def cancel(place: Place = Depends(acting_on), session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    """Ends everything of the chat that works, helpers after the reply
    included. 202: the stop is under way; that it is over says the state's
    ``lastStop``. 409 ``nothing_running``. Waiting messages stay."""
    async with _said_as_a_code():
        if headless_chat_kind(place.agent) is None:
            await chat_input.send_keys(place.agent, ["Escape"], **place.chat_kw)
            return {}
        transport = transport_for(place.agent, **place.chat_kw)
        state = await read.state_of(session, place.chat)
        if state is not None and state["canStop"] == "no":
            # The document is a moment behind: a message sent just now may
            # have begun a turn it does not know yet. The daemon knows.
            now = await transport.state()
            if not (now.get("busy") or now.get("queue") or now.get("opening")):
                raise Refused(409, "nothing_running")
        await transport.cancel()
    return {}


class AnswerBody(BaseModel):
    action: Literal["accept", "decline", "cancel"]
    content: dict[str, Any] | None = None


@router.post("/requests/{key}/answer")
async def answer(key: str, body: AnswerBody, place: Place = Depends(acting_on)) -> dict[str, Any]:
    """Answers a request by the key of its entry. 409 ``conflict``: it is not
    open any more. 422 ``bad_answer``: it does not fit the question.
    Permissions cannot be answered yet (409 ``unsupported``)."""
    if key.startswith(_PERMISSION):
        raise HTTPException(409, detail={"reason": "unsupported"})
    question = _QUESTION.fullmatch(key)
    if question is None:
        raise HTTPException(409, detail={"reason": "conflict"})  # no such request is open
    if body.content is not None and len(json.dumps(body.content, ensure_ascii=False).encode()) > _MAX_ANSWER_BYTES:
        raise HTTPException(422, detail={"reason": "bad_answer"})
    async with _said_as_a_code():
        try:
            await chat_input.answer_elicitation(
                place.agent, question.group(1), body.action, body.content, **place.chat_kw)
        except ValueError as exc:
            raise Refused(422, "bad_answer") from exc
    return {}


class ModeBody(BaseModel):
    mode: str = Field(min_length=1, max_length=64)


@router.post("/mode")
async def set_mode(body: ModeBody, place: Place = Depends(acting_on)) -> dict[str, Any]:
    """Switches to one of ``state.mode.options``. 409 ``agent_busy`` while a
    turn runs or a question is open, ``unsupported`` for a mode this chat
    does not offer."""
    async with _said_as_a_code():
        try:
            await chat_input.set_mode(place.agent, body.mode, **place.chat_kw)
        except ValueError as exc:
            raise Refused(409, "unsupported") from exc
    return {}


@router.post("/attachments", status_code=201)
async def attach(
    file: UploadFile = File(...),
    place: Place = Depends(acting_on),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Puts a file where the chat's agent can read it. The message names the
    ``id``; no path leaves the server. 413 ``too_large``, 415
    ``unsupported``, 422 ``empty_file``."""
    if not chat_input.can_receive_input(place.agent):
        raise HTTPException(409, detail={"reason": "unsupported"})
    contents = await file.read()
    if not contents:
        raise HTTPException(422, detail={"reason": "empty_file"})
    try:
        ref = await store_reference(
            session, contents=contents, filename=file.filename or "", mime=file.content_type,
            agent_id=place.agent.id, uploaded_by="chat", allowed_mimes=None, max_files=None,
        )
    except ReferenceTooLargeError as exc:
        raise HTTPException(413, detail={"reason": "too_large"}) from exc
    except ReferenceIngestError as exc:
        raise HTTPException(415, detail={"reason": "unsupported"}) from exc
    return {"id": str(ref.id), "name": ref.original_name, "size": ref.size, "mime": ref.mime}
