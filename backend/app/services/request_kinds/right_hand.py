"""The three kinds of the right-hand build (ADR-110 §8, PR 3b).

| Kind | What MC does after the tap | Required role (= the human twin route) |
|---|---|---|
| ``chat_send`` | sends the shown text into an existing chat through the chat's own input path, origin "request" | admin (``POST /agents/{id}/chat/input``) |
| ``chat_new`` | opens a new chat with a place and sends the shown text | admin (``POST /chat-record/chats``) |
| ``host_wake`` | wakes a registered machine | operator (``POST /hosts/{id}/wake``) |

Text of ``chat_send`` / ``chat_new``: at most 800 characters, must not start
with ``/`` or ``!`` (422). The target is named by an id; the card's
description is the kind's label plus a name the server reads from that id
(a place's name, a machine's slug) — never a string from the request and
never a chat title.

Their execution never reports free text into an event: a failure is one of
the fixed codes below, stored on the row (``failure_reason``) for the card.
"""
from __future__ import annotations

import re
import unicodedata
import uuid
from datetime import timedelta

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role
from app.models.approval import Approval
from app.services.request_kinds import (
    CREATE_ROUTE_AGENT_APPROVALS,
    RESTART_INTERRUPT,
    RequestFailed,
    RequestKind,
    UnknownTarget,
    register,
    stored_payload,
)

#: ADR-110 §2/§8: the brake on an injected card's text.
MAX_TEXT = 800
#: A request's text is never a command for the receiving CLI or chat.
COMMAND_PREFIXES = ("/", "!")
#: The text reaches a terminal or a chat daemon: no control character but
#: tab and line feed (the composer's class, plus DEL) — a carriage return
#: would act as Enter in a pane and submit what follows as a new line.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
#: Invisible or layout characters (format, line/paragraph separators,
#: surrogates, private use): a card must show exactly what is sent, and
#: bidi overrides or zero-width marks would make it read differently.
_HIDDEN_CATEGORIES = frozenset({"Cf", "Zl", "Zp", "Cs", "Co"})


def text_refusal(v: str) -> str | None:
    """Why a request text is refused, or None. The egress guard's body rule
    ``mc.request`` holds the same rule (parity test)."""
    if not v.strip():
        return "text must not be empty"
    if len(v) > MAX_TEXT:
        return f"text is longer than {MAX_TEXT} characters"
    if _CONTROL.search(v):
        return "text contains control characters"
    if any(unicodedata.category(ch) in _HIDDEN_CATEGORIES for ch in v):
        return "text contains invisible or layout characters"
    # Compatibility forms (a fullwidth solidus) count as the command sign.
    if unicodedata.normalize("NFKC", v.lstrip())[:1] in COMMAND_PREFIXES:
        return "text must not start with / or !"
    return None


#: ``prompt``'s origin for a request the operator approved (the chat daemon
#: offers "Send again" only for the operator's own composer text).
ORIGIN_REQUEST = "request"
#: How long an open request waits for the tap.
REQUEST_TTL = timedelta(hours=24)
#: Who may file one: an agent with the legacy scope, or the narrow one a
#: sealed place holds (ADR-110 §4).
REQUEST_SCOPES = frozenset({"approvals:create", "requests:create"})

# Failure codes stored on the row; the card words them (PR 6).
FAILED_TARGET_GONE = "target_gone"
FAILED_CHAT_RECORD_OFF = "chat_record_disabled"
FAILED_CHAT_UNSUPPORTED = "chat_unsupported"
FAILED_AGENT_BUSY = "agent_busy"
#: The chat stands still (``chat_core/home.py``): nothing was sent.
FAILED_CHAT_PAUSED = "chat_paused"
FAILED_AGENT_STARTING = "agent_starting"
FAILED_UNREACHABLE = "agent_unreachable"
FAILED_REFUSED = "refused"
FAILED_WAKE_HELPER_DOWN = "wake_helper_down"
FAILED_WAKE_NOT_SENT = "wake_not_sent"
#: The operator who tapped no longer exists (deleted, or the token-only
#: admin of an empty user table): a chat is opened and read as that user.
FAILED_ACTOR_GONE = "actor_gone"


class _Text(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=MAX_TEXT)

    @field_validator("text")
    @classmethod
    def _plain_text(cls, v: str) -> str:
        why = text_refusal(v)
        if why:
            raise ValueError(why)
        return v


class ChatSendPayload(_Text):
    chat_id: uuid.UUID


