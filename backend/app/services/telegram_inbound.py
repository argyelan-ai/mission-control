"""Inbound: Telegram message -> MC thread (P2.4).

A message from the operator in a Telegram topic is stored as sender_type="user" in the
matching thread; the existing nudge+pull chain delivers it to the
participants. The topic number (`message_thread_id`) determines the target thread —
no guessing, no `@`.

Since ADR-072 this module only does what makes TELEGRAM what it is: the hard
chat_id gate, unpacking the Telegram payload (text, voice note, other
media) and the Telegram reply. The routing decision (known room ->
its thread, unknown room -> ask instead of guessing, no room ->
General chat = DM with Boss) lives channel-neutrally in ``chat_inbound``.

Routing:
  * `message_thread_id` set -> thread via `threads.telegram_topic_id`.
      - found    -> post_message into that thread.
      - unknown  -> do NOT guess (the operator may have created the topic by hand):
                    ask back in the same topic which task it belongs to.
  * no `message_thread_id` (General topic) -> DM thread with Boss.
  * voice message -> STT (`jarvis_stt_model`, via injected transcriber) ->
                     text -> identical path.

Loop protection: the ingest calls `post_message(..., mirror_to_telegram=False)`.
Otherwise the outbound path (P2.3) would immediately mirror the inbound message back
to Telegram — an endless loop. See telegram_outbound module head (lock 2).

Security: hard chat_id gate — only messages from `settings.telegram_chat_id`
are processed, everything else is logged and dropped (never reply to
strangers). Failure-safe: errors per message stay local (the caller
isolates them additionally) so that the poll loop never dies.

No network in tests: bot and transcriber are injected/faked.
"""
from __future__ import annotations

import logging

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.models.board import Project
from app.models.task import Task
from app.models.thread import Thread
from app.services.chat_inbound import (  # noqa: F401 — BOSS_SLUG re-exported
    BOSS_SLUG,
    INBOUND_MESSAGE_KWARGS,
    route_inbound,
)
from app.services.chat_telegram import TelegramChatAdapter
from app.services.messaging import post_message

logger = logging.getLogger("mc.telegram_inbound")

_VOICE_FAILED_REPLY = (
    "I could not understand the voice message — please try again or type it briefly."
)
_UNSUPPORTED_MEDIA_REPLY = (
    "I can currently only process text and voice messages."
)


async def ingest_inbound_message(
    session: AsyncSession,
    message: dict,
    *,
    bot,
    transcribe=None,
) -> None:
    """Process ONE incoming Telegram ``message`` update (text or voice).

    ``bot`` provides ``send_message(text, message_thread_id=...)`` and
    ``get_file_bytes(file_id)``. ``transcribe`` is an optional async callable
    ``(audio_bytes) -> str | None`` for voice messages (in production bound to the
    shared STT chain); if it is missing, a voice message is cleanly
    rejected instead of silently dropped.
    """
    chat_id = str((message.get("chat") or {}).get("id", ""))
    if not chat_id or chat_id != str(settings.telegram_chat_id):
        from_user = (message.get("from") or {}).get("username", "unknown")
        logger.warning(
            "inbound from unauthorized chat %s (user=%s) — ignored",
            chat_id or "?", from_user,
        )
        return  # NIE an Fremde antworten

    # message_thread_id is the Telegram topic number; if it is missing, it is the
    # General topic (chat root).
    topic_id = message.get("message_thread_id")

    text = (message.get("text") or "").strip()
    if not text and message.get("voice"):
        text = await _transcribe_voice(message["voice"], bot=bot, transcribe=transcribe)
        if not text:
            await _reply(bot, topic_id, _VOICE_FAILED_REPLY)
            return
    if not text:
        # Authorized chat, but neither text nor (processable) voice.
        logger.info("inbound: unsupported media type from operator chat")
        await _reply(bot, topic_id, _UNSUPPORTED_MEDIA_REPLY)
        return

    route = await route_inbound(session, TelegramChatAdapter(bot=bot), topic_id)
    if route.thread is None:
        # No target: the neutral path has already phrased the reason (unknown room / no
        # Boss) as text — all that is left here is to deliver it.
        await _reply(bot, topic_id, route.notice or "")
        return
    thread = route.thread

    await post_message(
        session,
        thread_id=thread.id,
        body=text,
        **INBOUND_MESSAGE_KWARGS,  # sender_type=user + Schleifenschutz (Sperre 2)
    )
    logger.info("inbound Telegram -> thread %s (topic=%s)", thread.id, topic_id)


# ── Helfer ────────────────────────────────────────────────────────────────


async def _reply(bot, topic_id, text: str) -> None:
    """Reply in the same topic (or in the chat root if there is no topic)."""
    try:
        await bot.send_message(text, message_thread_id=topic_id)
    except Exception as e:  # noqa: BLE001 — eine fehlgeschlagene Antwort darf nie werfen
        logger.warning("inbound reply failed: %s", e)


async def _transcribe_voice(voice: dict, *, bot, transcribe) -> str | None:
    """Downloads the voice note and transcribes it via the injected transcriber.

    Returns None if no transcriber is wired (e.g. jarvis_core
    not mounted), the download fails or the transcription raises — the
    caller then degrades cleanly.
    """
    if transcribe is None:
        logger.warning("inbound voice, but no transcriber wired — rejected")
        return None
    file_id = voice.get("file_id")
    if not file_id:
        return None
    audio = await bot.get_file_bytes(file_id)
    if not audio:
        logger.warning("inbound voice: Datei-Download fehlgeschlagen (%s)", file_id)
        return None
    try:
        transcript = await transcribe(audio)
    except Exception as e:  # noqa: BLE001 — STT-Fehler darf den Loop nie kippen
        logger.warning("inbound voice transcription failed: %s", e)
        return None
    return (transcript or "").strip() or None


async def _thread_for_topic(session: AsyncSession, topic_id: int) -> Thread | None:
    """Which MC thread belongs to this Telegram topic?

    Two kinds of owner (P3.1): an ad-hoc task topic hangs on the thread itself,
    a PROJECT topic on the project (all its tasks talk there — threads.
    telegram_topic_id is unique, so several task threads could not share the ID
    at all). If the project resolution goes away, MC answers every
    message in a project topic with "unknown topic" — the return channel
    would be dead.

    For a project topic the message lands in the most recent OPEN task thread
    of the project (that is the task currently being worked on); if there is
    no open one, in the most recent one at all.
    """
    thread = (
        await session.exec(select(Thread).where(Thread.telegram_topic_id == topic_id))
    ).one_or_none()
    if thread is not None:
        return thread

    project = (
        await session.exec(select(Project).where(Project.telegram_topic_id == topic_id))
    ).one_or_none()
    if project is None:
        return None

    candidates = (
        await session.exec(
            select(Thread)
            .join(Task, Task.thread_id == Thread.id, isouter=True)
            .where((Thread.project_id == project.id) | (Task.project_id == project.id))
            .order_by(Thread.created_at.desc())
        )
    ).all()
    if not candidates:
        return None
    open_threads = [t for t in candidates if t.closed_at is None]
    return (open_threads or candidates)[0]


async def _general_chat_thread(session: AsyncSession) -> Thread | None:
    """The General chat = DM thread with Boss. Channel-neutral (every channel has
    exactly one General room) — the rule lives in ``chat_inbound``."""
    from app.services.chat_inbound import general_chat_thread

    return await general_chat_thread(session)
