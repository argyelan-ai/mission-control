"""Telegram forum topic <-> MC thread lifecycle.

A Telegram topic (`message_thread_id`) maps 1:1 to an MC thread
(`threads.telegram_topic_id`). This service creates topics, renames them and
deletes old ones — idempotent and failure-safe: a Telegram error never blocks
agent work, it degrades.

Live facts (2026-07-27, measured against the production bot):
  * `createForumTopic`/`editForumTopic`/`deleteForumTopic` work in a
    private chat (Bot API 10.2, since 2026-07-14).
  * `closeForumTopic` does NOT work (`the chat is not a supergroup forum`) —
    deliberately not used here.
  * The chat only becomes a forum once the user creates the first topic. Before
    that `createForumTopic` fails with `the chat is not a forum` → degrade
    cleanly (leave the topic NULL), do not raise.
  * Rate limit ~1 message/second per chat; HTTP 429 must not crash.

The Telegram client is injected (see `ForumTopicClient`) so tests run without
network. `TelegramForumClient` is the production implementation.
"""
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Protocol

import httpx
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.models.board import Project
from app.models.task import Task
from app.models.thread import Thread

logger = logging.getLogger(__name__)

# The General topic has no message_thread_id of its own in Telegram — messages
# to it are sent without the parameter. We reserve 0 as a sentinel for it; it is
# never written to the DB (the thread stays telegram_topic_id IS NULL).
GENERAL_TOPIC_ID = 0

# createForumTopic.name accepts 1..128 characters.
TELEGRAM_TOPIC_NAME_MAX = 128

_DONE_PREFIX = "✓ "


# ── Error types ───────────────────────────────────────────────────────────

class TelegramTopicError(Exception):
    """Base class for errors of the forum topic API."""


class TelegramNotAForumError(TelegramTopicError):
    """`createForumTopic` before the user turned the chat into a forum."""


class TelegramRateLimitError(TelegramTopicError):
    """HTTP 429 — too many requests to this chat."""


# ── Client contract + production implementation ──────────────────────────

class ForumTopicClient(Protocol):
    """What the service needs from the Telegram client — faked in tests."""

    async def create_forum_topic(self, name: str) -> int: ...
    async def edit_forum_topic(self, message_thread_id: int, name: str) -> None: ...
    async def delete_forum_topic(self, message_thread_id: int) -> None: ...


class TelegramForumClient:
    """Production client — talks to the Bot API via httpx.

    Translates Telegram responses into the typed errors above so that the
    service can tell `not a forum` and 429 apart from real errors.
    """

    def __init__(self, *, token: str | None = None, chat_id: str | int | None = None):
        self._token = token or settings.telegram_bot_token
        self._chat_id = chat_id if chat_id is not None else settings.telegram_chat_id
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=30)
        return self._client

    def _url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self._token}/{method}"

    async def _call(self, method: str, payload: dict) -> dict:
        client = await self._get_client()
        try:
            resp = await client.post(self._url(method), data=payload)
        except httpx.HTTPError as e:  # network error
            raise TelegramTopicError(f"{method} transport error: {e}") from e
        try:
            data = resp.json()
        except ValueError as e:
            raise TelegramTopicError(f"{method} non-JSON response") from e
        if data.get("ok"):
            return data.get("result") or {}
        description = str(data.get("description", ""))
        error_code = data.get("error_code")
        if resp.status_code == 429 or error_code == 429:
            raise TelegramRateLimitError(description or "Too Many Requests")
        if "not a forum" in description.lower():
            raise TelegramNotAForumError(description)
        raise TelegramTopicError(f"{method} failed: {description}")

    async def create_forum_topic(self, name: str) -> int:
        result = await self._call(
            "createForumTopic", {"chat_id": self._chat_id, "name": name}
        )
        return int(result["message_thread_id"])

    async def edit_forum_topic(self, message_thread_id: int, name: str) -> None:
        await self._call(
            "editForumTopic",
            {"chat_id": self._chat_id, "message_thread_id": message_thread_id, "name": name},
        )

    async def delete_forum_topic(self, message_thread_id: int) -> None:
        await self._call(
            "deleteForumTopic",
            {"chat_id": self._chat_id, "message_thread_id": message_thread_id},
        )


# ── Helper functions ──────────────────────────────────────────────────────

