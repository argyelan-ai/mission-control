"""Provider-neutral Jarvis tools (ADR-061).

Each tool is a ``ToolSpec``: name, description, JSON schema of the parameters,
an async handler and the set of channels on which it is available.

The handler always receives ``(client, channel, **kwargs)``:
- ``client`` — an object with the ``mc_client`` coroutines (create_task,
  vault_search, voice_display, ...). In production this is the module
  ``jarvis_core.mc_client``; in tests a mock.
- ``channel`` — the active ``Channel``; handlers degrade their behaviour
  based on ``channel.supports_cards`` / ``supports_graph_highlight``.

The voice wrappers (LiveKit ``@function_tool`` in ``voice_worker/main.py``) and the
text ``JarvisBrain`` (Telegram) call the same handlers — a single source
of tool truth for all channels.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from jarvis_core.channels import Channel

logger = logging.getLogger("jarvis_core.tools")

Handler = Callable[..., Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class ToolSpec:
    """A channel-agnostic tool definition."""

    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema (OpenAI function-tool "parameters")
    handler: Handler
    #: Channel names on which this tool is offered. Empty = all.
    channels: frozenset[str] = field(default_factory=frozenset)
    #: Optional feature gate. If it returns False, the tool is neither offered in
    #: the schema nor dispatched (env-based, evaluated per call). None
    #: = always active. Example: ask_frontier behind JARVIS_FRONTIER_ENABLED.
    enabled: Callable[[], bool] | None = None

    def available_on(self, channel: Channel) -> bool:
        return not self.channels or channel.name in self.channels

    def is_enabled(self) -> bool:
        return self.enabled is None or self.enabled()


# ────────────────────────────────────────────────────────────────────────
# Handler
# ────────────────────────────────────────────────────────────────────────


async def _create_task(
    client,
    channel: Channel,
    title: str,
    description: str = "",
    assigned_agent_name: str | None = None,
    priority: str = "medium",
) -> dict:
    logger.info("Tool: create_task(title=%r, assignee=%s, prio=%s)", title, assigned_agent_name, priority)
    try:
        return await client.create_task(title, description, assigned_agent_name, priority)
    except Exception as e:
        logger.exception("create_task failed")
        return {"ok": False, "error": str(e)}


async def _dispatch_to_agent(
    client,
    channel: Channel,
    agent_name: str,
    instruction: str,
    priority: str = "medium",
) -> dict:
    logger.info("Tool: dispatch_to_agent(agent=%r, prio=%s)", agent_name, priority)
    # Minimum quality: an agent starts IMMEDIATELY — an instruction that is too thin leads
    # to wasted work. Catch it before dispatch and let Jarvis ask back.
    if len((instruction or "").strip()) < 50:
        return {
            "ok": False,
            "reason": "instruction_too_thin",
            "message": (
                "The job is too thinly described to hand out directly. "
                "Ask for a bit more detail on what the agent should do."
            ),
        }
    try:
        return await client.dispatch_to_agent(agent_name, instruction, priority)
    except Exception as e:
        logger.exception("dispatch_to_agent failed")
        return {"ok": False, "error": str(e)}


def _frontier_tool_enabled() -> bool:
    """Feature gate for the ask_frontier tool (lazy import — jarvis_core.frontier
    reads JARVIS_FRONTIER_ENABLED from the environment)."""
    from jarvis_core import frontier
    return frontier.is_tool_enabled()


async def _ask_frontier(
    client,
    channel: Channel,
    question: str,
    context_hint: str | None = None,
) -> dict:
    # Frontier delegation needs no MC client — it goes straight to OpenAI
    # (API key + model from the environment, like brain/transcribe). The client
    # parameter stays only so the handler signature is uniform.
    logger.info("Tool: ask_frontier(len=%d, hint=%s)", len(question or ""), bool(context_hint))
    try:
        from jarvis_core import frontier
        return await frontier.ask_frontier(question, context_hint)
    except Exception as e:
        logger.exception("ask_frontier failed")
        return {"ok": False, "error": str(e)}


async def _list_open_tasks(client, channel: Channel) -> dict:
    logger.info("Tool: list_open_tasks")
    try:
        return await client.list_open_tasks()
    except Exception as e:
        logger.exception("list_open_tasks failed")
        return {"ok": False, "error": str(e)}


async def _list_tasks(
    client, channel: Channel, status: str | None = None, limit: int = 10
) -> dict:
    logger.info("Tool: list_tasks(status=%s, limit=%s)", status, limit)
    try:
        return await client.list_tasks(status=status, limit=limit)
    except Exception as e:
        logger.exception("list_tasks failed")
        return {"ok": False, "error": str(e)}


async def _resolve_task(client, query: str) -> dict | None:
    """Finds a task by title substring — open first, then completed.

    The order is intentional: if the operator asks for "the briefing", they
    usually mean the current one. Only when nothing open matches is done
    searched (that is where the results live).
    """
    q = (query or "").strip().lower()
    if not q:
        return None
    for status in (None, "done", "failed"):
        resp = await client.list_tasks(status=status, limit=50)
        for t in resp.get("tasks") or []:
            if q in (t.get("title") or "").lower():
                return t
    return None


async def _get_task_result(client, channel: Channel, query: str) -> dict:
    logger.info("Tool: get_task_result(q=%r)", query)
    try:
        task = await _resolve_task(client, query)
        if task is None:
            return {"ok": False, "reason": "nothing_found", "query": query}

        deliv = await client.get_deliverables(task["id"], include_content=True)
        items = deliv.get("deliverables") or []
        if not items:
            return {
                "ok": True,
                "reason": "no_deliverables",
                "task": task,
                "message": "The task has no stored result.",
            }
        return {
            "ok": True,
            "task": task,
            "deliverables": [
                {
                    "title": d.get("title"),
                    "type": d.get("deliverable_type"),
                    # 4000 characters protect the realtime context; the
                    # full summary is read_briefing's job.
                    "content": (d.get("content") or "")[:4000],
                    "path": d.get("path"),
                }
                for d in items[:5]
            ],
        }
    except Exception as e:
        logger.exception("get_task_result failed")
        return {"ok": False, "error": str(e)}


#: Checklist statuses that count as "ticked off". ``skipped`` belongs to them:
#: a deliberately skipped step is done, not open (see
#: `mc checklist skip --reason`).
_CHECKLIST_CLOSED = frozenset({"done", "skipped"})


def _item_is_done(item: dict) -> bool:
    """Is a checklist item completed?

    The real endpoint returns ``status``; a boolean ``done``/``checked``
    is accepted in addition, so a shape change does not kill the tool.
    """
    if item.get("done") is not None:
        return bool(item.get("done"))
    if item.get("checked") is not None:
        return bool(item.get("checked"))
    return str(item.get("status") or "").lower() in _CHECKLIST_CLOSED


def _item_text(item: dict) -> str:
    """The display text of a checklist item (real: ``title``)."""
    return str(item.get("title") or item.get("text") or item.get("label") or "")


def _event_text(event: dict) -> str:
    """A TaskEvent as a one-line read-aloud summary.

    Real fields: from_status / to_status / changed_by / reason. A free
    ``message``/``event_type`` wins if there ever is one.
    """
    free = event.get("message") or event.get("event_type")
    if free:
        return str(free)
    frm, to = event.get("from_status"), event.get("to_status")
    if to:
        line = f"{frm} → {to}" if frm else str(to)
        who = event.get("changed_by")
        if who:
            line += f" ({who})"
        reason = event.get("reason")
        if reason:
            line += f": {reason}"
        return line
    return ""


async def _task_progress(client, channel: Channel, query: str) -> dict:
    """How far along is a running task? Checklist + latest events.

    Checklist and events are guarded SEPARATELY: if one source fails,
    the tool still returns the rest — a missing endpoint must not
    swallow the answer entirely.
    """
    logger.info("Tool: task_progress(q=%r)", query)
    try:
        task = await _resolve_task(client, query)
        if task is None:
            return {"ok": False, "reason": "nothing_found", "query": query}

        checklist = None
        try:
            cl = await client.get_task_checklist(task["id"])
            items = cl.get("items") or []
            if items:
                checklist = {
                    "done": sum(1 for i in items if _item_is_done(i)),
                    "total": len(items),
                    "open_items": [
                        _item_text(i)[:60] for i in items if not _item_is_done(i)
                    ][:3],
                }
        except Exception:
            logger.warning("checklist fetch failed", exc_info=True)

        events: list[str] = []
        try:
            ev = await client.get_task_events(task["id"], limit=5)
            events = [
                text[:80]
                for text in (_event_text(e) for e in (ev.get("events") or []))
                if text
            ]
        except Exception:
            logger.warning("events fetch failed", exc_info=True)

        return {
            "ok": True,
            "task": task,
            "checklist": checklist,
            "recent_events": events,
        }
    except Exception as e:
        logger.exception("task_progress failed")
        return {"ok": False, "error": str(e)}


#: Title keywords under which the briefing tasks run on the board. The
#: scheduler creates them daily ("Morning Briefing - Tech & News Digest" and a
#: German-titled variant) — both variants must be found.
_BRIEFING_KEYWORDS = ("briefing", "morgenbriefing")  # lang-de-ok: matches German task titles


async def _summarize_text(text: str) -> dict:
    """Summarises a long deliverable text via the frontier model.

    A morning briefing has ~19'000 characters — not readable aloud and too expensive for
    the realtime context. If frontier is disabled or the call fails,
    the function reports that in a structured way and the caller falls back to
    an excerpt (degraded) instead of failing.
    """
    from jarvis_core import frontier

    if not frontier.is_tool_enabled():
        return {"ok": False, "reason": "frontier_disabled"}
    try:
        return await frontier.ask_frontier(
            "Summarise the following morning briefing for spoken delivery: "
            "the 3-5 most important points, one sentence each, no preamble, "
            "no meta commentary. Write the summary in German.\n\n" + text[:16000]
        )
    except Exception as e:  # noqa: BLE001 — degrade, do not fail
        logger.exception("briefing summarize failed")
        return {"ok": False, "reason": "summarize_failed", "error": str(e)}


async def _read_briefing(client, channel: Channel) -> dict:
    logger.info("Tool: read_briefing()")
    try:
        task = None
        for kw in _BRIEFING_KEYWORDS:
            task = await _resolve_task(client, kw)
            if task:
                break
        if task is None:
            return {
                "ok": False,
                "reason": "no_briefing_found",
                "message": "No briefing task found on the board.",
            }

        deliv = await client.get_deliverables(task["id"], include_content=True)
        items = [
            d for d in (deliv.get("deliverables") or [])
            if (d.get("content") or "").strip()
        ]
        if not items:
            return {
                "ok": False,
                "reason": "no_content",
                "task": task,
                "message": "The briefing task has no finished document yet.",
            }

        # Longest document wins — Telegram short versions are stored as
        # separate, short deliverables on the same task.
        best = max(items, key=lambda d: len(d.get("content") or ""))
        text = best.get("content") or ""

        summary = await _summarize_text(text)
        if summary.get("ok"):
            result = {
                "ok": True,
                "task_title": task.get("title"),
                "document_title": best.get("title"),
                "summary": summary.get("answer"),
            }
        else:
            result = {
                "ok": True,
                "degraded": True,
                "reason": summary.get("reason", "summarize_failed"),
                "task_title": task.get("title"),
                "document_title": best.get("title"),
                "excerpt": text[:2000],
            }

        if channel.supports_cards:
            try:
                await client.voice_display(
                    kind="memory",
                    data={
                        "title": best.get("title"),
                        "snippet": text[:280],
                        "type": "briefing",
                    },
                    title=best.get("title"),
                )
            except Exception:
                logger.warning("briefing card push failed", exc_info=True)
        return result
    except Exception as e:
        logger.exception("read_briefing failed")
        return {"ok": False, "error": str(e)}


async def _get_agent_status(client, channel: Channel, agent_name: str | None = None) -> dict:
    logger.info("Tool: get_agent_status(%s)", agent_name)
    try:
        return await client.get_agent_status(agent_name)
    except Exception as e:
        logger.exception("get_agent_status failed")
        return {"ok": False, "error": str(e)}


async def _query_memory(client, channel: Channel, query: str) -> dict:
    logger.info("Tool: query_memory(%r)", query)
    try:
        return await client.query_memory(query)
    except Exception as e:
        logger.exception("query_memory failed")
        return {"ok": False, "error": str(e)}


async def _write_note(
    client,
    channel: Channel,
    content: str,
    type: str = "note",
    tags: list[str] | None = None,
    title: str | None = None,
) -> dict:
    logger.info("Tool: write_note(type=%s, len=%d)", type, len(content or ""))
    try:
        return await client.vault_write_note(content, type=type, tags=tags or [], title=title)
    except Exception as e:
        logger.exception("write_note failed")
        return {"ok": False, "error": str(e)}


async def _search_notes(
    client,
    channel: Channel,
    query: str,
    agent: str | None = None,
    type: str | None = None,
    limit: int = 5,
) -> dict:
    logger.info("Tool: search_notes(q=%r, agent=%s, type=%s)", query, agent, type)
    try:
        return await client.vault_search(query, agent=agent, type=type, limit=min(limit, 20))
    except Exception as e:
        logger.exception("search_notes failed")
        return {"ok": False, "error": str(e)}


async def _briefing(client, channel: Channel) -> dict:
    logger.info("Tool: briefing()")
    try:
        return await client.vault_briefing()
    except Exception as e:
        logger.exception("briefing failed")
        return {"ok": False, "error": str(e)}


def format_briefing_as_context(b: dict) -> str:
    """Render a briefing dict as compact Markdown for the system prompt.

    Shared across channels (Voice, Telegram) so both get the same honesty
    guarantees. Kept terse on purpose — realtime system prompts have token
    limits and the "Lost in the Middle" effect kicks in past ~500 tokens.

    Every item carries its age (``(N days ago)`` / ``(today)``) so the persona
    can never present stale data as current — the backend computes age_days
    from a verified date (frontmatter or strict id-timestamp), never guesses.
    Duplicate open tasks are annotated with their duplicate_count instead of
    being silently repeated.
    """
    lines: list[str] = []
    tod = b.get("current_time_of_day_de")
    if tod:
        lines.append(f"- Time of day: {tod}")
    n_open = len(b.get("open_tasks") or [])
    n_appr = b.get("open_approvals_count", 0)
    on = b.get("agents_online", 0)
    off = b.get("agents_offline", 0)
    lines.append(f"- Open: {n_open} tasks · {n_appr} approvals · {on}/{on + off} agents online")

    tasks = b.get("open_tasks") or []
    if tasks:
        lines.append("- Top open tasks:")
        for t in tasks[:5]:
            title = (t.get("title") or "").strip()[:60]
            assignee = t.get("assigned_to") or "unassigned"
            age = _age_suffix(t.get("age_days"))
            dup = t.get("duplicate_count") or 1
            dup_note = f" [{dup}x on the board]" if dup > 1 else ""
            lines.append(f"  · {title} [{t.get('status')}] → {assignee}{age}{dup_note}")

    lessons = b.get("recent_lessons") or []
    if lessons:
        lines.append("- New lessons:")
        for l in lessons[:3]:
            title = (l.get("title") or l.get("path") or "")[:60]
            agent = l.get("agent") or "?"
            age = _age_suffix(l.get("age_days"))
            lines.append(f"  · {title} ({agent}){age}")

    writes = b.get("recent_writes") or []
    if writes:
        lines.append("- Latest vault writes:")
        for w in writes[:3]:
            path = (w.get("path") or "")[-50:]
            agent = w.get("agent") or "?"
            age = _age_suffix(w.get("age_days"))
            lines.append(f"  · {path} ({agent}){age}")

    staleness = b.get("staleness_summary") or {}
    note = staleness.get("note")
    if note:
        lines.append(f"- Freshness: {note}")

    return "\n".join(lines)


def _age_suffix(age_days: int | None) -> str:
    """Render an age_days value as a short suffix, e.g. ' (3 days ago)'.

    Returns ' (date unknown)' when the age is unknown — the persona is
    instructed to say so rather than silently omitting it.
    """
    if age_days is None:
        return " (date unknown)"
    if age_days == 0:
        return " (today)"
    if age_days == 1:
        return " (1 day ago)"
    return f" ({age_days} days ago)"


async def _deliver_to_telegram(
    client,
    channel: Channel,
    query: str,
    force_path: str | None = None,
    caption: str | None = None,
) -> dict:
    logger.info(
        "Tool: deliver_to_telegram(q=%r, force=%s, caption=%s)", query, force_path, caption
    )
    try:
        target_path = force_path
        if not target_path:
            search = await client.vault_search(query, limit=5)
            hits = search.get("hits") or []
            if not hits:
                return {
                    "ok": False,
                    "reason": "nothing_found",
                    "query": query,
                    "suggest_research": True,
                }
            if len(hits) > 1:
                return {
                    "ok": False,
                    "reason": "ambiguous",
                    "candidates": [
                        {
                            "title": h.get("title") or h.get("path", "").split("/")[-1],
                            "type": h.get("type"),
                            "agent": h.get("agent"),
                            "path": h.get("path"),
                        }
                        for h in hits[:5]
                    ],
                }
            target_path = hits[0]["path"]

        return await client.vault_deliver_to_telegram(target_path, caption=caption)
    except Exception as e:
        logger.exception("deliver_to_telegram failed")
        return {"ok": False, "reason": "unknown_error", "error": str(e)}


async def _show_memory(client, channel: Channel, query: str) -> dict:
    logger.info("Tool: show_memory(q=%r)", query)
    try:
        search = await client.vault_search(query, limit=5)
        hits = search.get("hits") or []
        if not hits:
            return {"ok": False, "reason": "nothing_found", "query": query}
        top = hits[0]
        card_data = {
            "vault_path": top.get("path"),
            "title": top.get("title") or (top.get("path") or "").split("/")[-1],
            "type": top.get("type"),
            "agent": top.get("agent"),
            "date": top.get("date"),
            "snippet": (top.get("content") or "")[:280],
        }
        if not channel.supports_cards:
            # No display — return the finding as text so the brain can
            # read it out / summarise it in the chat.
            return {"ok": True, "degraded": True, "kind": "memory", **card_data}
        return await client.voice_display(kind="memory", data=card_data, title=card_data["title"])
    except Exception as e:
        logger.exception("show_memory failed")
        return {"ok": False, "error": str(e)}


async def _show_url(client, channel: Channel, url: str, title: str | None = None) -> dict:
    logger.info("Tool: show_url(url=%r, title=%r)", url, title)
    try:
        parsed = urlparse(url)
        domain = parsed.netloc or url
        if not channel.supports_cards:
            # No display — the brain simply includes the link in the text.
            return {"ok": True, "degraded": True, "kind": "url", "url": url,
                    "domain": domain, "title": title}
        return await client.voice_display(
            kind="url", data={"url": url, "domain": domain}, title=title
        )
    except Exception as e:
        logger.exception("show_url failed")
        return {"ok": False, "error": str(e)}


async def _show_file(client, channel: Channel, query: str) -> dict:
    logger.info("Tool: show_file(q=%r)", query)
    try:
        search = await client.vault_search(query, type="deliverable", limit=5)
        hits = search.get("hits") or []
        if not hits:
            search2 = await client.vault_search(query, limit=5)
            hits = search2.get("hits") or []
        if not hits:
            return {"ok": False, "reason": "nothing_found", "query": query}
        top = hits[0]
        card_data = {
            "vault_path": top.get("path"),
            "title": top.get("title") or (top.get("path") or "").split("/")[-1],
            "type": top.get("type"),
            "agent": top.get("agent"),
            "date": top.get("date"),
        }
        if not channel.supports_cards:
            # No display — return metadata + a hint that the file can actually be
            # sent via deliver_to_telegram.
            return {
                "ok": True, "degraded": True, "kind": "file",
                "hint": "use deliver_to_telegram to send the file", **card_data,
            }
        return await client.voice_display(kind="file", data=card_data, title=card_data["title"])
    except Exception as e:
        logger.exception("show_file failed")
        return {"ok": False, "error": str(e)}


async def _show_task(
    client, channel: Channel, task_id: str | None = None, query: str | None = None
) -> dict:
    logger.info("Tool: show_task(id=%s, q=%r)", task_id, query)
    try:
        target: dict | None = None
        if task_id:
            task = await client.get_task(task_id)
            if task.get("ok") is False:
                return {"ok": False, "reason": "not_found", "task_id": task_id}
            target = task
        elif query:
            tasks_resp = await client.list_open_tasks()
            q_lower = query.lower()
            for t in tasks_resp.get("tasks") or []:
                if q_lower in (t.get("title") or "").lower():
                    target = t
                    break
            if not target:
                return {"ok": False, "reason": "nothing_found", "query": query}
        else:
            return {"ok": False, "reason": "missing_argument", "hint": "pass task_id or query"}

        card_data = {
            "task_id": target.get("id") or task_id,
            "title": target.get("title"),
            "status": target.get("status"),
            "assignee": (
                target.get("assigned_agent_name") or target.get("assignee") or "unassigned"
            ),
            "priority": target.get("priority"),
        }
        if not channel.supports_cards:
            return {"ok": True, "degraded": True, "kind": "task", **card_data}
        return await client.voice_display(kind="task", data=card_data, title=target.get("title"))
    except Exception as e:
        logger.exception("show_task failed")
        return {"ok": False, "error": str(e)}


async def _highlight_graph(
    client,
    channel: Channel,
    agent: str | None = None,
    type: str | None = None,
    tag: str | None = None,
) -> dict:
    logger.info("Tool: highlight_graph(agent=%s, type=%s, tag=%s)", agent, type, tag)
    if not channel.supports_graph_highlight:
        # The 3D memory graph exists only in the voice/desk frontend.
        return {
            "ok": False,
            "reason": "desk_only",
            "message": "Graph highlight is only available at the desk (voice frontend).",
        }
    filter: dict[str, str] = {}
    if agent:
        filter["agent"] = agent
    if type:
        filter["type"] = type
    if tag:
        filter["tag"] = tag
    if not filter:
        return {"ok": False, "error": "At least one filter (agent/type/tag) is required"}
    try:
        return await client.voice_graph_highlight(filter)
    except Exception as e:
        logger.exception("highlight_graph failed")
        return {"ok": False, "error": str(e)}


# ────────────────────────────────────────────────────────────────────────
# Tool registry
# ────────────────────────────────────────────────────────────────────────

_STR = {"type": "string"}


ALL_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="create_task",
        description=(
            "Creates an MC task. assigned_agent_name is optional (e.g. 'Cody'); "
            "otherwise the task goes to Boss for orchestration. "
            "Priority: low|medium|high|critical."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": _STR,
                "description": {"type": "string", "default": ""},
                "assigned_agent_name": {"type": "string"},
                "priority": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
            },
            "required": ["title"],
        },
        handler=_create_task,
    ),
    ToolSpec(
        name="dispatch_to_agent",
        description=(
            "Gives an agent a job IMMEDIATELY so it starts right away (the normal "
            "MC dispatch starts the session). Use it when the operator wants "
            "someone to start now ('tell Cody to…', 'have Sparky…'). Difference "
            "from create_task: create_task only adds a backlog entry (goes to Boss "
            "for orchestration); dispatch_to_agent starts the named agent at once. "
            "agent_name is REQUIRED and must be a real agent (Cody/Sparky/Rex/…). "
            "Priority: low|medium|high|critical."
        ),
        parameters={
            "type": "object",
            "properties": {
                "agent_name": _STR,
                "instruction": {
                    "type": "string",
                    "description": "What the agent should do — stated clearly and completely.",
                },
                "priority": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
            },
            "required": ["agent_name", "instruction"],
        },
        handler=_dispatch_to_agent,
    ),
    ToolSpec(
        name="ask_frontier",
        description=(
            "Delegates a HARD question (analysis, planning, concept, knowledge "
            "question, weighing options) to a strong reasoning model and returns its "
            "answer. Use it when the operator asks something that needs real thinking "
            "and CANNOT be answered from the vault/board (use query_memory/"
            "search_notes for that). Give the operator a short heads-up (in German, "
            "e.g. 'einen Moment, ich denk kurz nach') and then relay the answer "
            "compactly in YOUR OWN words — not read out like a document. "
            "context_hint is optional extra context."
        ),
        parameters={
            "type": "object",
            "properties": {
                "question": _STR,
                "context_hint": {"type": "string"},
            },
            "required": ["question"],
        },
        handler=_ask_frontier,
        enabled=_frontier_tool_enabled,
    ),
    ToolSpec(
        name="list_open_tasks",
        description="Lists all open tasks (inbox/in_progress/blocked/review).",
        parameters={"type": "object", "properties": {}},
        handler=_list_open_tasks,
    ),
    ToolSpec(
        name="list_tasks",
        description=(
            "Lists board tasks. Without status: open ones only. With status "
            "(inbox|in_progress|blocked|review|done|failed) filter precisely — "
            "e.g. status='done' for 'what got finished today'. "
            "limit default 10, max 50."
        ),
        parameters={
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": [
                        "inbox", "in_progress", "blocked",
                        "review", "done", "failed",
                    ],
                },
                "limit": {"type": "integer", "default": 10},
            },
        },
        handler=_list_tasks,
    ),
    ToolSpec(
        name="get_task_result",
        description=(
            "Returns the RESULT of a task (its stored deliverables), even when the "
            "task is already finished. Use it when the operator asks what came out "
            "of something ('what did the Researcher find?', 'show me the result "
            "of X'). query = keyword from the task title."
        ),
        parameters={
            "type": "object",
            "properties": {"query": _STR},
            "required": ["query"],
        },
        handler=_get_task_result,
    ),
    ToolSpec(
        name="task_progress",
        description=(
            "Shows how far a running task is (checklist progress + latest events). "
            "Use it for 'how far is Rex?', 'what is Sparky doing right now?', "
            "'is X done yet?'. query = keyword from the task title or agent name."
        ),
        parameters={
            "type": "object",
            "properties": {"query": _STR},
            "required": ["query"],
        },
        handler=_task_progress,
    ),
    ToolSpec(
        name="read_briefing",
        description=(
            "Reads out the REAL morning briefing — the document written by the "
            "Researcher, not the board status. ALWAYS use it when the operator asks "
            "for the briefing or morning briefing. For 'what's coming up' or a "
            "status overview, briefing() stays correct."
        ),
        parameters={"type": "object", "properties": {}},
        handler=_read_briefing,
    ),
    ToolSpec(
        name="get_agent_status",
        description="Status of one agent, or an overview of all agents.",
        parameters={
            "type": "object",
            "properties": {"agent_name": {"type": "string"}},
        },
        handler=_get_agent_status,
    ),
    ToolSpec(
        name="query_memory",
        description=(
            "Searches the knowledge base. Use it for recall (e.g. 'what did we "
            "decide last week'). Send 1-2 core keywords, not sentences."
        ),
        parameters={
            "type": "object",
            "properties": {"query": _STR},
            "required": ["query"],
        },
        handler=_query_memory,
    ),
    ToolSpec(
        name="write_note",
        description=(
            "Saves a note/lesson/insight to the vault. type: "
            "lesson|decision|knowledge|reference|journal|concept|weekly_review|note."
        ),
        parameters={
            "type": "object",
            "properties": {
                "content": _STR,
                "type": {"type": "string", "default": "note"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "title": {"type": "string"},
            },
            "required": ["content"],
        },
        handler=_write_note,
    ),
    ToolSpec(
        name="search_notes",
        description=(
            "Searches the vault (FTS5 full-text search). Optional filter on agent "
            "or type. limit default 5, max 20."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": _STR,
                "agent": {"type": "string"},
                "type": {"type": "string"},
                "limit": {"type": "integer", "default": 5},
            },
            "required": ["query"],
        },
        handler=_search_notes,
    ),
    ToolSpec(
        name="briefing",
        description="Pre-session briefing from the vault — what is running, what is new, what is open.",
        parameters={"type": "object", "properties": {}},
        handler=_briefing,
    ),
    ToolSpec(
        name="deliver_to_telegram",
        description=(
            "Sends a file from the operator's brain (PDF/screenshot/doc) to "
            "Telegram. Let it search by keyword itself first. Set force_path when "
            "the operator has already picked THE file."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": _STR,
                "force_path": {"type": "string"},
                "caption": {"type": "string"},
            },
            "required": ["query"],
        },
        handler=_deliver_to_telegram,
    ),
    ToolSpec(
        name="show_memory",
        description=(
            "Shows the operator a vault note. At the desk as a card in the voice "
            "drawer, on Telegram as a text summary. Keywords (1-3 terms)."
        ),
        parameters={
            "type": "object",
            "properties": {"query": _STR},
            "required": ["query"],
        },
        handler=_show_memory,
    ),
    ToolSpec(
        name="show_url",
        description=(
            "Shows the operator an external URL. At the desk as a card, on Telegram "
            "as a link in the text."
        ),
        parameters={
            "type": "object",
            "properties": {"url": _STR, "title": {"type": "string"}},
            "required": ["url"],
        },
        handler=_show_url,
    ),
    ToolSpec(
        name="show_file",
        description=(
            "Shows/finds a vault file (PDF/image/doc). At the desk as a card; on "
            "Telegram metadata + a hint that deliver_to_telegram sends it."
        ),
        parameters={
            "type": "object",
            "properties": {"query": _STR},
            "required": ["query"],
        },
        handler=_show_file,
    ),
    ToolSpec(
        name="show_task",
        description=(
            "Shows a task. Either task_id or query (title search in open tasks). "
            "At the desk as a card, on Telegram as text."
        ),
        parameters={
            "type": "object",
            "properties": {"task_id": {"type": "string"}, "query": {"type": "string"}},
        },
        handler=_show_task,
    ),
    ToolSpec(
        name="highlight_graph",
        description=(
            "Highlights memory-graph nodes in the 3D frontend (agent/type/tag). "
            "ONLY available at the desk — not usable on Telegram."
        ),
        parameters={
            "type": "object",
            "properties": {
                "agent": {"type": "string"},
                "type": {"type": "string"},
                "tag": {"type": "string"},
            },
        },
        handler=_highlight_graph,
        channels=frozenset({"voice"}),
    ),
)


BY_NAME: dict[str, ToolSpec] = {t.name: t for t in ALL_TOOLS}


def tools_for(channel: Channel) -> list[ToolSpec]:
    """The tools available + enabled on a channel."""
    return [t for t in ALL_TOOLS if t.available_on(channel) and t.is_enabled()]


def openai_tool_schemas(channel: Channel) -> list[dict[str, Any]]:
    """The tool definitions in OpenAI function-calling format for a channel."""
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.parameters,
            },
        }
        for t in tools_for(channel)
    ]


async def dispatch(
    name: str, client, channel: Channel, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Runs a tool's handler.

    Unknown tools or tools not available on this channel return a
    structured error instead of raising (the brain narrates it).
    """
    spec = BY_NAME.get(name)
    if spec is None:
        return {"ok": False, "error": f"Unknown tool: {name}"}
    if not spec.available_on(channel):
        return {
            "ok": False,
            "reason": "unavailable_on_channel",
            "message": f"Tool '{name}' is not available on {channel.label}.",
        }
    # Feature gate (e.g. ask_frontier behind JARVIS_FRONTIER_ENABLED): even if the
    # tool is not in the schema, defensively catch it here instead of calling the handler.
    if not spec.is_enabled():
        return {
            "ok": False,
            "reason": "tool_disabled",
            "message": f"Tool '{name}' is currently not enabled.",
        }
    return await spec.handler(client, channel, **(arguments or {}))
