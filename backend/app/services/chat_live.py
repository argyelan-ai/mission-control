"""The live answer of a FURTHER chat (ADR-106), streamed like the agent's own.

Live finding 04.12.2026: in the agent's own chat an ACP answer runs in word
by word; in a further chat of the same agent ("<agent> · chat 7") nothing
moved until the whole answer stood there at once. The bridge DOES write the
snapshots for every chat — each of its sessions has its own preview file
beside its transcript copy (``.mc/previews/<ts>_<sessionId>_<uniq>.jsonl``).
Only nobody read them: the one reader was the agent's chat tailer
(``ChatTailerManager``), which follows the agent's DEFAULT session, and a
further chat's view reads the record (``useRecordChat``) and never opened a
stream at all.

:class:`ChatLiveManager` closes that gap with the SAME reader the agent's
own chat uses (``transcript_chat.PreviewChannelTail``) — one way to read a
preview channel, two views that show it. It follows the further chat's own
session file (``chat_record_import.further_chat_files``, the file the record
follower imports) and publishes the volatile ``preview`` / ``tool_output``
events on the chat's own channel (``RedisKeys.chat_live_channel``), served
by ``GET /chat-record/chats/{id}/stream``. The permanent rows still come
from the record, as before; this stream only carries what the record never
holds.

Refcounted per chat like the chat tailer: one task for every open view of
the chat, cancelled with the last one, so a chat nobody looks at costs
nothing. A harness without a preview channel streams nothing but pings.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import Any, Callable

from sqlmodel.ext.asyncio.session import AsyncSession

from app.redis_client import RedisKeys
from app.services import sse
from app.services.transcript_chat import ChatTailerManager, PreviewChannelTail

logger = logging.getLogger(__name__)


class ChatLiveManager:
    """One background task per watched further chat."""

    #: Same pace as the agent's own chat — the two views must not differ.
    POLL_INTERVAL = ChatTailerManager.POLL_INTERVAL
    #: How often the chat's session file is looked up again (a DB read and a
    #: glob): a switch or ``/new`` moves the chat to another session, and the
    #: bridge's copy can appear after omp's own file.
    RESOLVE_SECONDS = 2.0
    #: …and while the chat has no file yet (its first turn is starting).
    RESOLVE_PENDING_SECONDS = 0.5

    def __init__(self, session_factory: Callable[[], AsyncSession] | None = None) -> None:
        self._factory = session_factory
        self._refcounts: dict[str, int] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    def _new_session(self) -> AsyncSession:
        if self._factory is not None:
            return self._factory()
        from app.database import async_session_maker

        return async_session_maker()

    async def acquire(self, chat_id: str, agent: Any) -> None:
        """One more viewer of ``chat_id`` (a further chat of ``agent``)."""
        count = self._refcounts.get(chat_id, 0)
        self._refcounts[chat_id] = count + 1
        if count == 0:
            from app.services.chat_record_import import agent_snapshot

            self._tasks[chat_id] = asyncio.create_task(
                self._run(chat_id, agent_snapshot(agent)), name=f"chat_live:{chat_id}"
            )

    async def release(self, chat_id: str) -> None:
        count = self._refcounts.get(chat_id, 0)
        if count <= 1:
            self._refcounts.pop(chat_id, None)
            task = self._tasks.pop(chat_id, None)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        else:
            self._refcounts[chat_id] = count - 1

    def watching(self, chat_id: str) -> bool:
        task = self._tasks.get(chat_id)
        return task is not None and not task.done()

    async def _resolve(self, chat_id: str, agent: Any, adapter: Any) -> Path | None:
        """The chat's current session file, or None (not pinned yet, no file
        yet, archived, or the agent's own chat — that one has the tailer)."""
        import uuid

        from app.models.chat_record import Chat
        from app.services.chat_record_import import further_chat_files

        async with self._new_session() as db:
            chat = await db.get(Chat, uuid.UUID(chat_id))
            if chat is None or chat.archived_at is not None or chat.agent_default:
                return None
            native = chat.native_session_id
        files = await asyncio.to_thread(further_chat_files, agent, adapter, chat_id, native)
        return files[0] if files else None

    async def _run(self, chat_id: str, agent: Any) -> None:
        from app.services.transcript_adapters import adapter_for

        adapter = adapter_for(agent)
        if getattr(adapter, "preview_channel", None) is None:
            return  # this harness writes no live answer: the stream only pings
        channel = RedisKeys.chat_live_channel(chat_id)
        tail = PreviewChannelTail(adapter)
        current: Path | None = None
        resolved_at = float("-inf")
        failing = False
        try:
            while True:
                try:
                    now = time.monotonic()
                    every = self.RESOLVE_SECONDS if current is not None else self.RESOLVE_PENDING_SECONDS
                    if now - resolved_at >= every:
                        resolved_at = now
                        found = await self._resolve(chat_id, agent, adapter)
                        if found != current:
                            current = found
                            tail.reset()
                    if current is not None:
                        for event in await tail.poll(current):
                            await sse.broadcast(channel, "chat_event", event)
                    failing = False
                except asyncio.CancelledError:
                    raise
                except Exception:  # one bad tick never ends the stream
                    if not failing:  # once per failing stretch, not 10× a second
                        logger.warning("chat live: tick of chat %s failed", chat_id, exc_info=True)
                    failing = True
                await asyncio.sleep(self.POLL_INTERVAL)
        except asyncio.CancelledError:
            raise
        finally:
            logger.debug("chat live: stopped following chat %s", chat_id)


#: The process-wide manager (``GET /chat-record/chats/{id}/stream``).
LIVE = ChatLiveManager()