class ChatNewPayload(_Text):
    agent_id: uuid.UUID


class HostWakePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host_id: uuid.UUID


# ── targets (server-read names) ──────────────────────────────────────────


async def _chat_and_place(session: AsyncSession, chat_id: uuid.UUID):
    from app.models.agent import Agent
    from app.models.chat_record import Chat

    chat = await session.get(Chat, chat_id)
    if (chat is None or chat.archived_at is not None or getattr(chat, "deleted_at", None) is not None
            or chat.legacy_agent_id is None):
        return None, None
    if chat.place_id is not None:
        return chat, None  # a chat's own place is reached by the chat's commands only (ADR-121)
    agent = await session.get(Agent, chat.legacy_agent_id)
    if agent is None or agent.archived_at is not None:
        return chat, None
    return chat, agent


async def _place(session: AsyncSession, agent_id: uuid.UUID):
    from app.models.agent import Agent

    agent = await session.get(Agent, agent_id)
    if agent is None or agent.archived_at is not None:
        return None
    return agent


async def _host(session: AsyncSession, host_id: uuid.UUID):
    from app.models.host import Host

    return await session.get(Host, host_id)


async def chat_send_target(session: AsyncSession, payload: ChatSendPayload) -> str:
    _chat, agent = await _chat_and_place(session, payload.chat_id)
    if agent is None:
        raise UnknownTarget("chat_id names no open chat of a place")
    return agent.name


async def chat_new_target(session: AsyncSession, payload: ChatNewPayload) -> str:
    agent = await _place(session, payload.agent_id)
    if agent is None:
        raise UnknownTarget("agent_id names no place")
    return agent.name


async def host_wake_target(session: AsyncSession, payload: HostWakePayload) -> str:
    host = await _host(session, payload.host_id)
    if host is None:
        raise UnknownTarget("host_id names no registered machine")
    return host.slug


# The card's words in the viewer's language (``serverText.<code>`` in the UI
# catalogs, params ``place`` and ``target``); the English description is the
# fallback for Telegram/Slack and logs.
_chat_send_code = "approval_request_chat_send"
_chat_new_code = "approval_request_chat_new"
_host_wake_code = "approval_request_host_wake"


# ── execution ────────────────────────────────────────────────────────────


async def _run_context(session: AsyncSession, agent) -> str | None:
    """The composer's run-context block (``routers/agent_chat._run_context_for``):
    only the omp container's ACP chat, best effort."""
    from app.services import chat_run_context
    from app.services.acp_chat_transport import headless_chat_kind

    if headless_chat_kind(agent) != "acp-docker":
        return None
    try:
        return await chat_run_context.run_context(session, agent)
    except Exception:  # noqa: BLE001 — the message must still go out
        return None


async def _send(session: AsyncSession, actor, agent, chat_id: uuid.UUID, text: str) -> None:
    """The chat's own input path (``agent_chat_input.send_text``), as the
    composer uses it, with origin "request"."""
    from app.services import acp_chat_chats
    from app.services.acp_chat_transport import AcpChatUnreachableError
    from app.services.agent_chat_input import (
        AcpChatRefusedError,
        AgentBusyError,
        AgentStartingError,
        BossDeliveryError,
        ChatPausedError,
        InputNotSupportedError,
        InstallCommandBlockedError,
        send_text,
    )
    from app.services.claude_chat_runner import ClaudeChatRunnerError

    try:
        daemon_chat = await acp_chat_chats.resolve_chat(session, actor, agent, chat_id)
    except acp_chat_chats.ChatRecordDisabledError:
        raise RequestFailed(FAILED_CHAT_RECORD_OFF) from None
    except acp_chat_chats.ChatNotFoundError:
        raise RequestFailed(FAILED_TARGET_GONE) from None
    except acp_chat_chats.ChatHarnessUnsupportedError:
        raise RequestFailed(FAILED_CHAT_UNSUPPORTED) from None
    kw = {"chat_id": daemon_chat} if daemon_chat else {}
    try:
        await send_text(agent, text, origin=ORIGIN_REQUEST,
                        context=await _run_context(session, agent), **kw)
    except ChatPausedError:
        raise RequestFailed(FAILED_CHAT_PAUSED) from None
    except (InputNotSupportedError, InstallCommandBlockedError):
        raise RequestFailed(FAILED_CHAT_UNSUPPORTED) from None
    except AgentStartingError:
        raise RequestFailed(FAILED_AGENT_STARTING) from None
    except AgentBusyError:
        raise RequestFailed(FAILED_AGENT_BUSY) from None
    except AcpChatRefusedError:
        raise RequestFailed(FAILED_REFUSED) from None
    except (AcpChatUnreachableError, BossDeliveryError, ClaudeChatRunnerError):
        raise RequestFailed(FAILED_UNREACHABLE) from None


