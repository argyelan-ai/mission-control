"""Live chat view over an agent's Claude Code transcript — HTTP history page
plus a live SSE tail. Parsing/session-resolution lives in
``services/transcript_chat.py`` (A1-A3); this router only wires auth, the
404 gating contract, and the tailer's acquire/release lifecycle around it.
"""
from __future__ import annotations

import asyncio
import json
import dataclasses
import logging
import re
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role, require_role, require_user
from app.database import get_session, release_session
from app.models.agent import Agent
from app.models.chat_record import Chat
from app.models.task import Task
from app.redis_client import RedisKeys
from app.services.acp_chat_transport import (
    ORIGIN_OPERATOR,
    AcpChatUnreachableError,
    headless_chat_kind,
)
from app.services.agent_chat_input import (
    AcpChatRefusedError,
    AgentBusyError,
    AgentStartingError,
    BossDeliveryError,
    ElicitationNotPendingError,
    EffortSwitchFailedError,
    EffortSwitchRejectedError,
    ChatPausedError,
    InputNotSupportedError,
    InstallCommandBlockedError,
    MessageDelivery,
    QuestionOpenError,
    SessionCommandBlockedError,
    REQUEST_ID,
    answer_elicitation,
    can_receive_input,
    clear_queue,
    effort_capabilities,
    mode_capabilities,
    model_options_capabilities,
    send_keys,
    send_text,
    set_effort,
    set_mode,
    slash_command_capabilities,
)
from app.services.harness_catalog import get_observed_model_windows
from app.services.reference_ingest import (
    ReferenceIngestError,
    ReferenceTooLargeError,
    is_image_reference,
    serialize_reference,
    store_reference,
)
from app.models.activity import ActivityEvent
from app.services import acp_chat_chats, chat_actions, chat_record, chat_media, chat_place, chat_run_context, chat_task_steps, commit_llm, sealed_chat_mirror
from app.services.activity import emit_event
from app.services.chat_changes import aggregate_changes
from app.services.chat_diff import capture_texts
from app.services.chat_reset_audit import CHAT_SESSION_RESET_EVENT, ChatReset, actor_label, chat_input_event
from app.services.chat_reset_audit import actor_of as _actor
from app.services.chat_engine_activity import agent_engine_activity
from app.services.chat_task_activity import task_activity
from app.services.sse import _sse_generator, sse_response
from app.services.runtime_window import agent_runtime_window
from app.services.transcript_adapters import adapter_for, bind_runtime_window
from app.services.checklist_todo_sync import chat_todo_sync
from app.services import fresh_session
from app.services import claude_chat_runner
from app.services.claude_chat_runner import ClaudeChatRunnerError
from app.services.transcript_chat import (
    read_history,
    resolve_aliveness,
    tailer_manager,
)
from app.services.workspace_diff import (
    NoWorkspaceError,
    choose_repo,
    cwd_boundary,
    display_path,
    host_path_for_agent_cwd,
    resolve_workspace_path,
    source_info,
    workspace_diff,
)

router = APIRouter(prefix="/api/v1", tags=["agent-chat"])
logger = logging.getLogger("mc.agent_chat")

_NO_TRANSCRIPT = {"reason": "no_transcript"}
_NO_WORKSPACE = {"reason": "no_workspace"}
_INPUT_NOT_SUPPORTED = {"reason": "input_not_supported"}
_EFFORT_SWITCH_FAILED = {"reason": "effort_switch_failed"}
_AGENT_BUSY = {"reason": "agent_busy"}
_AGENT_STARTING = {"reason": "agent_starting"}
# 502: the host-pty-bridge did not confirm a Boss keystroke
# (unreachable, no ack, tmux error). The echo in the chat is
# taken back — never 204 for something that arrived nowhere (05.09.2026).
_BOSS_DELIVERY_FAILED = "boss_delivery_failed"


def _boss_delivery_failed(e: BossDeliveryError) -> JSONResponse:
    return JSONResponse(
        status_code=502,
        content={"reason": _BOSS_DELIVERY_FAILED, "detail": str(e)[:300]},
    )


# 502: the ACP chat daemon of a headless agent did not answer
# (container gone, socket dead, hermes-bridge off). Deliberately NOT the same 409
# as a refusal on content: "the agent refuses" and "nobody is
# there right now" are two different situations for the operator.
_ACP_UNREACHABLE = "acp_unreachable"


def _claude_chat_failed(agent, e: ClaudeChatRunnerError) -> JSONResponse:
    """A further Claude chat could not be put in front of its process
    (chats slice S3, ``claude_chat_runner``): 404 ``chat_not_found``, 409
    ``chat_process_refused`` (by content), 503 ``chats_busy`` with
    ``Retry-After`` (every chat slot taken right now) or 502
    ``chat_process_unreachable`` (container / tmux / disk), each with the
    runner's code as ``error``.
    The runner's detail goes to the log only (paths, tmux text)."""
    status, content, headers = claude_chat_runner.http_answer(e)
    logger.warning("claude chat for %s refused: %s (%s)", agent.slug, e.code, e.detail[:300])
    return JSONResponse(status_code=status, content=content, headers=headers)


def _acp_unreachable(e: AcpChatUnreachableError) -> JSONResponse:
    return JSONResponse(
        status_code=502,
        content={"reason": _ACP_UNREACHABLE, "detail": str(e)[:300]},
    )
_MAX_TEXT_LEN = 20000
_MAX_KEYS_LEN = 16

# C0 control chars other than \t (0x09) and \n (0x0a) — NUL in particular
# makes ``subprocess.run`` raise ValueError deep inside delivery, which would
# otherwise surface as an unhandled 500 instead of a clean 422 (fix round 1).
_DISALLOWED_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f]")


class ChatInputBody(BaseModel):
    text: str
    #: A further chat of this agent (chats slice S2, record flag on); None =
    #: the agent's own chat, as before.
    chatId: uuid.UUID | None = None
    #: The sender's id of this message (ADR-117 §5.2): the same id again is
    #: the same message. None = every call is a message of its own.
    messageId: uuid.UUID | None = None


class ChatKeysBody(BaseModel):
    keys: list[str]
    #: The chat the keys act on, as ``ChatInputBody.chatId``.
    chatId: uuid.UUID | None = None


class ChatQueueClearBody(BaseModel):
    #: The chat whose held messages come back, as ``ChatInputBody.chatId``.
    chatId: uuid.UUID | None = None


class ChatEffortBody(BaseModel):
    level: str
    #: The chat whose thinking level switches, as ``ChatInputBody.chatId``.
    chatId: uuid.UUID | None = None


class ChatElicitationAnswerBody(BaseModel):
    """P3: answer to a question card. ``content`` only with ``accept`` —
    keys and values must match the question's schema (checked by the chat
    daemon before omp sees them)."""

    action: str
    content: dict[str, Any] | None = None
    #: The chat the card belongs to, as ``ChatInputBody.chatId``.
    chatId: uuid.UUID | None = None
    #: The ``fingerprint`` of the card, as the operator saw it. Needed to
    #: allow a permission.
    question: str | None = Field(default=None, max_length=64)


class ChatModeBody(BaseModel):
    mode: str
    #: The chat whose mode switches, as ``ChatInputBody.chatId``.
    chatId: uuid.UUID | None = None


#: A card id as the chat daemon mints it (``el-`` + 12 hex). Checked before
#: it travels into a ``docker exec`` argument.
_ELICITATION_ID_RE = re.compile(rf"^(?:{REQUEST_ID})$")
#: An answer is one short form; anything larger is not a click.
_MAX_ELICITATION_CONTENT_BYTES = 32_000


async def _resolve_transcript_path(
    agent_id: uuid.UUID, session: AsyncSession
) -> tuple[Agent, Path, Any] | JSONResponse:
    """Loads the agent and its live session's transcript path, or the exact
    404 body the frontend keys on (``{"reason": "no_transcript"}``) for
    every "nothing to show" case: no transcript dir for this agent/runtime,
    no ``.jsonl`` session in that dir yet, or the Boss privacy gate
    rejecting the newest session's cwd. A genuinely unknown ``agent_id``
    raises a plain 404 instead — that's a routing error, not a "no session
    yet" state the frontend renders specially.

    Which adapter answers this is decided by the agent's harness
    (``transcript_adapters.adapter_for``) — Claude Code reads flat from
    ``~/.mc/agents/<slug>/claude-config/projects/…``, omp one level deeper
    from ``~/.mc/agents/<slug>/omp-sessions/<cwd>/…``. The adapter is
    passed along so the history side and the tailer are guaranteed to use
    the same one.
    """
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    # The bound runtime's window rides along into the parser: a harness that
    # reports a different one (Hermes on a stale model name, 22.10.2026) is
    # shown the runtime's truth. No-op for Claude Code and unbound agents.
    adapter = bind_runtime_window(
        adapter_for(agent), await agent_runtime_window(agent, session)
    )

    # A sealed place's sessions live in its own volume: copy them over
    # first (ADR-110 7a, ``sealed_chat_mirror``; no-op for every other agent).
    await sealed_chat_mirror.refresh(agent)
    tdir = adapter.resolve_transcript_dir(agent)
    if tdir is None:
        return JSONResponse(status_code=404, content=_NO_TRANSCRIPT)

    # to_thread: find_active_session now reads file ends (content ranking)
    # — that must not block the event loop. All other callers already
    # do it this way.
    active = await asyncio.to_thread(adapter.find_active_session, tdir)
    if active is None:
        return JSONResponse(status_code=404, content=_NO_TRANSCRIPT)

    path, _meta = active
    if not adapter.transcript_allowed(agent, path):
        return JSONResponse(status_code=404, content=_NO_TRANSCRIPT)

    return agent, path, adapter


