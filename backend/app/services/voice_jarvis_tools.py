"""Jarvis's read tools (ADR-115 PR 2) — what the live voice may read in MC.

A Jarvis call has no agent. When its realtime model calls a tool, the
browser relays only the call reference, the tool name and the arguments to
``POST /api/v1/voice/live/jarvis/tool``; the tool runs HERE, in-process,
through the read services of ADR-115 PR 1 (``board_reads``, ``chat_reads``,
``box_status``). Never over HTTP, never with an agent token, never a write.

The catalog (``egress_proxy/tool_catalogs/voice.jarvis.json``) is the one
list: each tool's area (the read switch that offers it) and the agent read
routes whose service bodies it calls. ``tests/test_voice_jarvis_catalog.py``
holds the catalog, :data:`SCHEMAS`, :data:`_RUNNERS` and the browser's tool
names (``frontend-v2/.../tools.ts``) equal, and the routes to a subset of the
sealed reader's allowlist plus the three chat read routes.

Every result is voice-sized and framed (ADR-115 §5, ADR-110 §5):
``{source, trust, text, shown, total}`` — each line masked, neutralised and
cut to :data:`ITEM_MAX_CHARS`, the whole text at most
:data:`RESULT_MAX_CHARS`, and "N of M" kept so the voice can say how much it
did not read. Everything is bound to the call's board: a task, project or
chat outside it answers like one that does not exist. Ambiguous names return
candidates — the voice asks back, it never guesses (ADR-115 §2).
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, ValidationError
from sqlmodel.ext.asyncio.session import AsyncSession

from app.services import board_reads, chat_reads
from app.services.jarvis_switches import AREAS, READ_SWITCHES

CATALOG_PATH = Path(__file__).resolve().parents[1] / "egress_proxy" / "tool_catalogs" / "voice.jarvis.json"

#: The frame every result carries (the chat reads' wording, ADR-110 §5).
TRUST = chat_reads.TRUST
#: One line (a task, a message, a deliverable's text) after masking.
ITEM_MAX_CHARS = 1500
#: The whole text of one result.
RESULT_MAX_CHARS = 6000
#: All results of one call together. Read results are input tokens the
#: operator pays for (ADR-115 §1); a call that reads this much is a loop.
CALL_RESULT_MAX_CHARS = 60_000
#: Per call, tool and minute (the ``RATE_LIMITS`` pattern of the agent mic).
RATE_PER_TOOL = 12
#: Candidates named back when a name matches several things.
CANDIDATES_MAX = 5


@dataclass(frozen=True)
class JarvisTool:
    name: str
    area: str
    switch: str | None
    routes: tuple[str, ...]


class CatalogError(ValueError):
    pass


@lru_cache(maxsize=1)
def load_catalog() -> tuple[JarvisTool, ...]:
    doc = json.loads(CATALOG_PATH.read_text())
    tools: list[JarvisTool] = []
    for raw in doc["tools"]:
        tool = JarvisTool(
            name=raw["name"],
            area=raw["area"],
            switch=raw.get("switch"),
            routes=tuple(raw["routes"]),
        )
        if tool.area not in AREAS or (tool.switch is not None and tool.switch not in READ_SWITCHES):
            raise CatalogError(f"unknown area or switch for {tool.name}")
        if not tool.routes or any(not r.startswith("GET /") for r in tool.routes):
            raise CatalogError(f"{tool.name}: reads only")
        tools.append(tool)
    if len({t.name for t in tools}) != len(tools):
        raise CatalogError("duplicate tool name")
    return tuple(tools)


def tool_names() -> tuple[str, ...]:
    return tuple(t.name for t in load_catalog())


def get_tool(name: str) -> JarvisTool | None:
    return next((t for t in load_catalog() if t.name == name), None)


def allowed(tool: JarvisTool, grants: frozenset[str]) -> bool:
    """The tool's area is on, and its own switch too when it has one."""
    return tool.area in grants and (tool.switch is None or tool.switch in grants)


def areas_with_tools() -> frozenset[str]:
    return frozenset(t.area for t in load_catalog())


# ── what OpenAI sees ────────────────────────────────────────────────────

_TASK_STATUS = ["inbox", "in_progress", "review", "done", "blocked", "failed"]
_NO_ARGS: dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}


