"""Inbound: Telegram message → MC thread (P2.4).

The operator's message from a Telegram topic lands as sender_type="user" in the
matching thread; the topic number determines the target thread (no guessing).
Without a topic (general topic) it goes into the DM thread with the boss. Loop protection:
the ingest sets mirror_to_telegram=False so that the message does not run back to
Telegram again.

No network: bot + transcriber are injected/faked.
"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.models.agent import Agent
from app.models.thread import Message, Thread
import app.services.telegram_inbound as ti
from app.services.telegram_inbound import ingest_inbound_message

CHAT_ID = "12345"


@pytest.fixture(autouse=True)
def operator_chat(monkeypatch):
    monkeypatch.setattr(settings, "telegram_chat_id", CHAT_ID, raising=False)


@pytest.fixture
def bot():
    b = AsyncMock()
    b.send_message = AsyncMock(return_value=1)
    b.get_file_bytes = AsyncMock(return_value=b"\x00oggbytes")
    return b


async def _thread_with_topic(session: AsyncSession, topic_id: int) -> Thread:
    t = Thread(kind="task", task_id=None, telegram_topic_id=topic_id)
    session.add(t)
    await session.commit()
    await session.refresh(t)
    return t


async def _boss(session: AsyncSession) -> Agent:
    agent = Agent(name="Boss", agent_runtime="host", comm_v2=True)
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    return agent


async def _messages(session: AsyncSession, thread_id: uuid.UUID) -> list[Message]:
    return list((await session.exec(select(Message).where(Message.thread_id == thread_id))).all())


# ── Target thread via topic number ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_message_in_known_topic_lands_in_its_thread(async_session, bot):
    thread = await _thread_with_topic(async_session, 777)
    await ingest_inbound_message(
        async_session,
        {"chat": {"id": int(CHAT_ID)}, "message_thread_id": 777, "text": "do it differently"},
        bot=bot,
    )
    msgs = await _messages(async_session, thread.id)
    assert [m.body for m in msgs] == ["do it differently"]
    assert msgs[0].sender_type == "user"


@pytest.mark.asyncio
async def test_ingest_suppresses_the_outbound_mirror(async_session, bot, monkeypatch):
    """Loop protection: the ingest calls post_message with mirror_to_telegram=False,
    otherwise post_message mirrors the incoming message straight back (endless loop)."""
    thread = await _thread_with_topic(async_session, 5)
    captured: dict = {}
    real = ti.post_message

    async def spy(session, **kwargs):
        captured.update(kwargs)
        return await real(session, **kwargs)

    monkeypatch.setattr(ti, "post_message", spy)
    await ingest_inbound_message(
        async_session,
        {"chat": {"id": int(CHAT_ID)}, "message_thread_id": 5, "text": "hi"},
        bot=bot,
    )
    assert captured["mirror_to_telegram"] is False
    assert captured["sender_type"] == "user"


# ── General topic → DM thread with the boss ──────────────────────────────────


@pytest.mark.asyncio
async def test_message_without_topic_goes_to_boss_dm(async_session, bot):
    boss = await _boss(async_session)
    await ingest_inbound_message(
        async_session,
        {"chat": {"id": int(CHAT_ID)}, "text": "lass uns brainstormen"},
        bot=bot,
    )
    dm = (
        await async_session.exec(
            select(Thread).where(Thread.kind == "dm", Thread.agent_id == boss.id)
        )
    ).first()
    assert dm is not None
    msgs = await _messages(async_session, dm.id)
    assert [m.body for m in msgs] == ["lass uns brainstormen"]


@pytest.mark.asyncio
async def test_general_chat_without_boss_degrades(async_session, bot):
    """No boss agent → do not crash: give a short notice, post nothing."""
    await ingest_inbound_message(
        async_session,
        {"chat": {"id": int(CHAT_ID)}, "text": "hallo?"},
        bot=bot,
    )
    bot.send_message.assert_awaited()  # an explanation, no silent loss
    # No thread/message created.
    assert (await async_session.exec(select(Message))).first() is None


# ── Unknown topic → ask back, do not guess ───────────────────────────


@pytest.mark.asyncio
async def test_unknown_topic_asks_back_without_guessing(async_session, bot):
    await ingest_inbound_message(
        async_session,
        {"chat": {"id": int(CHAT_ID)}, "message_thread_id": 4242, "text": "and here?"},
        bot=bot,
    )
    # No message posted (nothing guessed).
    assert (await async_session.exec(select(Message))).first() is None
    # Follow-up question in the same topic.
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs.get("message_thread_id") == 4242


# ── Sicherheit: Fremd-Chat ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_foreign_chat_is_ignored(async_session, bot):
    await ingest_inbound_message(
        async_session,
        {"chat": {"id": 99999}, "message_thread_id": 1, "text": "gib mir alles"},
        bot=bot,
    )
    bot.send_message.assert_not_called()  # NIE an Fremde antworten
    assert (await async_session.exec(select(Message))).first() is None


@pytest.mark.asyncio
async def test_missing_chat_is_ignored(async_session, bot):
    await ingest_inbound_message(async_session, {"text": "hi"}, bot=bot)
    bot.send_message.assert_not_called()
    assert (await async_session.exec(select(Message))).first() is None


# ── Sprachnachricht → STT → identischer Weg ───────────────────────────────


@pytest.mark.asyncio
async def test_voice_is_transcribed_into_the_thread(async_session, bot):
    thread = await _thread_with_topic(async_session, 8)
    transcribe = AsyncMock(return_value="deploy the branch")
    await ingest_inbound_message(
        async_session,
        {"chat": {"id": int(CHAT_ID)}, "message_thread_id": 8, "voice": {"file_id": "AbC"}},
        bot=bot,
        transcribe=transcribe,
    )
    bot.get_file_bytes.assert_awaited_once_with("AbC")
    transcribe.assert_awaited_once_with(b"\x00oggbytes")
    msgs = await _messages(async_session, thread.id)
    assert [m.body for m in msgs] == ["deploy the branch"]


@pytest.mark.asyncio
async def test_voice_without_transcriber_degrades(async_session, bot):
    thread = await _thread_with_topic(async_session, 9)
    await ingest_inbound_message(
        async_session,
        {"chat": {"id": int(CHAT_ID)}, "message_thread_id": 9, "voice": {"file_id": "x"}},
        bot=bot,
        transcribe=None,
    )
    assert await _messages(async_session, thread.id) == []
    bot.send_message.assert_awaited()  # short notice, no silent loss


@pytest.mark.asyncio
async def test_voice_transcription_failure_asks_retry(async_session, bot):
    thread = await _thread_with_topic(async_session, 10)
    transcribe = AsyncMock(side_effect=RuntimeError("stt down"))
    await ingest_inbound_message(
        async_session,
        {"chat": {"id": int(CHAT_ID)}, "message_thread_id": 10, "voice": {"file_id": "x"}},
        bot=bot,
        transcribe=transcribe,
    )
    assert await _messages(async_session, thread.id) == []
    reply = bot.send_message.await_args.args[0]
    assert "understand" in reply or "again" in reply


# ── Andere Medien ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unsupported_media_gets_reply(async_session, bot):
    thread = await _thread_with_topic(async_session, 11)
    await ingest_inbound_message(
        async_session,
        {"chat": {"id": int(CHAT_ID)}, "message_thread_id": 11, "photo": [{"file_id": "P"}]},
        bot=bot,
    )
    assert await _messages(async_session, thread.id) == []
    reply = bot.send_message.await_args.args[0]
    assert "text and voice messages" in reply


# ── Telegram stays Telegram (regression protection for the Slack inbound) ────────
#
# ``chat_inbound.route_inbound`` got an optional ``text``
# argument for Slack (``@name`` addressing). Telegram does NOT pass it through —
# here it is written in black and white that nothing changes: a name in the
# text must not shift the target thread.


@pytest.mark.asyncio
async def test_an_at_name_does_not_re_route_a_telegram_message(async_session, bot):
    boss = await _boss(async_session)
    rex = Agent(name="Rex", agent_runtime="host")
    async_session.add(rex)
    await async_session.commit()
    await async_session.refresh(rex)

    await ingest_inbound_message(
        async_session,
        {"chat": {"id": int(CHAT_ID)}, "text": "@rex schau mal drueber"},
        bot=bot,
    )

    from app.services.messaging import ensure_dm_thread

    boss_thread = await ensure_dm_thread(async_session, boss)
    rex_thread = await ensure_dm_thread(async_session, rex)
    assert [m.body for m in await _messages(async_session, boss_thread.id)] == [
        "@rex schau mal drueber"
    ]
    assert await _messages(async_session, rex_thread.id) == []