async def _own_chat_paused(session: AsyncSession, agent: Agent) -> bool:
    """Said before a message is typed: nothing can be sent there now
    (``chat_core.home.paused``)."""
    from app.services.chat_core import home

    if not home.core_rests():
        return False
    own = (await session.exec(select(Chat).where(
        Chat.legacy_agent_id == agent.id, Chat.agent_default.is_(True), Chat.deleted_at.is_(None)).limit(1))).first()
    return own is not None and home.paused(own)


@router.get("/agents/{agent_id}/chat/history")
async def get_chat_history(
    agent_id: uuid.UUID,
    limit: int = Query(200, ge=1, le=1000),
    before_uuid: str | None = Query(None),
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """History page plus a ``capabilities`` block
    (``{"effortLevels": [...], "canSwitchEffort": bool, "slashCommands":
    [...], "modelOptions": [...]}``) so the composer can build its effort
    chip, command palette, and model dropdown from what this agent's
    harness actually supports, instead of a hardcoded frontend list — see
    ``agent_chat_input.effort_capabilities`` / ``slash_command_capabilities``
    / ``model_options_capabilities`` for each derivation (the latter two,
    and each ``usage`` event's ``contextWindow`` estimate, use the
    harness-catalog Redis-backed discovery + observed-window map, fetched
    once here and threaded into ``read_history`` — see
    ``harness_catalog``'s module docstring). Also stamps
    ``session.aliveness`` (``"active" | "idle" | "ended"`` —
    ``transcript_chat.resolve_aliveness``): the old ``session.live`` alone
    (mtime<60s) read an idle-but-still-running CLI as "ended" everywhere,
    an operator-visible bug; ``live`` is kept unchanged for backward
    compat (== ``aliveness == "active"``)."""
    resolved = await _resolve_transcript_path(agent_id, session)
    if isinstance(resolved, JSONResponse):
        return resolved

    agent, path, adapter = resolved
    paused = await _own_chat_paused(session, agent)
    capabilities = {
        **await effort_capabilities(agent),
        **await slash_command_capabilities(agent),
        **await model_options_capabilities(agent),
        **await mode_capabilities(agent),
    }

    # Fresh session without a file (omp ``/new``, see ``fresh_session``):
    # the newest file is still the OLD one. Serving it here brought the
    # old history back right after ``session_changed`` — exactly the
    # reported bug. Answer empty, with an id that is not the
    # old one, so the frontend feeds the page in as a new session.
    marked_at = fresh_session.marked_at(str(agent_id))
    if marked_at is not None and await asyncio.to_thread(
        fresh_session.is_stale, str(agent_id), path
    ):
        return {
            "events": [],
            "session": {
                "sessionId": f"fresh-{int(marked_at)}",
                "live": True,
                "startedAt": None,
                "aliveness": "active",
            },
            "hasMore": False,
            "subagentRuns": [],
            # A fresh chat has no list of its own — but a task the agent
            # is working on still shows its list.
            "todos": await chat_todo_sync.chat_todos(session, agent, adapter, None),
            "capabilities": capabilities,
            "paused": paused,
        }

    observed_windows = await get_observed_model_windows()
    # In a thread: with P2 a history read may store tool pictures (disk +
    # PIL); the event loop must never wait on that.
    history = await asyncio.to_thread(
        read_history,
        path,
        adapter,
        limit=limit,
        before_uuid=before_uuid,
        observed_windows=observed_windows,
        media=chat_media.context_for(agent, path),
    )
    # The operator cleared the agent's main chat ("Verlauf leeren"): the
    # view starts after the clear point; the transcript file is untouched.
    history = chat_record.cleared_history_page(history, await chat_record.main_clear_point(session, agent.id))
    history["session"]["aliveness"] = await resolve_aliveness(agent, path, adapter)
    # While the agent works a task, the panel shows THAT task's list: an ACP
    # task run writes its plan into its own session file, not into the chat
    # session this page reads (live 12.10.2026).
    history["todos"] = await chat_todo_sync.chat_todos(session, agent, adapter, history.get("todos"))
    history["capabilities"] = capabilities
    history["paused"] = paused
    return history


@router.get("/agents/{agent_id}/chat/task-activity")
async def get_chat_task_activity(
    agent_id: uuid.UUID,
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """What the agent's RUNNING task does, for the chat's task block.

    Since #898 the agent chat shows the chat daemon's session only; an ACP
    task runs in a session of its own, and its delivery, tools and thoughts
    had left the chat (operator finding 20.10.2026). This read brings them
    back as one separate block (``chat_task_activity``): ``deliveredAt``,
    the newest few ``events`` of the task session (same normalized events
    as the chat), the task session's live ``preview`` (a running thought:
    ``block: "thinking"``) and ``queued`` = more inbox tasks of this agent.
    ``{"applies": false}`` when the agent has no task or its harness runs
    the task inside the chat itself. Reads only (files + one count)."""
    agent = await _load_agent_or_404(agent_id, session)
    return await task_activity(session, agent)


@router.get("/agents/{agent_id}/chat/engine")
async def get_chat_engine_activity(
    agent_id: uuid.UUID,
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Is the engine the agent is bound to answering a request right now?
    The chat's live row asks this once it has gone quiet: a model that holds
    a tool call's arguments streams nothing for minutes (``chat_engine_activity``).
    ``{"engine": {busy, running, checkedAt}}`` — per ENGINE, not per agent —
    or ``{"engine": null}`` when unknown (no/cloud runtime, probe failed).
    Reads only; one probe per engine per few seconds."""
    agent = await _load_agent_or_404(agent_id, session)
    return await agent_engine_activity(session, agent)


def _cached_json(answer: "chat_task_steps.Answer") -> Response:
    """A read answer with its ETag; ``304`` carries headers only."""
    headers = {"Cache-Control": "no-cache, private"}
    if answer.etag:
        headers["ETag"] = answer.etag
    if answer.status == 304:
        return Response(status_code=304, headers=headers)
    return JSONResponse(status_code=answer.status, content=answer.body, headers=headers)


_NO_TASK = {"reason": "no_task"}


@router.get("/agents/{agent_id}/chat/tasks")
async def get_chat_tasks(
    agent_id: uuid.UUID,
    request: Request,
    limit: int = Query(20, ge=1, le=50),
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """The tasks of this agent's chat (spec A, variant A: a task's work at
    its time inside the chat) — task stubs: every LIVE task assigned to the
    agent, plus the newest ``limit`` finished ones (cards), each with its
    state, times, outcome line and deliverables count; ``queued`` = more
    inbox tasks waiting. ``{"applies": false}`` for a harness whose tasks run
    inside the chat. Reads only; ETag/304."""
    agent = await _load_agent_or_404(agent_id, session)
    body = await chat_task_steps.task_stubs(session, agent, limit)
    tag = chat_task_steps.body_etag(body)
    if request.headers.get("if-none-match") == tag:
        return _cached_json(chat_task_steps.Answer(304, None, tag))
    return _cached_json(chat_task_steps.Answer(200, body, tag))


def _open_ids_or_422(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    ids = tuple(dict.fromkeys(x for x in raw.split(",") if x))
    if len(ids) > chat_task_steps.MAX_OPEN_IDS or not all(chat_task_steps.ROW_ID_RE.match(i) for i in ids):
        raise HTTPException(status_code=422, detail="open: up to 50 row ids like 1:13")
    return ids


async def _steps_target(agent_id: uuid.UUID, task_id: uuid.UUID, session: AsyncSession):
    """(agent, task, live) — or the answer to send instead: ``applies:
    false`` for a harness whose tasks run inside the chat, ``no_task`` for a
    task neither assigned to nor worked by this agent (N13)."""
    agent = await _load_agent_or_404(agent_id, session)
    if not chat_task_steps.applies(adapter_for(agent)):
        return JSONResponse(status_code=200, content=dict(chat_task_steps.NOT_APPLICABLE))
    task = await chat_task_steps.related_task(session, agent, task_id)
    if task is None:
        return JSONResponse(status_code=404, content=_NO_TASK)
    return agent, task, chat_task_steps.is_live(task, agent.id)


@router.get("/agents/{agent_id}/chat/tasks/{task_id}/steps")
async def get_chat_task_steps(
    agent_id: uuid.UUID,
    task_id: uuid.UUID,
    request: Request,
    limit: int = Query(200, ge=1, le=1000),
    after: str | None = Query(None, max_length=400),
    open_ids: str | None = Query(None, alias="open", max_length=1200),
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """One task's steps across ALL its attempts, slim (spec A §4.2): one
    short row per step (a thought's first sentence, a tool's title and state,
    a comment, a text), oldest first. ``after`` = the cursor of the last
    page: only rows behind it, at most ``limit``, ``hasMore`` -> fetch again
    at once. ``open`` = row ids of running tools: their current row comes
    back in ``updated``. ``liveRow`` = the running thought/text (live task
    only). Reads only; ETag/304."""
    target = await _steps_target(agent_id, task_id, session)
    if isinstance(target, JSONResponse):
        return target
    agent, task, live = target
    query = chat_task_steps.StepsQuery(limit=limit, after=after, open_ids=_open_ids_or_422(open_ids))
    answer = await asyncio.to_thread(
        chat_task_steps.task_steps, agent, task, live, query, request.headers.get("if-none-match")
    )
    return _cached_json(answer)


@router.get("/agents/{agent_id}/chat/tasks/{task_id}/steps/{row_id}")
async def get_chat_task_step(
    agent_id: uuid.UUID,
    task_id: uuid.UUID,
    row_id: str,
    request: Request,
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """One step in full, on tap (spec A §4.3): a thought's text, a tool's
    command + output (as the bridge stored it), the task text, a text
    piece; ``live`` = the running thought's end. ``row_id`` is checked by
    shape and looked up in the discovered attempts — never a path."""
    if row_id != "live" and not chat_task_steps.ROW_ID_RE.match(row_id):
        raise HTTPException(status_code=422, detail="row_id: like 1:13, 1:13.0 or live")
    target = await _steps_target(agent_id, task_id, session)
    if isinstance(target, JSONResponse):
        return target
    agent, task, live = target
    answer = await asyncio.to_thread(
        chat_task_steps.step_detail, agent, task, live, row_id, request.headers.get("if-none-match")
    )
    return _cached_json(answer)


#: Allowed shape of a ``runId``. The value is checked SYNTACTICALLY before
#: it goes anywhere — even though right after it is checked against the scanned
#: run list anyway. Two barriers, because this endpoint is the first one
#: at all to reach into a session's subfolders: ``find_active_session``
#: deliberately never descends there, so there is no earlier
#: safeguard here that would catch a mistake.
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")


@router.get("/agents/{agent_id}/chat/subagent/{run_id}")
async def get_subagent_history(
    agent_id: uuid.UUID,
    run_id: str,
    limit: int = Query(200, ge=1, le=1000),
    before_uuid: str | None = Query(None),
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """The history of ONE subagent of this session.

    Claude Code creates a transcript file of its own per subagent under
    ``<session>/subagents/``; the main stream says nothing about it (live
    measured: 0 lines with ``isSidechain: true``). Without this endpoint
    a delegated job in the chat is only a tool call without content.

    It is read with THE SAME parser as everything else — the files have
    the same format (679 files cross-read without errors).

    ── Why there are four barriers here ──────────────────────────────────
    The tree this endpoint reaches into contains, for a host agent,
    ALSO the operator's personal sessions, and
    ``transcript_allowed`` blindly returns ``True`` for cli-bridge agents.
    A path built from the URL would therefore be a
    read key to other people's conversations. Hence:

    1. ``run_id`` syntactically, on the RAW value (no ``/``, no ``..``);
    2. resolution only by lookup in the list that
       ``subagent_runs`` scanned itself — the path never comes from
       user input;
    3. containment on the UNRESOLVED path, plus explicit
       rejection of symlinks on the session directory, the
       ``subagents`` folder and the target file. The boundary for ``resolve()``
       moved along with a folder symlink — exactly that was the gap;
    4. ``transcript_allowed`` ADDITIONALLY on the child file: the parent and
       child verdicts can differ, because a subagent can change its
       working directory.

    Every rejection returns the same body as everywhere
    (``{"reason": "no_transcript"}``) — never 403, never a message that reveals a
    path.
    """
    resolved = await _resolve_transcript_path(agent_id, session)
    if isinstance(resolved, JSONResponse):
        return resolved

    agent, path, adapter = resolved

    if not _RUN_ID_RE.match(run_id or ""):
        return JSONResponse(status_code=404, content=_NO_TRANSCRIPT)

    run = next((r for r in adapter.subagent_runs(path) if r["runId"] == run_id), None)
    if run is None:
        return JSONResponse(status_code=404, content=_NO_TRANSCRIPT)

    session_dir = path.parent / path.stem
    subroot = session_dir / "subagents"

    # The boundary is formed on the UNRESOLVED path. The previous version
    # computed ``(… / "subagents").resolve()`` — that resolved the folder ITSELF
    # too, and a symlink on it simply moved the boundary along: the
    # comparison further down was then trivially true, and none of the other
    # barriers saw it (the shape check only looks at characters, the
    # lookup followed the same symlink, ``transcript_allowed`` says a blind yes
    # for cli-bridge). The endpoint was thus a read key to the
    # subagent logs of OTHER agents. Reproduced and fixed on
    # 22.08.2026 (review finding).
    if session_dir.is_symlink() or subroot.is_symlink():
        return JSONResponse(status_code=404, content=_NO_TRANSCRIPT)

    target = subroot / f"agent-{run_id}.jsonl"
    if target.is_symlink():
        return JSONResponse(status_code=404, content=_NO_TRANSCRIPT)
    try:
        # In addition to the symlink rejection: the resolved paths must
        # lie inside each other. Catches what could slip through above.
        if not target.resolve().is_relative_to(subroot.resolve()):
            return JSONResponse(status_code=404, content=_NO_TRANSCRIPT)
    except OSError:
        return JSONResponse(status_code=404, content=_NO_TRANSCRIPT)
    if not target.is_file():
        return JSONResponse(status_code=404, content=_NO_TRANSCRIPT)

    if not adapter.transcript_allowed(agent, target):
        return JSONResponse(status_code=404, content=_NO_TRANSCRIPT)

    # ``stamp_usage`` disabled: it derives the config root via
    # ``parent.parent.parent`` from the path and assumes the layout
    # ``<root>/projects/<cwd>/<session>.jsonl``. A subagent file lies
    # two levels deeper — the pointer landed in a FOREIGN directory.
    # The price, named honestly: a subagent's context window stays an
    # estimate. Better estimated than claimed from the wrong file.
    quiet = dataclasses.replace(adapter, stamp_usage=lambda ev, p: None)

    try:
        data = read_history(
            target,
            quiet,
            limit=limit,
            before_uuid=before_uuid,
            observed_windows=await get_observed_model_windows(),
        )
    except OSError:
        return JSONResponse(status_code=404, content=_NO_TRANSCRIPT)

    # No ``capabilities`` block and no ``aliveness``: those describe a
    # controllable live agent. A subagent run is a finished
    # log nobody can type into.
    data.pop("subagentRuns", None)
    data["subagent"] = run
    return data


@router.get("/agents/{agent_id}/chat/media/{media_id}")
async def get_chat_media(
    agent_id: uuid.UUID,
    media_id: str,
    variant: str = Query("thumb", pattern="^(thumb|full)$"),
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """One picture an agent's tool produced (chat package P2): ``thumb`` (a
    small WebP for the tool card) or ``full`` (re-encoded, all metadata —
    EXIF, GPS, text chunks — dropped; the stored original is never sent).

    Same auth as the chat history. The id is the picture's sha256 and is
    looked up only in THIS agent's folder: another agent's id answers 404
    like an unknown one, and no answer names a path. ``nosniff`` + a
    sandbox CSP keep a picture a picture."""
    await _load_agent_or_404(agent_id, session)
    if not chat_media.is_media_id(media_id):
        raise HTTPException(status_code=404, detail="not found")
    found = await asyncio.to_thread(chat_media.open_variant, str(agent_id), media_id, variant)
    if found is None:
        raise HTTPException(status_code=404, detail="not found")
    path, mime = found
    ext = chat_media.MIME_EXT.get(mime, "img")
    return FileResponse(
        path,
        media_type=mime,
        headers={
            "Cache-Control": "private, max-age=604800, immutable",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Content-Disposition": f'inline; filename="mc-image-{media_id[:12]}.{ext}"',
        },
    )


@router.get("/agents/{agent_id}/chat/stream")
async def stream_agent_chat(
    agent_id: uuid.UUID,
    request: Request,
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """SSE tail of the agent's live transcript. Wraps the shared
    ``_sse_generator`` — acquires the tailer (starting its poll task on the
    first connected client for this agent) before the first frame, and
    releases it in ``finally`` once the client disconnects (cancelling the
    poll task if this was the last client)."""
    resolved = await _resolve_transcript_path(agent_id, session)
    if isinstance(resolved, JSONResponse):
        return resolved

    # All DB work of this endpoint happens above. Release the connection
    # BEFORE the stream starts: FastAPI would otherwise unwind
    # Depends(get_session) only after the SSE response finishes — pinning
    # the connection and its implicit transaction for the whole stream
    # (up to 405 s, pool exhaustion incident 2026-09-14 / finding 2026-09-16).
    await release_session(session, route=request.url.path)

    agent, path, _adapter = resolved
    channel = RedisKeys.agent_chat_channel(str(agent_id))

    async def _generator():
        await tailer_manager.acquire(str(agent_id), path, agent)
        try:
            # ``state`` only goes over the channel on a change. If the
            # tailer is already running (another client is watching), this
            # client would get no state until the next change — "status
            # unclear" while the agent is visibly working (04.09.2026).
            cached = tailer_manager.last_state(str(agent_id))
            if cached is not None:
                yield {"event": "chat_event", "data": json.dumps({"kind": "state", **cached})}
            async for frame in _sse_generator([channel]):
                yield frame
        finally:
            await tailer_manager.release(str(agent_id))

    return sse_response(_generator())


async def _load_agent_or_404(agent_id: uuid.UUID, session: AsyncSession) -> Agent:
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


def _chat_session_cwd(agent: Agent) -> str | None:
    """The working directory of the agent's live chat session, as its CLI
    recorded it — or ``None`` (no transcript, harness records none, privacy
    gate closed). Same adapter chain and the same fail-closed gate as the
    history endpoint: a Boss session that isn't MC work never lends its
    folder to the panel. Synchronous (file reads) — run via ``to_thread``.
    A transcript that can't be read is "no session folder", never a 500:
    the panel then falls back to the agent's other folders."""
    adapter = adapter_for(agent)
    try:
        tdir = adapter.resolve_transcript_dir(agent)
        if tdir is None:
            return None
        active = adapter.find_active_session(tdir)
        if active is None:
            return None
        path, _meta = active
        if not adapter.transcript_allowed(agent, path):
            return None
        return adapter.session_cwd(path)
    except (OSError, ValueError):
        return None


@dataclasses.dataclass(frozen=True)
class _ChatFolders:
    """What MC knows about where a chat works (collected async, used in a
    thread). Calling it picks the repository: ``(RepoChoice,
    display_path)`` or ``NoWorkspaceError`` — shared by the diff, changes
    and action endpoints, so all of them name the same repository.

    ``session_dir`` is the host path of the chat session's folder (``None``
    when it recorded none or it is not readable here); ``cwd`` the folder
    as the agent itself names it."""

    runtime: str | None
    root: Path | None
    cwd: str | None
    session_dir: Path | None
    boundary: Path | None
    running_task: Path | None

    def __call__(self):
        choice = choose_repo(
            running_task=self.running_task,
            session_dir=self.session_dir,
            boundary=self.boundary,
            # A recorded folder that maps to nothing readable is NOT "no
            # folder": the root then must not stand in for it.
            workspace_root=self.root if self.cwd is None else None,
        )
        return choice, display_path(self.runtime, self.root, choice.path)


async def _chat_repo_picker(agent: Agent, session: AsyncSession) -> _ChatFolders:
    """Collects what the repo choice needs (DB + transcript, async) and
    returns a SYNCHRONOUS picker for ``asyncio.to_thread`` that yields
    ``(RepoChoice, display_path)`` or raises ``NoWorkspaceError``. Shared by
    the diff and the changes endpoint, so both name the same repository."""
    running_task_raw: str | None = None
    if agent.current_task_id:
        current = await session.get(Task, agent.current_task_id)
        if current and current.workspace_path:
            running_task_raw = current.workspace_path

    runtime = agent.agent_runtime
    root = resolve_workspace_path(agent.workspace_path) if agent.workspace_path else None
    cwd = await asyncio.to_thread(_chat_session_cwd, agent)
    return _ChatFolders(
        runtime=runtime,
        root=root,
        cwd=cwd,
        session_dir=host_path_for_agent_cwd(runtime, root, cwd),
        boundary=cwd_boundary(runtime, root),
        running_task=resolve_workspace_path(running_task_raw) if running_task_raw else None,
    )


@router.get("/agents/{agent_id}/chat/diff")
async def get_chat_diff(
    agent_id: uuid.UUID,
    scope: str = Query("worktree", pattern="^(worktree|last-commit)$"),
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Structured git diff of the repository the chat works in: uncommitted
    changes incl. new files (``scope=worktree``, default) or the most recent
    commit (``scope=last-commit``). The payload carries a ``source`` block
    (``kind``/``repo``/``branch``/``path``/``ahead``/``behind``) so the
    panel can say WHICH repository it shows. 404 ``{"reason":
    "no_workspace"}`` when the chat's folder is not a git repository.

    Which repository: ``_chat_repo_picker`` — running task, else the chat session's
    own folder (``TranscriptAdapter.session_cwd``, harness-neutral). Never a
    "last used" repository found somewhere below (12.10.2026). Both scopes
    resolve the SAME repository, so the tabs never show two projects."""
    agent = await _load_agent_or_404(agent_id, session)
    pick = await _chat_repo_picker(agent, session)

    def _pick_and_diff() -> dict[str, Any]:
        choice, display = pick()
        result = workspace_diff(choice.path, scope)
        result["source"] = source_info(choice, display)
        return result

    try:
        return await asyncio.to_thread(_pick_and_diff)
    except NoWorkspaceError:
        return JSONResponse(status_code=404, content=_NO_WORKSPACE)


#: ``read_history`` page size that means "the whole session" — the changes
#: list is about everything this chat did, not the last page of it.
_WHOLE_SESSION = 10**9


@router.get("/agents/{agent_id}/chat/changes")
async def get_chat_changes(
    agent_id: uuid.UUID,
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """What THIS chat session changed, per file (``chat_changes``), plus the
    repository block the git tabs would show (``repo``: the diff endpoint's
    ``source`` shape, or ``None`` when the chat's folder is no repository —
    the panel then shows only this list). Built from the per-edit diffs in
    the transcript, so it works for every harness and without git.

    No transcript yet, or a fresh session (``fresh_session``): an empty
    list, 200 — "nothing changed yet" is a state, not an error. Read-only.
    """
    agent = await _load_agent_or_404(agent_id, session)
    pick = await _chat_repo_picker(agent, session)

    def _repo() -> dict[str, Any] | None:
        try:
            choice, display = pick()
        except NoWorkspaceError:
            return None
        return source_info(choice, display)

    repo = await asyncio.to_thread(_repo)
    empty = {"files": [], "stats": {"files": 0, "additions": 0, "deletions": 0}, "repo": repo}

    resolved = await _resolve_transcript_path(agent_id, session)
    if isinstance(resolved, JSONResponse):
        return empty
    _agent, path, adapter = resolved
    if fresh_session.marked_at(str(agent_id)) is not None and await asyncio.to_thread(
        fresh_session.is_stale, str(agent_id), path
    ):
        return empty

    def _read() -> dict[str, Any]:
        # capture_texts(): aggregate_changes needs each edit's whole-file
        # before/after to report the NET +/- (chat_changes module docstring)
        # instead of summing every edit's own — never a problem for THIS
        # endpoint's one-shot response, which never puts a diff's raw
        # ``_texts`` into what it returns.
        with capture_texts():
            history = read_history(path, adapter, limit=_WHOLE_SESSION)
        try:
            cwd = adapter.session_cwd(path)
        except (OSError, ValueError):
            cwd = None
        return aggregate_changes(history["events"], cwd)

    changes = await asyncio.to_thread(_read)
    changes["repo"] = repo
    recorded = await _recorded_reverts(session, agent.id, path.stem)
    if recorded:
        await asyncio.to_thread(_mark_reverted, changes["files"], recorded, pick, path, adapter)
    if repo is not None:
        changes["actions"] = await asyncio.to_thread(_action_availability, pick)
    return changes


# ══════════════════════════════════════════════════════════════════════════
# Changes panel actions (Changes panel, part 3): revert file · commit · open PR
# ══════════════════════════════════════════════════════════════════════════
#
# Operator-initiated only (``require_user``: an agent token can't call
# these), each behind an explicit confirmation the server insists on
# (``confirm: true``), each audited as an activity event with actor
# "operator" — refusals included. ADR-089: the operator's tap is the
# approval; the never-list holds (no force push, no push to the default
# branch, no hook bypass). Logic and reasons: ``services/chat_actions.py``.

_REVERTED_EVENT = "chat.file_reverted"


class ChatRevertBody(BaseModel):
    path: str
    confirm: bool = False


class ChatCommitBody(BaseModel):
    message: str
    confirm: bool = False


class ChatPrBody(BaseModel):
    title: str
    body: str | None = None
    confirm: bool = False


def _refused(e: chat_actions.Refused) -> JSONResponse:
    return JSONResponse(status_code=e.status, content=e.body())


async def _audit(session: AsyncSession, agent: Agent, event_type: str, title: str,
                 detail: dict[str, Any], *, severity: str = "info") -> None:
    """One activity event per action or refusal — never lets an audit
    hiccup turn a done action into a 500 (the action already happened)."""
    try:
        await emit_event(session, event_type, title, severity=severity,
                         agent_id=agent.id, detail=detail)
    except Exception:  # noqa: BLE001 — audit is best effort AFTER the act
        logger.warning("chat action audit failed: %s", event_type, exc_info=True)


def _agent_busy(agent_id: uuid.UUID) -> bool:
    """The chat is mid-turn (as the live stream last saw it): writing into
    its files now would race the agent's own edits."""
    state = tailer_manager.last_state(str(agent_id))
    # task_working: a TASK turn edits the same files (follow-up to ADR-097).
    return isinstance(state, dict) and state.get("status") in ("working", "task_working")


async def _recorded_reverts(
    session: AsyncSession, agent_id: uuid.UUID, session_id: str
) -> dict[str, tuple[str, int]]:
    """``{agent-side path: (content sha after the revert, edits it undid)}``
    for this chat session — the newest record per file wins."""
    rows = (
        await session.exec(
            select(ActivityEvent)
            .where(ActivityEvent.agent_id == agent_id, ActivityEvent.event_type == _REVERTED_EVENT)
            .order_by(ActivityEvent.created_at.desc())
            .limit(500)
        )
    ).all()
    out: dict[str, tuple[str, int]] = {}
    for row in rows:
        d = row.detail or {}
        if d.get("session") != session_id or not isinstance(d.get("key"), str):
            continue
        out.setdefault(d["key"], (str(d.get("resultSha")), int(d.get("toolCalls") or 0)))
    return out


def _allowed_roots(folders: "_ChatFolders") -> list[Path]:
    """Folders an action may touch: the chat session's own folder, and a
    running task's repository."""
    roots: list[Path] = []
    if folders.session_dir is not None:
        roots.append(folders.session_dir)
    try:
        choice, _display = folders()
    except NoWorkspaceError:
        choice = None
    if choice is not None and choice.kind == "task":
        roots.append(choice.path)
    return roots


def _mark_reverted(files: list[dict[str, Any]], recorded: dict[str, tuple[str, int]],
                   folders: "_ChatFolders", path: Path, adapter: Any) -> None:
    """``reverted: true`` on a listed file MC put back in this session and
    that still holds exactly that content (and no new edit came since)."""
    try:
        cwd = adapter.session_cwd(path)
    except (OSError, ValueError):
        cwd = None
    roots = _allowed_roots(folders)
    for f in files:
        key = chat_actions._normalise(f["path"], cwd)
        rec = recorded.get(key)
        if rec is None or rec[1] != f.get("edits"):
            continue
        try:
            target, _root = chat_actions.resolve_target(
                key, runtime=folders.runtime, workspace_root=folders.root, allowed_roots=roots)
            f["reverted"] = chat_actions.sha256_text(chat_actions.read_current(target)) == rec[0]
        except chat_actions.Refused:
            continue


def _action_availability(folders: "_ChatFolders") -> dict[str, Any]:
    """Whether Commit / Open PR can run for the chat's repository, and if
    not, why (a code) — so the panel never offers a button that can only
    fail."""
    try:
        choice, _display = folders()
    except NoWorkspaceError:
        return {"commit": {"ok": False, "reason": "no_repo"}, "pr": {"ok": False, "reason": "no_repo"}}
    out: dict[str, Any] = {}
    try:
        chat_actions.commit_guard(choice.path)
        pending = len(chat_actions.pending_files(choice.path))
        out["commit"] = {"ok": pending > 0, "reason": None if pending else "nothing_to_commit",
                         "files": pending}
    except chat_actions.Refused as e:
        out["commit"] = {"ok": False, "reason": e.reason}
    try:
        chat_actions.pr_guard(choice.path)
        out["pr"] = {"ok": True, "reason": None}
    except chat_actions.Refused as e:
        out["pr"] = {"ok": False, "reason": e.reason}
    return out


@router.post("/agents/{agent_id}/chat/revert")
async def post_chat_revert(
    agent_id: uuid.UUID,
    body: ChatRevertBody,
    request: Request,
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Puts one file this chat changed back to its state before the chat's
    edits (``chat_actions.revert_file``). Only a file in this chat's
    Changes list, only inside the chat's folder; refused — never
    overwritten — when the file changed since the chat's last edit
    (``changed_externally``). A repeat after success answers ``already``."""
    agent = await _load_agent_or_404(agent_id, session)
    audit = {**_actor(current_user, request), "path": body.path[:500]}
    if not body.confirm:
        return JSONResponse(status_code=400, content={"reason": "confirm_required"})
    if _agent_busy(agent_id):
        return JSONResponse(status_code=409, content={"reason": "agent_busy"})

    folders = await _chat_repo_picker(agent, session)
    resolved = await _resolve_transcript_path(agent_id, session)
    if isinstance(resolved, JSONResponse):
        return JSONResponse(status_code=404, content={"reason": "not_changed_by_chat"})
    _agent, tpath, adapter = resolved
    recorded = await _recorded_reverts(session, agent.id, tpath.stem)

    def _do() -> dict[str, Any]:
        with capture_texts():
            history = read_history(tpath, adapter, limit=_WHOLE_SESSION)
        try:
            cwd = adapter.session_cwd(tpath)
        except (OSError, ValueError):
            cwd = None
        found = chat_actions.collect_edits(history["events"], cwd, body.path)
        target, root = chat_actions.resolve_target(
            found.key, runtime=folders.runtime, workspace_root=folders.root,
            allowed_roots=_allowed_roots(folders))
        rec = recorded.get(found.key)
        if rec is not None and rec[1] == found.tool_calls:
            if chat_actions.sha256_text(chat_actions.read_current(target)) == rec[0]:
                return {"status": "already", "key": found.key, "toolCalls": found.tool_calls,
                        "edits": len(found.edits), "resultSha": rec[0]}
        result = chat_actions.revert_file(target, root, found.edits)
        return {**result, "key": found.key, "toolCalls": found.tool_calls, "edits": len(found.edits)}

    try:
        result = await asyncio.to_thread(_do)
    except chat_actions.Refused as e:
        await _audit(session, agent, "chat.action_refused", f"Revert refused: {body.path[:120]}",
                     {**audit, "action": "revert", "reason": e.reason}, severity="warning")
        return _refused(e)

    if result["status"] == "reverted":
        await _audit(session, agent, _REVERTED_EVENT, f"File reverted: {body.path[:120]}", {
            **audit, "session": tpath.stem, "key": result["key"], "method": result.get("method"),
            "deleted": result.get("deleted", False), "toolCalls": result["toolCalls"],
            "resultSha": result["resultSha"],
        })
    return {
        "status": result["status"],
        "path": body.path,
        "method": result.get("method"),
        "deleted": result.get("deleted", False),
        "edits": result["toolCalls"],
    }


async def _chat_repo_or_refuse(agent: Agent, session: AsyncSession) -> tuple[Path, "_ChatFolders"]:
    folders = await _chat_repo_picker(agent, session)

    def _pick() -> Path:
        try:
            choice, _display = folders()
        except NoWorkspaceError:
            raise chat_actions.Refused("no_repo", 404) from None
        return choice.path

    return await asyncio.to_thread(_pick), folders


async def _recent_user_messages(agent_id: uuid.UUID, session: AsyncSession) -> list[str]:
    """The chat's last few operator messages, for the LLM suggestion's
    intent context (``commit_llm``). Best effort: any resolution failure
    (no transcript, odd adapter, …) just loses that context — it never
    breaks the draft, which has a mechanical fallback regardless."""
    try:
        resolved = await _resolve_transcript_path(agent_id, session)
        if isinstance(resolved, JSONResponse):
            return []
        _agent, tpath, adapter = resolved

        def _read() -> list[str]:
            history = read_history(tpath, adapter, limit=_WHOLE_SESSION)
            return commit_llm.extract_user_messages(history["events"])

        return await asyncio.to_thread(_read)
    except Exception:  # noqa: BLE001 — best-effort context, never breaks the draft
        logger.warning("commit draft: could not read chat history for LLM context", exc_info=True)
        return []


@router.get("/agents/{agent_id}/chat/commit/draft")
async def get_chat_commit_draft(
    agent_id: uuid.UUID,
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """What a commit would take and a suggested message (editable in the
    confirmation sheet): ``{branch, files: [{path, status, additions,
    deletions}], message, source, mechanicalMessage?}``. ``message`` is the
    local model's suggestion (``commit_llm``) when it answered something
    usable in time; otherwise the deterministic mechanical message
    (``source: "fallback"``) — the sheet always has something to show and
    always lets the operator edit it. Read-only (the LLM call makes no
    change, just reads the diff)."""
    agent = await _load_agent_or_404(agent_id, session)
    try:
        repo, _folders = await _chat_repo_or_refuse(agent, session)

        def _draft() -> dict[str, Any]:
            branch = chat_actions.commit_guard(repo)
            files = chat_actions.pending_files(repo)
            return {"branch": branch, "files": files,
                    "message": chat_actions.suggest_commit_message(files), "source": "fallback"}

        draft = await asyncio.to_thread(_draft)
    except chat_actions.Refused as e:
        return _refused(e)

    if not draft["files"]:
        return draft

    diff_text = await asyncio.to_thread(chat_actions.diff_text_for_commit, repo, draft["files"])
    user_messages = await _recent_user_messages(agent_id, session)
    suggestion = await commit_llm.suggest_commit_message(
        branch=draft["branch"], files=draft["files"], diff_text=diff_text, user_messages=user_messages,
    )
    if suggestion:
        draft["mechanicalMessage"] = draft["message"]
        draft["message"] = suggestion
        draft["source"] = "llm"
    return draft


@router.post("/agents/{agent_id}/chat/commit")
async def post_chat_commit(
    agent_id: uuid.UUID,
    body: ChatCommitBody,
    request: Request,
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Commits every uncommitted change of the chat's repository with the
    operator's message. Local only — nothing is pushed."""
    agent = await _load_agent_or_404(agent_id, session)
    if not body.confirm:
        return JSONResponse(status_code=400, content={"reason": "confirm_required"})
    if _agent_busy(agent_id):
        return JSONResponse(status_code=409, content={"reason": "agent_busy"})
    audit = _actor(current_user, request)
    try:
        repo, _folders = await _chat_repo_or_refuse(agent, session)
        result = await asyncio.to_thread(chat_actions.commit_all, repo, body.message[:10_000])
    except chat_actions.Refused as e:
        await _audit(session, agent, "chat.action_refused", "Commit refused",
                     {**audit, "action": "commit", "reason": e.reason}, severity="warning")
        return _refused(e)
    if result["status"] == "committed":
        await _audit(session, agent, "chat.committed", f"Committed {result['sha']} on {result['branch']}", {
            **audit, "repo": repo.name, "branch": result["branch"], "sha": result["sha"],
            "subject": result.get("subject"),
        })
    return result


@router.get("/agents/{agent_id}/chat/pr/draft")
async def get_chat_pr_draft(
    agent_id: uuid.UUID,
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """What a pull request would be: ``{branch, base, title, ahead,
    uncommitted}`` (title = the newest commit's subject, editable).
    Read-only, local refs only."""
    agent = await _load_agent_or_404(agent_id, session)
    try:
        repo, _folders = await _chat_repo_or_refuse(agent, session)
        return await asyncio.to_thread(chat_actions.pr_guard, repo)
    except chat_actions.Refused as e:
        return _refused(e)


@router.post("/agents/{agent_id}/chat/pr")
async def post_chat_pr(
    agent_id: uuid.UUID,
    body: ChatPrBody,
    request: Request,
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Pushes the chat's branch (a normal push, never ``--force``, never
    the default branch) and opens a pull request into the default branch
    through ``GitService`` — the path MC's task flow uses. An open PR for
    the branch is returned instead of a second one."""
    agent = await _load_agent_or_404(agent_id, session)
    if not body.confirm:
        return JSONResponse(status_code=400, content={"reason": "confirm_required"})
    if not body.title.strip():
        return JSONResponse(status_code=400, content={"reason": "title_required"})
    if _agent_busy(agent_id):
        return JSONResponse(status_code=409, content={"reason": "agent_busy"})
    audit = _actor(current_user, request)
    from app.services.git_service import git_service  # lazy: dispatch import cycle

    try:
        repo, _folders = await _chat_repo_or_refuse(agent, session)
        plan = await asyncio.to_thread(chat_actions.pr_guard, repo)
        cwd = str(repo)
        try:
            await git_service.push_branch(cwd, plan["branch"])
        except RuntimeError as exc:
            raise chat_actions.Refused("push_failed", 502, detail=_redact_git_error(exc)) from None
        existing = await _open_pr_for_branch(git_service, cwd, plan["branch"])
        if existing:
            url, status = existing, "exists"
        else:
            pr_body = (body.body or "").strip() or "Opened from a Mission Control chat."
            try:
                url = await git_service.create_pr(cwd, title=body.title.strip()[:256],
                                                  body=pr_body[:20_000], base=plan["base"])
            except RuntimeError as exc:
                raise chat_actions.Refused("pr_failed", 502, detail=_redact_git_error(exc)) from None
            status = "opened"
    except chat_actions.Refused as e:
        await _audit(session, agent, "chat.action_refused", "Open PR refused",
                     {**audit, "action": "pr", "reason": e.reason}, severity="warning")
        return _refused(e)
    url = _first_url(url)
    await _audit(session, agent, "chat.pr_opened", f"PR {status}: {url}", {
        **audit, "repo": repo.name, "branch": plan["branch"], "base": plan["base"],
        "url": url, "status": status,
    })
    return {"status": status, "url": url, "branch": plan["branch"], "base": plan["base"]}


_URL_RE = re.compile(r"https://\S+")
_TOKEN_RE = re.compile(r"(https?://)[^/\s@]+@")


def _first_url(text: str) -> str:
    m = _URL_RE.search(text or "")
    return m.group(0) if m else (text or "").strip()


def _redact_git_error(exc: Exception) -> str:
    """git/gh's message without credentials embedded in a URL."""
    return _TOKEN_RE.sub(r"\1***@", str(exc))[:300]


async def _open_pr_for_branch(git_service: Any, cwd: str, branch: str) -> str | None:
    """The URL of an OPEN pull request for ``branch``, or ``None``."""
    try:
        out = await git_service._run_cmd(
            "gh", "pr", "list", "--head", branch, "--state", "open",
            "--json", "url", "--jq", ".[0].url // empty", cwd=cwd,
        )
    except RuntimeError:
        return None
    return out.strip() or None


async def _run_context_for(agent: Agent, session: AsyncSession) -> str | None:
    """The run-context block for this chat turn (``chat_run_context``), only
    where chat and task run are different sessions: the omp container's ACP
    chat (``acp-docker``). Hermes runs its tasks inside its chat; a TUI
    agent's chat types into the run's own pane. Best effort — a failing
    lookup costs the hint, never the operator's message (the server-side
    guard ``chat_session_guard`` holds without it)."""
    if headless_chat_kind(agent) != "acp-docker":
        return None
    try:
        return await chat_run_context.run_context(session, agent)
    except Exception:  # noqa: BLE001 — the message must still go out
        logger.warning("chat run context failed for %s", agent.slug, exc_info=True)
        return None


async def _resolve_control_chat(
    session: AsyncSession, user: Any, agent: Agent, chat_id: uuid.UUID | None
) -> tuple[str | None, JSONResponse | None]:
    """The chat a chat control acts on (``acp_chat_chats.resolve_chat``):
    ``(chat id or None for the agent's own chat, None)``, or ``(None, the
    refusal)`` — the one error mapping every chat route shares: 404
    ``chat_record_disabled``, 404 ``chat_not_found``, 409
    ``chat_harness_unsupported``. A control without a chat id acts on the
    agent's own chat, as before the chats slice."""
    try:
        return await acp_chat_chats.resolve_chat(session, user, agent, chat_id), None
    except acp_chat_chats.ChatRecordDisabledError:
        return None, JSONResponse(status_code=404, content={"reason": "chat_record_disabled"})
    except acp_chat_chats.ChatNotFoundError:
        return None, JSONResponse(status_code=404, content={"reason": "chat_not_found"})
    except acp_chat_chats.ChatHarnessUnsupportedError as e:
        return None, JSONResponse(status_code=409, content={"reason": "chat_harness_unsupported",
                                                            "harness": e.harness})


def _chat_kw(chat_id: str | None) -> dict[str, str]:
    """``chat_id`` for the service call only when a further chat is named:
    without one the call stays exactly what it was."""
    return {"chat_id": chat_id} if chat_id else {}


@router.post("/agents/{agent_id}/chat/input", status_code=204)
async def post_chat_input(
    agent_id: uuid.UUID,
    body: ChatInputBody,
    request: Request,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Types ``body.text`` into the agent's live session (tmux send-keys for
    cli-bridge agents, host-pty-bridge WS for Boss). 422 for empty/oversized
    text; 409 ``{"reason":"input_not_supported"}`` for host agents other than
    Boss (mirrors A2's runtime gating); 409 ``{"reason":"agent_starting"}``
    (docker only) when the pane never became ready within ``send_text``'s
    readiness gate — the CLI is still booting/loading plugins or a recycler
    respawn is mid-flight, and nothing was typed (see
    ``agent_chat_input._wait_for_send_readiness``). Headless (ACP) agents:
    409 ``{"reason":"acp_refused","error":code}`` when the chat daemon refused
    without putting a card into the chat itself. 409
    ``{"reason":"install_blocked","command":str}`` when the message's first
    slash command would install/modify a plugin, marketplace, MCP server or
    skill — the operator-approval-card flow for that does not exist yet
    (decided 12.10.2026), so chat refuses it outright rather than letting
    the agent's own CLI act on it unsupervised. A ``/new`` or ``/clear`` that
    became a new chat session is recorded as the activity event
    ``chat.session_reset`` with who sent it (incident 21.10.2026).

    Chats slices S2/S3, only while ``CHAT_RECORD_ENABLED`` is on
    (``acp_chat_chats``): ``chatId`` names a further chat of this agent,
    routed by the chat's harness — omp → the agent's chat daemon, Claude →
    that chat's own claude process (``claude_chat_runner``). 404
    ``chat_not_found`` for anything else, 409 ``{"reason":
    "chat_harness_unsupported","harness":h}`` for a chat on a harness this
    agent cannot run, 404 ``chat_record_disabled`` with the flag off; ``/new`` / ``/clear``
    answers 201 ``{"newChat": <chat>}`` — a further chat in the record,
    opened by the daemon on its first message — instead of a reset.

    ``messageId`` (headless agents, ADR-117 §5.2): the same id is delivered
    once. The answer is then 200 ``{"messageId", "duplicate", "delivery":
    {"state", "attempt", "reason"?} | null}`` instead of 204; a message that
    never reached the agent, or whose turn broke off, is delivered again
    under its id. ``delivery: null`` = the agent's image does not know ids.
    Agents without the ACP chat ignore the id (204)."""
    agent = await _load_agent_or_404(agent_id, session)

    if not body.text or not body.text.strip():
        raise HTTPException(status_code=422, detail="text must not be empty")
    if len(body.text) > _MAX_TEXT_LEN:
        raise HTTPException(
            status_code=422,
            detail=f"text too long (max {_MAX_TEXT_LEN} chars)",
        )
    if _DISALLOWED_CONTROL_CHARS.search(body.text):
        raise HTTPException(
            status_code=422, detail="text contains disallowed control characters"
        )

    # Chats slice S2 (``acp_chat_chats``): which chat the text goes to, and
    # ``/new`` as a further chat instead of a reset — both only while the
    # chat record is on; without it nothing below changes.
    chat_id, refused = await _resolve_control_chat(session, current_user, agent, body.chatId)
    if refused is not None:
        return refused
    made = await acp_chat_chats.new_chat_for_reset(session, current_user, agent, body.text)
    if made is not None:
        # The conversation it was typed in stays as it is — its own chat.
        new_chat, command = made
        # On record like every /new (incident 21.10.2026): who, and that it
        # became a further chat instead of a reset.
        _title, detail = chat_input_event(
            ChatReset(command=command, previous_session_id=None, queued=False),
            _actor(current_user, request),
        )
        detail = {**detail, "outcome": "new_chat", "new_chat_id": new_chat["id"],
                  "chat_id": chat_id}
        title = (f"{command} by {actor_label(detail)} opened a new chat — "
                 "the conversation it was typed in stays as it is")
        await _audit(session, agent, CHAT_SESSION_RESET_EVENT, title, detail)
        return JSONResponse(status_code=201, content={"newChat": new_chat})

    try:
        # The composer: the operator's own text — the only one a chat card
        # may offer to send again (headless agents; ignored elsewhere).
        reset = await send_text(
            agent, body.text, origin=ORIGIN_OPERATOR,
            context=await _run_context_for(agent, session), **_chat_kw(chat_id),
            **({"message_id": str(body.messageId)} if body.messageId else {}),
        )
    except InstallCommandBlockedError as e:
        return JSONResponse(
            status_code=409,
            content={"reason": "install_blocked", "command": e.command},
        )
    except SessionCommandBlockedError as e:
        # A further Claude chat: the command would move its claude off the
        # chat's pinned session (``claude_chat_runner.session_switch_command``).
        return JSONResponse(
            status_code=409,
            content={"reason": "session_command_blocked", "command": e.command},
        )
    except ChatPausedError:
        return JSONResponse(status_code=409, content={"reason": "chat_paused"})
    except InputNotSupportedError:
        return JSONResponse(status_code=409, content=_INPUT_NOT_SUPPORTED)
    except AgentStartingError:
        return JSONResponse(status_code=409, content=_AGENT_STARTING)
    except AgentBusyError:
        # Headless agents (ACP): the chat queues a message during a
        # running turn (``mode=queue``). ``busy`` only comes from
        # a daemon that does not know the queue (old image) —
        # a refusal, not a 500.
        return JSONResponse(status_code=409, content=_AGENT_BUSY)
    except AcpChatRefusedError as e:
        # A refusal from the chat daemon that it does NOT show as a card itself —
        # the composer must report it, otherwise the message would vanish without a trace.
        return JSONResponse(
            status_code=409, content={"reason": "acp_refused", "error": e.code}
        )
    except AcpChatUnreachableError as e:
        return _acp_unreachable(e)
    except BossDeliveryError as e:
        return _boss_delivery_failed(e)
    except ClaudeChatRunnerError as e:
        return _claude_chat_failed(agent, e)
    if isinstance(reset, MessageDelivery):
        return JSONResponse(status_code=200, content={
            "messageId": reset.message_id, "duplicate": reset.duplicate,
            "delivery": reset.delivery,
        })
    if reset is not None:
        title, detail = chat_input_event(reset, _actor(current_user, request))
        await _audit(session, agent, CHAT_SESSION_RESET_EVENT, title, detail)


@router.post("/agents/{agent_id}/chat/queue/clear")
async def post_chat_queue_clear(
    agent_id: uuid.UUID,
    body: ChatQueueClearBody | None = None,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Takes back the follow-up messages a headless (ACP) agent's chat daemon
    is holding behind the running turn: ``{"dropped": [text, ...]}``, oldest
    first, straight from the daemon — the composer puts them back into the
    input (withdraw, edit, Stop). 409 ``{"reason":"input_not_supported"}``
    for TUI agents (their CLI keeps its own queue, see ``/chat/keys``) and for
    an agent image without the op; 502 ``acp_unreachable`` when the daemon
    does not answer. ``chatId`` (optional body): a further chat's held
    messages, same routing and refusals as ``/chat/input``."""
    agent = await _load_agent_or_404(agent_id, session)
    chat_id, refused = await _resolve_control_chat(
        session, current_user, agent, body.chatId if body else None
    )
    if refused is not None:
        return refused
    try:
        dropped = await clear_queue(agent, **_chat_kw(chat_id))
    except InputNotSupportedError:
        return JSONResponse(status_code=409, content=_INPUT_NOT_SUPPORTED)
    except AcpChatUnreachableError as e:
        return _acp_unreachable(e)
    return {"dropped": dropped}


@router.post("/agents/{agent_id}/chat/attachment", status_code=201)
async def post_chat_attachment(
    agent_id: uuid.UUID,
    file: UploadFile = File(...),
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Accepts a file and returns the absolute path under which
    the agent can read it.

    Admin only, like the chat text itself (``POST .../chat/input``): an
    attachment is the file half of a chat message, so whoever may not send
    the message may not place files for the agent either.

    It is stored as an agent reference — the same store the
    Slack file ingest already uses (``reference_files.agent_id``, migration
    0172). That is not convenience but the reason the
    ownership kind exists at all: a file the operator sends top-level in the
    chat belongs to the AGENT and to no task. So it is
    deleted automatically with the agent (``delete_references_for(agent_id=…)`` in
    routers/agents.py) instead of lying around orphaned.

    The composer then appends the path to the message — the CLI reads the
    file itself. There is deliberately NO type restriction and no
    cap of 20 (operator decision 19.08.2026): whether an agent understands a file
    is its business, the UI only stores it. That is not dangerous
    — ``fs_service.read_stream`` always serves active content as a
    download, never inline.

    409 ``{"reason":"input_not_supported"}`` for agents that accept no
    chat text at all (host agents except Boss): there the
    file would only be disk space without a recipient. 413 if too large, 422 for an
    unusable or empty upload."""
    agent = await _load_agent_or_404(agent_id, session)

    if not can_receive_input(agent):
        return JSONResponse(status_code=409, content=_INPUT_NOT_SUPPORTED)

    contents = await file.read()
    if not contents:
        # Early and on its own: an empty file is not an ingest problem,
        # but a selection that helps nobody — the agent would get
        # a path to 0 bytes.
        raise HTTPException(status_code=422, detail="Die Datei ist leer.")

    try:
        ref = await store_reference(
            session,
            contents=contents,
            filename=file.filename or "",
            mime=file.content_type,
            agent_id=agent.id,
            uploaded_by="chat",
            # The two hurdles that do not fit a running chat.
            allowed_mimes=None,
            max_files=None,
        )
    except ReferenceTooLargeError as exc:
        # Too large is the only rejection the user could not see when
        # choosing — so it gets its own status, so
        # the UI can show it as a hint instead of an error. Own
        # error class instead of a text search: rewording the message must
        # never flip the status.
        raise HTTPException(status_code=413, detail=str(exc))
    except ReferenceIngestError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    return {
        "path": serialize_reference(ref)["abs_path"],
        "name": ref.original_name,
        "bytes": ref.size,
        "isImage": is_image_reference(ref.original_name),
        # Root + subpath straight from the store: the frontend fetches the bytes
        # via the files endpoint and would otherwise have to compute them back from the absolute path
        # (see ChatAttachmentTile.toFilesRef).
        "root": "references",
        "subpath": ref.rel_path,
    }


@router.post("/agents/{agent_id}/chat/keys", status_code=204)
async def post_chat_keys(
    agent_id: uuid.UUID,
    body: ChatKeysBody,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Sends a sequence of allowlisted control keys (Escape/Enter/Up/Down/
    digits/y/n) to the agent's live session. 422 on any non-allowlisted key;
    409 ``{"reason":"input_not_supported"}`` for host agents other than
    Boss. ``chatId``: a further chat (headless: its own ``cancel``; Claude:
    its own window), same routing and refusals as ``/chat/input``."""
    agent = await _load_agent_or_404(agent_id, session)

    if len(body.keys) > _MAX_KEYS_LEN:
        raise HTTPException(
            status_code=422,
            detail=f"too many keys (max {_MAX_KEYS_LEN} per request)",
        )

    chat_id, refused = await _resolve_control_chat(session, current_user, agent, body.chatId)
    if refused is not None:
        return refused
    try:
        await send_keys(agent, body.keys, **_chat_kw(chat_id))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except InputNotSupportedError:
        return JSONResponse(status_code=409, content=_INPUT_NOT_SUPPORTED)
    except AcpChatUnreachableError as e:
        return _acp_unreachable(e)
    except BossDeliveryError as e:
        return _boss_delivery_failed(e)


@router.get("/agents/{agent_id}/chat/effort")
async def get_chat_effort(
    agent_id: uuid.UUID,
    chat_id: uuid.UUID | None = Query(None, alias="chatId"),
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """The effort block of one chat (``effortLevels``, ``canSwitchEffort``,
    ``effort`` …, ``agent_chat_input.effort_capabilities``) — the same block
    the agent's own chat gets inside ``GET /chat/history``'s
    ``capabilities``. A further chat (chat record S2) has no such history
    route, so its composer reads its chip here: ``chatId`` = that chat's
    own level and levels, never the agent's. Without ``chatId`` (or with
    the agent's default chat id) = the agent's own chat. Refusals as every
    chat control: 404 ``chat_record_disabled`` / ``chat_not_found``, 409
    ``chat_harness_unsupported``."""
    agent = await _load_agent_or_404(agent_id, session)
    resolved, refused = await _resolve_control_chat(session, current_user, agent, chat_id)
    if refused is not None:
        return refused
    return await effort_capabilities(agent, **_chat_kw(resolved))


@router.post("/agents/{agent_id}/chat/effort", status_code=204)
async def post_chat_effort(
    agent_id: uuid.UUID,
    body: ChatEffortBody,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Switches the agent's effort level via ``/effort <level>`` (v1:
    cli-bridge/docker agents only — Boss and every other host agent get 409
    ``{"reason":"input_not_supported"}``, no pane probe exists for them).
    422 on a non-allowlisted level; 409 ``{"reason":"agent_busy"}`` when the
    pane shows a working turn or an open permission prompt (refused before
    touching the TUI at all — Escape is this app's INTERRUPT key, not a
    neutral cleanup, wave-review I-1); 409
    ``{"reason":"effort_switch_rejected","message":str}`` when the CLI
    EXPLICITLY declined the switch (its own ``"Kept effort level as <X>"``
    wording, live-verified on Davinci — see
    ``agent_chat_input.EffortSwitchRejectedError``'s docstring) — the CLI's
    own message is included so the UI can show the operator WHY, distinct
    from 409 ``{"reason":"effort_switch_failed"}`` when verification simply
    timed out with no explicit answer either way (see
    ``agent_chat_input.set_effort``).

    NOTE (Phase-0 discovery, empirically verified): this also changes the
    agent's PERSISTED default effort level in its ``settings.json`` — Claude
    Code 2.1.233 has no way to change effort session-only, not even via the
    ``/model`` picker's "s" option (which does correctly scope a MODEL
    choice to the session, just not effort). Every chat-triggered effort
    switch is a durable change to what a fresh session for this agent starts
    at, until switched again.

    ``chatId``: a further chat — headless agents switch that chat's own
    session; any other agent answers 409 ``input_not_supported``. Same
    routing and refusals as ``/chat/input``."""
    agent = await _load_agent_or_404(agent_id, session)

    chat_id, refused = await _resolve_control_chat(session, current_user, agent, body.chatId)
    if refused is not None:
        return refused
    try:
        await set_effort(agent, body.level, **_chat_kw(chat_id))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except InputNotSupportedError:
        return JSONResponse(status_code=409, content=_INPUT_NOT_SUPPORTED)
    except AgentBusyError:
        return JSONResponse(status_code=409, content=_AGENT_BUSY)
    except EffortSwitchRejectedError as e:
        return JSONResponse(
            status_code=409,
            content={"reason": "effort_switch_rejected", "message": e.cli_message},
        )
    except EffortSwitchFailedError:
        return JSONResponse(status_code=409, content=_EFFORT_SWITCH_FAILED)
    except AcpChatUnreachableError as e:
        return _acp_unreachable(e)
    except BossDeliveryError as e:
        return _boss_delivery_failed(e)


@router.post("/agents/{agent_id}/chat/elicitation/{elicitation_id}")
async def post_chat_elicitation_answer(
    agent_id: uuid.UUID,
    elicitation_id: str,
    body: ChatElicitationAnswerBody,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Answers a question card (chat package P3) of a headless (ACP) agent:
    ``action`` = ``accept`` (with ``content``) | ``decline`` | ``cancel``.
    Same operator gate as every other chat control (admin role). 200
    ``{"status": "answered"|"declined"|"cancelled", "stopped": bool}``
    (``stopped``: cancel on omp's plan approval also stopped the turn —
    there a plain cancel means "keep planning"); 422 for a malformed id
    or an answer that does not fit the question; 409
    ``{"reason":"elicitation_not_pending"}`` when the card is no longer open
    (answered elsewhere, its turn ended, the chat daemon restarted); 409
    ``input_not_supported`` for agents without an ACP chat (or an image
    without the op); 409 ``question_changed`` when the card shows something
    else than ``question`` names, or a permission is to be allowed without
    it. When nobody could compare, a permission is refused (``question_changed``,
    or 503 ``not_stored``), and any other answer goes to the agent; 502
    ``acp_unreachable`` when the daemon does not
    answer. ``chatId``: the further chat the card belongs to — its own
    session holds the question; same routing and refusals as
    ``/chat/input``."""
    agent = await _load_agent_or_404(agent_id, session)
    if not _ELICITATION_ID_RE.match(elicitation_id):
        raise HTTPException(status_code=422, detail="malformed elicitation id")
    if body.content is not None and len(
        json.dumps(body.content, ensure_ascii=False)
    ) > _MAX_ELICITATION_CONTENT_BYTES:
        raise HTTPException(status_code=422, detail="answer too large")

    chat_id, refused = await _resolve_control_chat(session, current_user, agent, body.chatId)
    if refused is not None:
        return refused
    try:
        outcome = await answer_elicitation(
            agent, elicitation_id, body.action, body.content, seen=body.question,
            # The chat core is beside this view: a fault of it takes nothing away
            # here. For a plan the agent's program compares the file itself.
            if_known=True, **_chat_kw(chat_id)
        )
    except chat_place.Refused as e:
        return JSONResponse(status_code=e.status, content={"reason": e.reason})
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except ElicitationNotPendingError:
        return JSONResponse(status_code=409, content={"reason": "elicitation_not_pending"})
    except InputNotSupportedError:
        return JSONResponse(status_code=409, content=_INPUT_NOT_SUPPORTED)
    except AgentStartingError:
        return JSONResponse(status_code=409, content=_AGENT_STARTING)
    except AgentBusyError:
        return JSONResponse(status_code=409, content=_AGENT_BUSY)
    except AcpChatRefusedError as e:
        return JSONResponse(status_code=409, content={"reason": "acp_refused", "error": e.code})
    except AcpChatUnreachableError as e:
        return _acp_unreachable(e)
    return outcome


@router.post("/agents/{agent_id}/chat/mode", status_code=204)
async def post_chat_mode(
    agent_id: uuid.UUID,
    body: ChatModeBody,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Switches a headless (ACP) agent's session mode (chat package P3:
    ``plan`` / ``default``) through ``config id=mode``. Only modes the agent
    itself reports in ``capabilities.modeOptions``: 422 for any other value,
    409 ``input_not_supported`` when the agent reports no mode switch, 409
    ``question_open`` while a question card is open, 409 ``agent_busy``
    while a turn runs (switching then left an open plan question
    unanswered — live 13.10.2026), 409 ``acp_refused`` when the agent
    declined (the chat shows its own error card), 502 ``acp_unreachable``
    when the daemon does not answer. ``chatId``: a further chat's own
    session, same routing and refusals as ``/chat/input``."""
    agent = await _load_agent_or_404(agent_id, session)
    chat_id, refused = await _resolve_control_chat(session, current_user, agent, body.chatId)
    if refused is not None:
        return refused
    try:
        await set_mode(agent, body.mode, **_chat_kw(chat_id))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except QuestionOpenError:
        return JSONResponse(status_code=409, content={"reason": "question_open"})
    except AgentBusyError:
        return JSONResponse(status_code=409, content=_AGENT_BUSY)
    except InputNotSupportedError:
        return JSONResponse(status_code=409, content=_INPUT_NOT_SUPPORTED)
    except AcpChatRefusedError as e:
        return JSONResponse(status_code=409, content={"reason": "acp_refused", "error": e.code})
    except AcpChatUnreachableError as e:
        return _acp_unreachable(e)