def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        out["required"] = required
    return out


_TASK_REF = {"type": "string", "description": "The task: its id (or the first 8 characters), or words of its title."}

SCHEMAS: dict[str, dict[str, Any]] = {
    "find_tasks": {
        "description": "Tasks on the active board, newest first, with how many there are in total (N of M) and per status.",
        "parameters": _obj({
            "status": {"type": "string", "enum": _TASK_STATUS},
            "assignee": {"type": "string", "description": "An agent's name."},
            "since_days": {"type": "integer", "minimum": 1, "maximum": 90, "description": "Only tasks changed in the last N days."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 10},
        }),
    },
    "task_checklist": {
        "description": "The checklist (steps and their state) of one task.",
        "parameters": _obj({"task": _TASK_REF}, ["task"]),
    },
    "task_results": {
        "description": "The results (deliverables) of one task. With 'result' it reads that result's text.",
        "parameters": _obj({
            "task": _TASK_REF,
            "result": {"type": "string", "description": "Optional: the result's id or words of its title."},
        }, ["task"]),
    },
    "list_projects": {
        "description": "Projects on the active board with their task progress.",
        "parameters": _NO_ARGS,
    },
    "get_project": {
        "description": "One project with its phases and task counts.",
        "parameters": _obj({"project": {"type": "string", "description": "The project's name or id."}}, ["project"]),
    },
    "list_agents": {
        "description": "The agents on the active board: role, state, paused or active.",
        "parameters": _NO_ARGS,
    },
    "list_chats": {
        "description": "The chats of the board's agents, newest activity first.",
        "parameters": _obj({"agent": {"type": "string", "description": "Optional: only this agent's chats."}}),
    },
    "search_chats": {
        "description": "Search the words of the chats of the board's agents; returns the best message per chat.",
        "parameters": _obj({"query": {"type": "string"}}, ["query"]),
    },
    "chat_messages": {
        "description": "The newest messages of one chat.",
        "parameters": _obj({
            "chat": {"type": "string", "description": "The chat's id or words of its title."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
        }, ["chat"]),
    },
    "box_status": {
        "description": "The GPU boxes: which models run, whether each serves, running requests, and whether a box is free.",
        "parameters": _NO_ARGS,
    },
}


def openai_tools(grants: frozenset[str]) -> list[dict[str, Any]]:
    """The session's tool list: only tools of switched-on areas."""
    return [
        {"type": "function", "name": t.name, **SCHEMAS[t.name]}
        for t in load_catalog()
        if allowed(t, grants)
    ]


# ── results ─────────────────────────────────────────────────────────────


class ReadError(Exception):
    """Data-level answer the voice must say, not an HTTP failure: nothing
    found, several matches (``candidates``), or bad arguments."""

    def __init__(self, reason: str, say: str, candidates: list[str] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.say = say
        self.candidates = candidates or []

    def output(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": self.reason, "say": self.say}
        if self.candidates:
            out["candidates"] = self.candidates
        return out


def _clean(text: Any, limit: int = ITEM_MAX_CHARS) -> str:
    return chat_reads.clean_text(text, limit)[0] if isinstance(text, str) else ""


def frame(source: str, lines: list[str], total: int | None = None, **extra: Any) -> dict[str, Any]:
    """Masked, neutralised, cut lines in the frame; stops before the text
    passes :data:`RESULT_MAX_CHARS` and keeps "N of M"."""
    kept: list[str] = []
    size = 0
    for line in lines:
        clean = _clean(line)
        if not clean:
            continue
        if kept and size + len(clean) + 1 > RESULT_MAX_CHARS:
            break
        kept.append(clean[:RESULT_MAX_CHARS])
        size += len(clean) + 1
    total = len(lines) if total is None else total
    out: dict[str, Any] = {"source": source, "trust": TRUST, "text": "\n".join(kept), "shown": len(kept), "total": total}
    if len(kept) < total:
        out["note"] = f"Showing {len(kept)} of {total}. Say so; do not guess the rest."
    if not kept:
        out["note"] = "Nothing found. Say so plainly; do not invent anything."
    out.update(extra)
    return out


def _candidates(labels: list[str]) -> list[str]:
    return [_clean(label, 120) for label in labels[:CANDIDATES_MAX]]


def _ambiguous(kind: str, labels: list[str]) -> ReadError:
    return ReadError(
        "ambiguous",
        f"Several {kind}s match. Read the candidates to the operator and ask which one they mean. Do not pick one.",
        _candidates(labels),
    )


def _not_found(kind: str) -> ReadError:
    return ReadError("not_found", f"No {kind} on this board matches. Ask the operator which {kind} they mean.")


def _http(exc: HTTPException) -> ReadError:
    detail = exc.detail if isinstance(exc.detail, str) else "not found"
    reason = "ambiguous" if exc.status_code == 409 else "not_found"
    return ReadError(reason, _clean(detail, 300) + ". Ask the operator; do not guess.")


_HEXISH = re.compile(r"[0-9a-fA-F-]{6,36}")


def _words_match(ref: str, text: str | None) -> bool:
    words = ref.casefold().split()
    hay = (text or "").casefold()
    return bool(words) and all(w in hay for w in words)


def _pick(ref: str, rows: list[dict[str, Any]], label: str, kind: str) -> dict[str, Any]:
    """One row by id prefix, exact name, or all title words; else ask back."""
    ref = ref.strip()
    if not ref:
        raise _not_found(kind)
    if _HEXISH.fullmatch(ref):
        hits = [r for r in rows if str(r["id"]).startswith(ref.lower())]
        if hits:
            rows = hits
            if len(hits) == 1:
                return hits[0]
    exact = [r for r in rows if (r.get(label) or "").casefold() == ref.casefold()]
    if len(exact) == 1:
        return exact[0]
    hits = [r for r in rows if _words_match(ref, r.get(label))]
    if not hits:
        raise _not_found(kind)
    if len(hits) > 1:
        raise _ambiguous(kind, [f"{r['id'][:8]} · {r.get(label) or ''}" for r in hits])
    return hits[0]


def _short(ts: str | None) -> str:
    return (ts or "")[:16].replace("T", " ")


# ── arguments ───────────────────────────────────────────────────────────


class _Args(BaseModel):
    model_config = {"extra": "forbid"}


class FindTasksArgs(_Args):
    status: Literal["inbox", "in_progress", "review", "done", "blocked", "failed"] | None = None
    assignee: str | None = Field(default=None, max_length=80)
    since_days: int | None = Field(default=None, ge=1, le=90)
    limit: int = Field(default=5, ge=1, le=10)


class TaskArgs(_Args):
    task: str = Field(min_length=1, max_length=200)


class TaskResultsArgs(TaskArgs):
    result: str | None = Field(default=None, max_length=200)


class ProjectArgs(_Args):
    project: str = Field(min_length=1, max_length=200)


class ListChatsArgs(_Args):
    agent: str | None = Field(default=None, max_length=80)


class SearchChatsArgs(_Args):
    query: str = Field(min_length=2, max_length=200)


class ChatMessagesArgs(_Args):
    chat: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=10, ge=1, le=20)


class NoArgs(_Args):
    pass


# ── the tools ───────────────────────────────────────────────────────────

Runner = Callable[[AsyncSession, uuid.UUID, Any], Awaitable[dict[str, Any]]]


async def _board_tasks(session: AsyncSession, board_id: uuid.UUID) -> list[dict[str, Any]]:
    return await board_reads.list_tasks(session, board_id, limit=200)


async def _task(session: AsyncSession, board_id: uuid.UUID, ref: str) -> dict[str, Any]:
    ref = ref.strip()
    if _HEXISH.fullmatch(ref):
        hits = await board_reads.list_tasks(session, board_id, id_prefix=ref.lower(), limit=CANDIDATES_MAX + 1)
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise _ambiguous("task", [f"{t['id'][:8]} · {t['title']}" for t in hits])
    return _pick(ref, await _board_tasks(session, board_id), "title", "task")


async def find_tasks(session: AsyncSession, board_id: uuid.UUID, args: FindTasksArgs) -> dict[str, Any]:
    since = datetime.now(timezone.utc) - timedelta(days=args.since_days) if args.since_days else None
    try:
        rows = await board_reads.list_tasks(
            session, board_id, status_filter=args.status, since=since, assignee=args.assignee, limit=args.limit
        )
        counts = await board_reads.task_counts(session, board_id, since=since, assignee=args.assignee)
    except HTTPException as exc:
        raise _http(exc) from None
    by_status = counts["by_status"]
    total = by_status.get(args.status, 0) if args.status else counts["total"]
    lines = [
        " · ".join(
            part
            for part in (
                t["id"][:8],
                t["title"],
                t["status"],
                t["priority"],
                t.get("assigned_agent_name") or "unassigned",
                t.get("project_name") or "",
                f"updated {_short(t.get('updated_at'))}",
            )
            if part
        )
        for t in rows
    ]
    return frame("tasks", lines, total, by_status=by_status)


async def task_checklist(session: AsyncSession, board_id: uuid.UUID, args: TaskArgs) -> dict[str, Any]:
    task = await _task(session, board_id, args.task)
    items = await board_reads.task_checklist(session, board_id, uuid.UUID(task["id"]))
    lines = [f"{i + 1}. {item.title} · {item.status}" for i, item in enumerate(items)]
    done = sum(1 for item in items if item.status == "done")
    return frame(f"checklist of task {task['id'][:8]} · {task['title']}", lines, len(items), done=done)


async def task_results(session: AsyncSession, board_id: uuid.UUID, args: TaskResultsArgs) -> dict[str, Any]:
    task = await _task(session, board_id, args.task)
    task_id = uuid.UUID(task["id"])
    rows = await board_reads.list_deliverables(session, board_id, task_id)
    source = f"results of task {task['id'][:8]} · {task['title']}"
    if not args.result:
        lines = [
            f"{d['id'][:8]} · {d.get('title') or ''} · {d.get('deliverable_type') or ''} · {d.get('content_length', 0)} characters"
            for d in rows
        ]
        return frame(source, lines)
    pick = _pick(args.result, rows, "title", "result")
    body = await board_reads.deliverable_text(session, board_id, task_id, uuid.UUID(pick["id"]), sealed=True)
    return frame(
        f"{source} · {body['source']['title']}",
        [body["text"]],
        1,
        total_chars=body["total_chars"],
        truncated=bool(body["truncated"] or len(body["text"]) > ITEM_MAX_CHARS),
    )


async def list_projects(session: AsyncSession, board_id: uuid.UUID, _args: NoArgs) -> dict[str, Any]:
    rows = await board_reads.list_projects(session, board_id)
    lines = [
        f"{p['name']} · {p['status']} · {p['task_counts']['done']} of {p['task_counts']['total']} tasks done"
        for p in rows
    ]
    return frame("projects", lines)


async def get_project(session: AsyncSession, board_id: uuid.UUID, args: ProjectArgs) -> dict[str, Any]:
    pick = _pick(args.project, await board_reads.list_projects(session, board_id), "name", "project")
    project = await board_reads.get_project_row(session, uuid.UUID(pick["id"]))
    if project.board_id != board_id:
        raise _not_found("project")
    detail = await board_reads.project_detail(session, project)
    counts = detail["task_counts"]
    lines = [
        f"{detail['name']} · {detail['status']} · {counts['done']} of {counts['total']} tasks done",
        *(f"phase {ph['order']}: {ph['title']} · {ph['status']}" for ph in detail["phases"]),
    ]
    if detail.get("description"):
        lines.insert(1, detail["description"])
    return frame(f"project {detail['name']}", lines, by_status=counts["by_status"])


async def list_agents(session: AsyncSession, board_id: uuid.UUID, _args: NoArgs) -> dict[str, Any]:
    rows = await board_reads.list_board_agents(session, board_id)
    lines = [
        " · ".join(
            part
            for part in (
                a["name"],
                a.get("role") or "",
                "lead" if a.get("is_board_lead") else "",
                "archived" if a.get("archived") else f"{a.get('status') or 'unknown'}, {a.get('operational_mode') or 'active'}",
            )
            if part
        )
        for a in rows
    ]
    return frame("agents", lines)


async def _board_agents(session: AsyncSession, board_id: uuid.UUID) -> dict[str, str]:
    return {a["id"]: a["name"] for a in await board_reads.list_board_agents(session, board_id)}


async def _board_chats(session: AsyncSession, board_id: uuid.UUID) -> list[dict[str, Any]]:
    agents = await _board_agents(session, board_id)
    listed = await chat_reads.list_chats(session, limit=200)
    return [
        {**c, "title": c.get("title") or "", "agentName": agents[c["agentId"]]}
        for c in listed["chats"]
        if c.get("agentId") in agents
    ]


async def list_chats(session: AsyncSession, board_id: uuid.UUID, args: ListChatsArgs) -> dict[str, Any]:
    chats = await _board_chats(session, board_id)
    if args.agent:
        agents = [{"id": c["agentId"], "name": c["agentName"]} for c in chats]
        unique = list({a["id"]: a for a in agents}.values())
        who = _pick(args.agent, unique, "name", "agent")
        chats = [c for c in chats if c["agentId"] == who["id"]]
    lines = [
        f"{c['id'][:8]} · {c['title'] or 'untitled'} · {c['agentName']} · last {_short(c.get('lastActivityAt'))}"
        for c in chats
    ]
    return frame("chats", lines)


async def search_chats(session: AsyncSession, board_id: uuid.UUID, args: SearchChatsArgs) -> dict[str, Any]:
    agents = await _board_agents(session, board_id)
    found = await chat_reads.search_chats(session, args.query, limit=20)
    lines = [
        f"{it['source'].get('chatTitle') or 'chat'} · {agents[it['source']['agentId']]} · "
        f"{it['source'].get('role')} {_short(it['source'].get('ts'))}: {it['text']}"
        for it in found["items"]
        if it["source"].get("agentId") in agents
    ]
    return frame(f"chat search: {args.query}", lines)


async def chat_messages(session: AsyncSession, board_id: uuid.UUID, args: ChatMessagesArgs) -> dict[str, Any]:
    pick = _pick(args.chat, await _board_chats(session, board_id), "title", "chat")
    page = await chat_reads.chat_messages(session, uuid.UUID(pick["id"]), limit=args.limit)
    lines = [f"{it['source'].get('role')} {_short(it['source'].get('ts'))}: {it['text']}" for it in page["items"]]
    return frame(
        f"chat {pick['title'] or pick['id'][:8]} · {pick['agentName']}",
        lines,
        older_messages=bool(page["hasMore"]),
    )


async def box_status(session: AsyncSession, _board_id: uuid.UUID, _args: NoArgs) -> dict[str, Any]:
    from app.services.box_status import read_box_status

    data = await read_box_status(session)
    lines = []
    for box in data["boxes"]:
        engines = "; ".join(
            f"{rt.get('display_name') or rt['slug']} ({rt.get('role')}): {rt.get('served_model') or rt.get('model') or 'no model'}, "
            f"{rt.get('engine')}, {rt.get('running_requests') if rt.get('running_requests') is not None else 'unknown'} running requests"
            for rt in box["runtimes"]
        )
        reasons = ", ".join(box.get("reasons") or [])
        lines.append(
            f"{box.get('display_name') or box['slug']}: {box['verdict']}"
            + (f" ({reasons})" if reasons else "")
            + f" · auto recovery {'on' if box.get('auto_recovery') else 'off'} · {engines}"
        )
    return frame("boxes", lines)


_RUNNERS: dict[str, tuple[type[_Args], Runner]] = {
    "find_tasks": (FindTasksArgs, find_tasks),
    "task_checklist": (TaskArgs, task_checklist),
    "task_results": (TaskResultsArgs, task_results),
    "list_projects": (NoArgs, list_projects),
    "get_project": (ProjectArgs, get_project),
    "list_agents": (NoArgs, list_agents),
    "list_chats": (ListChatsArgs, list_chats),
    "search_chats": (SearchChatsArgs, search_chats),
    "chat_messages": (ChatMessagesArgs, chat_messages),
    "box_status": (NoArgs, box_status),
}


def runner_names() -> frozenset[str]:
    return frozenset(_RUNNERS)


async def run(session: AsyncSession, board_id: uuid.UUID, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Runs one read. The caller has checked the call, the switch and the
    budget. Data answers (nothing found, ask back) come back as output."""
    model, runner = _RUNNERS[name]
    try:
        args = model.model_validate(arguments or {})
    except ValidationError:
        return ReadError("bad_arguments", "The arguments were not valid. Ask the operator again.").output()
    try:
        return await runner(session, board_id, args)
    except ReadError as exc:
        return exc.output()
    except HTTPException as exc:
        return _http(exc).output()
