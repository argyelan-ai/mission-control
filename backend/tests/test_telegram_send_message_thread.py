"""Extend send_message by message_thread_id + disable_notification (P2.3).

The missing first parameter is the proven reason why Jarvis's answer ended up in
the main chat instead of the topic (live finding 27.07.). These tests run without a
network: the httpx client is faked, we only check the generated payload.
Existing callers must not change → default values.
"""
import pytest

from app.config import settings
from app.services.telegram_bot import telegram_bot


class _FakeResp:
    def json(self):
        return {"ok": True, "result": {"message_id": 42}}


class _CapturingClient:
    def __init__(self):
        self.data = None

    async def post(self, url, data=None, files=None):
        self.data = data
        return _FakeResp()


@pytest.fixture
def capture(monkeypatch):
    client = _CapturingClient()

    async def _fake_get_client():
        return client

    monkeypatch.setattr(telegram_bot, "_get_client", _fake_get_client)
    monkeypatch.setattr(settings, "telegram_chat_id", "123", raising=False)
    return client


@pytest.mark.asyncio
async def test_send_message_forwards_thread_id_and_silence(capture):
    mid = await telegram_bot.send_message(
        "Rex: fertig", message_thread_id=555, disable_notification=True
    )
    assert mid == 42
    assert capture.data["message_thread_id"] == 555
    assert capture.data["disable_notification"] is True


@pytest.mark.asyncio
async def test_send_message_defaults_are_backward_compatible(capture):
    """Without the new arguments the payload stays byte-identical to before —
    no message_thread_id, no disable_notification."""
    mid = await telegram_bot.send_message("hallo")
    assert mid == 42
    assert "message_thread_id" not in capture.data
    assert "disable_notification" not in capture.data


@pytest.mark.asyncio
async def test_send_message_general_topic_zero_is_omitted(capture):
    """The General topic (sentinel 0) must not be sent as message_thread_id
    — 0 is not a valid Telegram topic. The parameter is dropped."""
    await telegram_bot.send_message("System: watchdog", message_thread_id=0)
    assert "message_thread_id" not in capture.data