def _truncate(name: str, limit: int = TELEGRAM_TOPIC_NAME_MAX) -> str:
    name = name.strip()
    if len(name) <= limit:
        return name
    return name[: limit - 1].rstrip() + "…"  # … counts as one character


def _is_general_thread(thread: Thread) -> bool:
    """The General chat is the DM thread (operator <-> Boss) — it never gets an
    own forum topic but writes to the chat root. Slack-anchored
    conversations (kind="chat") are treated the same way on Telegram: their anchor is
    a Slack concept, a forum topic for them would be an empty duplicate."""
    return thread.kind in ("dm", "chat")


async def _load_task(session: AsyncSession, task_id) -> Task | None:
    if task_id is None:
        return None
    return (await session.exec(select(Task).where(Task.id == task_id))).one_or_none()


async def _load_project(session: AsyncSession, project_id) -> Project | None:
    if project_id is None:
        return None
    return (await session.exec(select(Project).where(Project.id == project_id))).one_or_none()


# A subtask tree is flat (phase -> task). For the climb through the
# parent chain the same rule applies as in the cycle check of
# agent_task_status (task b410d705): the set of already visited tasks is
# the bound, not a depth counter. Every task has exactly one
# parent_task_id pointer, so a repeat visit can only mean that the
# chain loops — `_seen` then ends the run. A depth cap here would have
# the same unsoundness as there: it aborts in the middle of a legitimate (merely
# deep) chain and silently returns the wrong topic without anyone
# noticing. The difference from the check site is the reaction to a cycle:
# there it is rejected (a new edge into broken data), here the
# existing display is only being assigned — so fall back to the thread's own topic
# and log, instead of refusing to resolve a topic.


async def _resolve_topic_owner(session: AsyncSession, thread: Thread):
    """Who owns the topic this thread talks in? (the operator's rules)

    Chain:
      1. If the task belongs to a project -> the PROJECT (one topic for all
         its tasks).
      2. If it is a subtask -> the PARENT TASK (its thread or its project,
         hence recursive).
      3. Otherwise -> the thread itself (ad-hoc task = own topic).

    Returns the object that `telegram_topic_id` hangs on: a `Project`
    or a `Thread` row.
    """
    task = await _load_task(session, thread.task_id)

    # Project link: on the task (canonical) or on the thread (side thread of a project).
    project_id = task.project_id if task is not None else None
    if project_id is None:
        project_id = thread.project_id
    project = await _load_project(session, project_id)
    if project is not None:
        return project

    # Subtask: the topic belongs to the parent task. `seen` = bound (see above).
    seen: set[uuid.UUID] = {task.id} if task is not None else set()
    while task is not None and task.parent_task_id is not None:
        parent = await _load_task(session, task.parent_task_id)
        if parent is None:
            break
        if parent.id in seen:
            logger.warning(
                "Telegram topic: parent chain of task %s contains a cycle "
                "(task %s a second time) — falling back to the thread topic. "
                "The data should be repaired (resolve parent_task_id).",
                thread.task_id, parent.id,
            )
            return thread
        seen.add(parent.id)
        parent_project = await _load_project(session, parent.project_id)
        if parent_project is not None:
            return parent_project
        if parent.parent_task_id is None:
            parent_thread = (
                await session.exec(select(Thread).where(Thread.task_id == parent.id))
            ).first()
            # If the parent task has no thread (yet), the subtask falls back to its
            # own topic — better its own than none at all.
            return parent_thread if parent_thread is not None else thread
        # The parent task is itself a subtask — keep climbing the chain.
        task = parent

    return thread


async def _topic_title_for_owner(session: AsyncSession, owner) -> str:
    if isinstance(owner, Project):
        return _truncate(owner.name)
    return await _topic_title_for_thread(session, owner)


async def _topic_title_for_thread(session: AsyncSession, thread: Thread) -> str:
    """Title of a topic: `#<short-id> <task title>` or the project name, otherwise the
    thread title. (There is no sequential task number in the schema — the 8-character
    short ID is the codebase convention, cf. agent_comments.py.)"""
    if thread.task_id is not None:
        task = (await session.exec(select(Task).where(Task.id == thread.task_id))).one_or_none()
        if task is not None:
            return _truncate(f"#{str(task.id)[:8]} {task.title}")
    if thread.project_id is not None:
        project = (
            await session.exec(select(Project).where(Project.id == thread.project_id))
        ).one_or_none()
        if project is not None:
            return _truncate(project.name)
    if thread.title:
        return _truncate(thread.title)
    return _truncate(f"Thread {str(thread.id)[:8]}")


