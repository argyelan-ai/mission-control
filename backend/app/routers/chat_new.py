"""What a new chat can ask before it exists (ADR-117, "New chat").

The empty chat view shows the same field as an open chat: model, effort, plan,
"/" and "@", attachments. Nothing is made on the server for that: these routes
name the AGENT the first message will go to and answer from what the agent has
(its settings, its commands, its folder). The chat is made with the first
message, through the chat's own routes (``chat_commands``).

Same codes as the chat's routes. Admins only, and only an agent whose chats the
chat core can hold.

While places are on (ADR-121), the chat the first message makes can get a place
of its own (``places.no_place_for``). Such a chat does not run in the agent's
program, so these routes answer as for the chat it becomes before its place has
started: no commands are reported yet, there is no folder to list, it takes no
picture, and it begins with the harness's own settings, not with those of the
agent's last new chat. Its program is the same image without the agent's own
skills and MCP servers: what the agent's program reports would promise those.
The upload is still filed by the agent; the first message hands it to the place
(``chat_messages._take_over_drafts``).
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Any

from fastapi import APIRouter, Depends, File, Query, UploadFile
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role, require_role
from app.config import settings
from app.database import get_session
from app.routers.chat_commands import (
    MAX_LIMIT, _CodedRoute, _commands_of, _no, _said_as_a_code, chat_folders, list_files, store_attachment,
)
from app.services import agent_chat_input as chat_input
from app.services import chat_record
from app.services.chat_core import read
from app.services.chat_place import Place

router = APIRouter(prefix="/api/v1/chat-record/new-chat/{agent_id}", tags=["chat-record"], route_class=_CodedRoute)


async def beginning(
    agent_id: uuid.UUID,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> Place:
    """The place a first message would go to: the agent and a chat that is not
    made. ``unsupported`` for an agent whose chats the core cannot hold."""
    from app.models.agent import Agent

    if not chat_record.enabled():
        raise _no("chat_record_disabled")
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise _no("chat_gone")
    if settings.chat_core_mode != "on" or not agent.can_start_core_chat:
        raise _no("unsupported")
    return Place(read.chat_to_be(agent), agent, None)


async def gets_a_place(session: AsyncSession, agent: Any) -> bool:
    """Whether the chat the first message makes gets a place of its own: the
    same question the create asks (``chat_record.create_chat_route``)."""
    if not (settings.places_per_chat and settings.chat_core_mode == "on"):
        return False
    from app.services.places import no_place_for

    return await no_place_for(session, agent) is None


@router.get("/state")
async def get_state(
    place: Place = Depends(beginning),
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """The state document of the chat to be: what it begins with
    (``settingsFrom: "agent"``) and what its harness can do."""
    return await read.state_of_new(session, place.agent, current_user, place=await gets_a_place(session, place.agent))


@router.get("/commands")
async def get_commands(
    place: Place = Depends(beginning),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """The slash commands of the agent's program, as for an open chat. None
    for a chat that gets a place: its program has reported none yet."""
    if await gets_a_place(session, place.agent):
        return {"commands": []}
    async with _said_as_a_code(place):
        return {"commands": _commands_of(await chat_input.slash_command_capabilities(place.agent))}


@router.get("/files")
async def get_files(
    q: str = Query("", max_length=200),
    limit: int = Query(50, ge=1, le=MAX_LIMIT),
    place: Place = Depends(beginning),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Files of the folder a new chat begins in (the agent's workspace).
    ``no_workspace`` for a chat that gets a place, as that chat answers."""
    if await gets_a_place(session, place.agent):
        raise _no("no_workspace")
    folders = await chat_folders(place.chat, place.agent, session)
    result = await asyncio.to_thread(list_files, folders, q, limit)
    if result is None:
        raise _no("no_workspace")
    return result


@router.post("/attachments", status_code=201)
async def attach(
    file: UploadFile = File(...),
    place: Place = Depends(beginning),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """The file belongs to the agent; the first message names its ``id``. A
    picture is refused now when the chat will get a place."""
    no_pictures = await gets_a_place(session, place.agent)
    async with _said_as_a_code(place):
        return await store_attachment(place, file, session, no_pictures=no_pictures)
