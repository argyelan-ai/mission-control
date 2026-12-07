"""HTML parse fallback for send_message (P2.3 follow-up).

Agents constantly write code/comparisons with a raw `<`, `<div>`, `a < b`.
In HTML parse mode Telegram rejects that with 400 "can't parse entities" — the
message would otherwise be lost silently (logged, never delivered). On a parse 400 the fallback
sends the same text again WITHOUT parse_mode: formatting
stays where it works, delivery is guaranteed. No network — httpx
faked.
"""
import pytest

from app.config import settings
from app.services.telegram_bot import telegram_bot


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _ParseFailThenOk:
    """First call (with parse_mode) → 400 parse error; second (without) → ok."""

    def __init__(self):
        self.calls: list[dict] = []

    async def post(self, url, data=None, files=None):
        self.calls.append(dict(data))
        if "parse_mode" in data:
            return _Resp({
                "ok": False,
                "error_code": 400,
                "description": (
                    'Bad Request: can\'t parse entities: Unsupported start tag '
                    '"div" at byte offset 17'
                ),
            })
        return _Resp({"ok": True, "result": {"message_id": 77}})


class _Non400Fail:
    """A non-parse 400 error (e.g. topic closed) → NO fallback, one call."""

    def __init__(self):
        self.calls: list[dict] = []

    async def post(self, url, data=None, files=None):
        self.calls.append(dict(data))
        return _Resp({
            "ok": False,
            "error_code": 400,
            "description": "Bad Request: message thread not found",
        })


def _patch(monkeypatch, client):
    async def _fake_get_client():
        return client

    monkeypatch.setattr(telegram_bot, "_get_client", _fake_get_client)
    monkeypatch.setattr(settings, "telegram_chat_id", "123", raising=False)


@pytest.mark.asyncio
async def test_raw_angle_bracket_delivered_via_plaintext_retry(monkeypatch):
    client = _ParseFailThenOk()
    _patch(monkeypatch, client)

    body = "Rex: if a < b then <div> gilt"
    mid = await telegram_bot.send_message(body)

    assert mid == 77, "message must arrive, not get lost silently"
    assert len(client.calls) == 2, "exactly one fallback retry"
    assert "parse_mode" in client.calls[0]
    assert "parse_mode" not in client.calls[1], "retry without parse_mode"
    assert client.calls[1]["text"] == body, "identical text, only without formatting"


@pytest.mark.asyncio
async def test_thread_id_and_silence_survive_the_retry(monkeypatch):
    """The fallback must not lose routing (topic) and silence."""
    client = _ParseFailThenOk()
    _patch(monkeypatch, client)

    await telegram_bot.send_message(
        "a < b", message_thread_id=555, disable_notification=True
    )
    assert client.calls[1]["message_thread_id"] == 555
    assert client.calls[1]["disable_notification"] is True


@pytest.mark.asyncio
async def test_non_parse_400_does_not_retry(monkeypatch):
    """A 400 that has nothing to do with parsing is NOT repeated without parse_mode
    — the retry would fail just the same and only log twice."""
    client = _Non400Fail()
    _patch(monkeypatch, client)

    mid = await telegram_bot.send_message("hello")
    assert mid is None
    assert len(client.calls) == 1, "no fallback on a non-parse error"