# ── Public service API ────────────────────────────────────────────────────

async def ensure_topic_for_thread(
    session: AsyncSession, thread: Thread, client: ForumTopicClient
) -> int | None:
    """Return the Telegram topic of this thread, creating it if needed.

    The topic owner follows the operator's chain (see `_resolve_topic_owner`):
    project task -> project topic, subtask -> topic of the parent task, otherwise ->
    own task topic.

    Idempotent (a second call creates nothing new). Returns:
      * the stored ID if the owner already has one,
      * GENERAL_TOPIC_ID (0) for the General topic (never created via the API),
      * the freshly created ID otherwise,
      * None if Telegram is not (yet) ready (`not a forum`, 429, error) —
        the thread stays unmapped, nothing raises.
    """
    if thread.telegram_topic_id is not None:
        return thread.telegram_topic_id
    if _is_general_thread(thread):
        return GENERAL_TOPIC_ID

    owner = await _resolve_topic_owner(session, thread)
    if owner.telegram_topic_id is not None:
        return owner.telegram_topic_id

    owner_id = owner.id  # keep before the commit: after a rollback the
    #                      attribute is expired and access would trigger lazy IO.
    owner_model = type(owner)
    title = await _topic_title_for_owner(session, owner)
    try:
        topic_id = await client.create_forum_topic(title)
    except TelegramNotAForumError:
        logger.info(
            "Telegram chat is not a forum yet; thread %s stays unmapped", thread.id
        )
        return None
    except TelegramRateLimitError:
        logger.warning(
            "Telegram rate-limited createForumTopic; thread %s stays unmapped",
            thread.id,
        )
        return None
    except TelegramTopicError as e:
        logger.warning("createForumTopic for thread %s failed: %s", thread.id, e)
        return None

    owner.telegram_topic_id = topic_id
    session.add(owner)
    try:
        await session.commit()
    except IntegrityError:
        # Belt and braces (P2.2 review): two concurrent calls for
        # the same owner can each create a Telegram topic. If our
        # commit fails on the unique constraint (uq_threads_telegram_topic_id or
        # uq_projects_telegram_topic_id), we do not blow up with a 500,
        # but read the already persisted (winner) value and use
        # it. If there is none (foreign collision: the same ID on another
        # owner — impossible with real Telegram, since IDs are globally unique),
        # we degrade as in the "not ready" case.
        await session.rollback()
        winner = (
            await session.exec(select(owner_model).where(owner_model.id == owner_id))
        ).one().telegram_topic_id
        logger.warning(
            "createForumTopic collision for owner %s (topic %s); existing value=%s",
            owner_id, topic_id, winner,
        )
        return winner
    await session.refresh(owner)
    return topic_id


async def mark_topic_done(
    session: AsyncSession, owner, client: ForumTopicClient
) -> None:
    """Rename the topic to `✓ …` (finished task). `owner` is the row
    that the topic ID hangs on — a thread OR a project. No-op for owners
    without a topic of their own (ran silently) and for the General topic. The
    checkmark is never set twice.

    Deliberately owner-generic: WHO may be renamed is decided solely by
    `handle_task_done` (operator rule — a project topic keeps running when a
    single task finishes). Two places with the same rule would be two places
    where it can break."""
    topic_id = owner.telegram_topic_id
    if topic_id is None or topic_id == GENERAL_TOPIC_ID:
        return

    title = await _topic_title_for_owner(session, owner)
    base = title[len(_DONE_PREFIX):] if title.startswith(_DONE_PREFIX) else title
    done_title = _truncate(f"{_DONE_PREFIX}{base}")
    try:
        await client.edit_forum_topic(topic_id, done_title)
    except TelegramTopicError as e:
        logger.warning(
            "editForumTopic for %s %s failed: %s", type(owner).__name__, owner.id, e
        )


