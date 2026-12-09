"""Jarvis move: the Telegram inbound poller is ONE consumer, the flag steers
the target (P2.4).

With `telegram_team_chat_enabled=False` exactly today's behaviour remains: the
Jarvis handler gets the message. If the flag is on, the same message goes into
the thread ingest — no second getUpdates consumer, just a different target in the
same handler (the move is atomic).
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.services.telegram_bot import TelegramBotService


@pytest.fixture
def bot():
    return TelegramBotService()


# ── Routing: Flag lenkt Jarvis vs. Thread-Ingest ──────────────────────────


@pytest.mark.asyncio
async def test_flag_off_routes_to_jarvis(bot, monkeypatch):
    monkeypatch.setattr(settings, "telegram_team_chat_enabled", False, raising=False)
    bot._jarvis.handle_message = AsyncMock()
    ingest = AsyncMock()
    monkeypatch.setattr(bot, "_ingest_to_thread", ingest)

    await bot._handle_inbound_message({"chat": {"id": 1}, "text": "hi"})

    bot._jarvis.handle_message.assert_awaited_once()
    ingest.assert_not_called()


@pytest.mark.asyncio
async def test_flag_on_routes_to_thread_ingest(bot, monkeypatch):
    monkeypatch.setattr(settings, "telegram_team_chat_enabled", True, raising=False)
    bot._jarvis.handle_message = AsyncMock()
    ingest = AsyncMock()
    monkeypatch.setattr(bot, "_ingest_to_thread", ingest)

    await bot._handle_inbound_message({"chat": {"id": 1}, "text": "hi"})

    ingest.assert_awaited_once()
    bot._jarvis.handle_message.assert_not_called()


@pytest.mark.asyncio
async def test_ingest_error_never_breaks_the_poll_loop(bot, monkeypatch):
    monkeypatch.setattr(settings, "telegram_team_chat_enabled", True, raising=False)
    monkeypatch.setattr(bot, "_ingest_to_thread", AsyncMock(side_effect=RuntimeError("boom")))
    # Must not raise — the handler isolates the error.
    await bot._handle_inbound_message({"chat": {"id": 1}, "text": "hi"})


# ── start(): the poller also runs for the team chat (not only Jarvis) ──


@pytest.mark.asyncio
async def test_start_polls_for_team_chat_even_without_jarvis(bot, monkeypatch):
    monkeypatch.setattr(settings, "telegram_team_chat_enabled", True, raising=False)
    monkeypatch.setattr(settings, "jarvis_telegram_enabled", False, raising=False)
    monkeypatch.setattr(settings, "telegram_bot_token", "x", raising=False)
    monkeypatch.setattr(settings, "telegram_chat_id", "1", raising=False)
    monkeypatch.setattr(bot, "_poll_loop", AsyncMock())

    await bot.start()
    try:
        assert bot._running is True
        assert bot._task is not None
    finally:
        await bot.stop()


@pytest.mark.asyncio
async def test_start_stays_idle_when_both_disabled(bot, monkeypatch):
    monkeypatch.setattr(settings, "telegram_team_chat_enabled", False, raising=False)
    monkeypatch.setattr(settings, "jarvis_telegram_enabled", False, raising=False)
    monkeypatch.setattr(settings, "telegram_bot_token", "x", raising=False)
    monkeypatch.setattr(settings, "telegram_chat_id", "1", raising=False)
    monkeypatch.setattr(bot, "_poll_loop", AsyncMock())

    await bot.start()
    assert bot._running is False
    assert bot._task is None


@pytest.mark.asyncio
async def test_start_skips_when_team_chat_on_but_unconfigured(bot, monkeypatch):
    monkeypatch.setattr(settings, "telegram_team_chat_enabled", True, raising=False)
    monkeypatch.setattr(settings, "jarvis_telegram_enabled", False, raising=False)
    monkeypatch.setattr(settings, "telegram_bot_token", "", raising=False)
    monkeypatch.setattr(settings, "telegram_chat_id", "", raising=False)
    monkeypatch.setattr(bot, "_poll_loop", AsyncMock())

    await bot.start()
    assert bot._running is False


# ── Produktions-Transkriber ist an dieselbe STT-Kette gebunden ────────────


@pytest.mark.asyncio
async def test_voice_transcriber_none_without_openai_key(bot, monkeypatch):
    from tests.conftest import test_engine

    monkeypatch.setattr("app.database.engine", test_engine)  # empty vault
    monkeypatch.setattr(settings, "openai_api_key", "", raising=False)
    monkeypatch.setattr(settings, "stt_base_url", "", raising=False)
    assert await bot._voice_transcriber() is None