async def execute_chat_send(session: AsyncSession, approval: Approval, actor) -> dict:
    payload = ChatSendPayload.model_validate(stored_payload(approval))
    if actor is None:
        raise RequestFailed(FAILED_ACTOR_GONE)
    chat, agent = await _chat_and_place(session, payload.chat_id)
    if agent is None:
        raise RequestFailed(FAILED_TARGET_GONE)
    await _send(session, actor, agent, chat.id, payload.text)
    return {"chat_id": str(chat.id), "agent_id": str(agent.id)}


async def execute_chat_new(session: AsyncSession, approval: Approval, actor) -> dict:
    from app.services import chat_record

    payload = ChatNewPayload.model_validate(stored_payload(approval))
    if actor is None:
        raise RequestFailed(FAILED_ACTOR_GONE)
    agent = await _place(session, payload.agent_id)
    if agent is None:
        raise RequestFailed(FAILED_TARGET_GONE)
    if not chat_record.enabled():
        raise RequestFailed(FAILED_CHAT_RECORD_OFF)
    try:
        chat = await chat_record.create_chat(session, actor, agent)
    except chat_record.ChatRecordError:
        raise RequestFailed(FAILED_CHAT_UNSUPPORTED) from None
    await session.commit()
    proof = {"chat_id": str(chat.id), "agent_id": str(agent.id)}
    try:
        await _send(session, actor, agent, chat.id, payload.text)
    except RequestFailed as exc:
        # The chat stays (it was opened for the operator); the card links it.
        raise RequestFailed(exc.code, proof=proof) from None
    return proof


async def execute_host_wake(session: AsyncSession, approval: Approval, actor) -> dict:
    from app.services import box_wake, runtime_manager
    from app.services.host_resolver import resolved_host_from_row

    payload = HostWakePayload.model_validate(stored_payload(approval))
    host = await _host(session, payload.host_id)
    if host is None:
        raise RequestFailed(FAILED_TARGET_GONE)
    result = await runtime_manager.wake_host(resolved_host_from_row(host))
    if not result.get("ok"):
        raise RequestFailed(FAILED_WAKE_HELPER_DOWN if result.get("helper_down") else FAILED_WAKE_NOT_SENT)
    await box_wake.forget_box_after_wake(session, host.id)
    return {"host_id": str(host.id), "host": host.slug}


def _text_card(target_key: str):
    def card(payload: dict) -> dict:
        p = payload or {}
        return {"target_id": p.get(target_key), "text": p.get("text")}
    return card


register(RequestKind(
    action_type="chat_send",
    create_route=CREATE_ROUTE_AGENT_APPROVALS,
    create_scopes=REQUEST_SCOPES,
    payload_model=ChatSendPayload,
    required_role=Role.ADMIN,
    ttl=REQUEST_TTL,
    restart=RESTART_INTERRUPT,
    execute=execute_chat_send,
    card=_text_card("chat_id"),
    label="Send a message to",
    i18n_code=_chat_send_code,
    target_name=chat_send_target,
))

register(RequestKind(
    action_type="chat_new",
    create_route=CREATE_ROUTE_AGENT_APPROVALS,
    create_scopes=REQUEST_SCOPES,
    payload_model=ChatNewPayload,
    required_role=Role.ADMIN,
    ttl=REQUEST_TTL,
    restart=RESTART_INTERRUPT,
    execute=execute_chat_new,
    card=_text_card("agent_id"),
    label="Start a new chat with",
    i18n_code=_chat_new_code,
    target_name=chat_new_target,
))

register(RequestKind(
    action_type="host_wake",
    create_route=CREATE_ROUTE_AGENT_APPROVALS,
    create_scopes=REQUEST_SCOPES,
    payload_model=HostWakePayload,
    required_role=Role.OPERATOR,
    ttl=REQUEST_TTL,
    restart=RESTART_INTERRUPT,
    execute=execute_host_wake,
    card=lambda payload: {"target_id": (payload or {}).get("host_id"), "text": None},
    label="Wake the machine",
    i18n_code=_host_wake_code,
    target_name=host_wake_target,
))