async def handle_task_done(
    session: AsyncSession, task: Task, *, client: ForumTopicClient | None = None
) -> None:
    """A task is `done` — take care of its Telegram topic.

    The operator's rules, enforced explicitly here (not merely as a side effect of
    topic resolution):
      * Ad-hoc task -> its OWN topic is renamed to `✓ …` and the thread
        is closed (`closed_at`) so that the 30-day purge sees it later.
      * Task of a PROJECT -> nothing. The project topic carries all tasks of the
        project and keeps running.
      * SUBTASK -> nothing. The topic belongs to the parent task.

    Never raises: a Telegram or DB error must not topple a task completion.
    If the team chat is switched off, nothing happens at all.
    """
    try:
        if not getattr(settings, "telegram_team_chat_enabled", False):
            return
        if task.thread_id is None:
            return  # ran silently, there is no thread

        thread = (
            await session.exec(select(Thread).where(Thread.id == task.thread_id))
        ).one_or_none()
        if thread is None:
            return
        if _is_general_thread(thread):
            return  # General topic is never renamed

        # THE rule: only a topic that belongs to this task ALONE is renamed.
        # If it belongs to the project (all its tasks talk there) or the parent task
        # (subtask), it keeps running — otherwise a running project would
        # suddenly get a ✓ just because a single task finished.
        owner = await _resolve_topic_owner(session, thread)
        if not isinstance(owner, Thread) or owner.id != thread.id:
            return

        if client is None:
            client = TelegramForumClient()
        await mark_topic_done(session, thread, client)

        if thread.closed_at is None:
            thread.closed_at = datetime.now(timezone.utc)
            session.add(thread)
            await session.commit()
    except Exception as e:  # noqa: BLE001 — never topple the task completion
        logger.warning("handle_task_done for task %s failed: %s", task.id, e)


async def purge_old_topics(
    session: AsyncSession, client: ForumTopicClient, older_than_days: int = 30
) -> int:
    """Delete old topics (`deleteForumTopic`) and then set
    `telegram_topic_id` to NULL. The history stays complete on the web. Returns the
    number of deleted topics.

    Two sources:
      * Task threads that have been closed for more than `older_than_days`
        (`closed_at`, set by `handle_task_done`).
      * Projects that have been completed/archived for more than `older_than_days`
        — otherwise the topic list of a long-lived chat grows forever.

    The General topic (sentinel 0) is never deleted. A delete error leaves
    the ID in place so that a later run retries it."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
    threads = (
        await session.exec(
            select(Thread).where(
                Thread.telegram_topic_id.is_not(None),
                Thread.telegram_topic_id != GENERAL_TOPIC_ID,
                Thread.closed_at.is_not(None),
                Thread.closed_at < cutoff,
            )
        )
    ).all()
    projects = (
        await session.exec(
            select(Project).where(
                Project.telegram_topic_id.is_not(None),
                Project.telegram_topic_id != GENERAL_TOPIC_ID,
                Project.status.in_(("done", "archived")),
                # No code path in MC writes `completed_at` (checked
                # 2026-07-28) — a project is set to `done` via PATCH.
                # If the purge depends on it alone, it never deletes a project topic.
                # `updated_at` (onupdate) carries the time of that PATCH.
                func.coalesce(Project.completed_at, Project.updated_at) < cutoff,
            )
        )
    ).all()

    purged = 0
    for owner in [*threads, *projects]:
        try:
            await client.delete_forum_topic(owner.telegram_topic_id)
        except TelegramTopicError as e:
            logger.warning(
                "deleteForumTopic for %s %s failed: %s",
                type(owner).__name__, owner.id, e,
            )
            continue
        owner.telegram_topic_id = None
        session.add(owner)
        purged += 1

    if purged:
        await session.commit()
    return purged


async def purge_topics_tick(older_than_days: int = 30) -> int:
    """One purge run of the periodic job (see `_telegram_topic_purge_loop`
    in main.py). Opens its own session, respects the feature flag and
    swallows every error — the job must never die."""
    if not getattr(settings, "telegram_team_chat_enabled", False):
        return 0
    try:
        from app.database import engine

        async with AsyncSession(engine, expire_on_commit=False) as session:
            purged = await purge_old_topics(
                session, TelegramForumClient(), older_than_days=older_than_days
            )
        if purged:
            logger.info("telegram_topic_purge: %d topics deleted", purged)
        return purged
    except Exception as e:  # noqa: BLE001 — der periodische Job darf nie sterben
        logger.warning("telegram_topic_purge fehlgeschlagen: %s", e)
        return 0
