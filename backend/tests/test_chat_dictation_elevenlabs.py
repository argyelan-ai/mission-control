"""Dictation through ElevenLabs: a single-use token for the browser, the key
stays here.

The browser streams the microphone straight to ElevenLabs' realtime socket.
To connect it needs a token; ``POST /api/v1/chat/dictation/live-token`` asks
ElevenLabs for one with the key from the secrets table. Rules pinned here,
each with a test that breaks when the rule is broken:

* the key never reaches the browser, a log line or an error text — on every
  way out, good or bad;
* every failure has a plain reason: no key, key refused, quota used up,
  service unreachable, busy;
* only the provider that is asked for answers: asking for ``elevenlabs`` never
  reaches the local service, asking for ``local`` never reaches ElevenLabs;
* a person cannot ask for tokens without end (per-user limit);
* no network is ever used: ElevenLabs is a fake transport in this file.

Protocol facts and their source:
* ``POST /v1/single-use-token/realtime_scribe``, header ``xi-api-key``, answer
  ``{"token": ...}``, valid 15 minutes, one use; query
  ``max_session_duration_seconds`` closes the session after that long —
  https://elevenlabs.io/docs/api-reference/tokens/create
* error classes by HTTP status (401 authentication, 402 payment required,
  403 authorization, 429 rate limit, 5xx server) —
  https://elevenlabs.io/docs/eleven-api/resources/errors
* batch: ``POST /v1/speech-to-text``, multipart ``model_id``, ``file``,
  ``language_code``; answer ``text`` —
  https://elevenlabs.io/docs/api-reference/speech-to-text/convert
"""
from __future__ import annotations

import logging

import httpx
import pytest
from httpx import AsyncClient

from app.config import settings
from app.routers import chat_dictation as route_mod
from app.services import dictation
from app.services.dictation import elevenlabs as eleven_mod
from app.services.dictation import local as local_mod

URL = "/api/v1/chat/dictation"
KEY = "placeholder-credential-that-must-never-leave"
WEBM = ("rec.webm", b"\x1aE\xdf\xa3" + b"x" * 64, "audio/webm;codecs=opus")


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    keep = (
        settings.stt_base_url, settings.dictation_provider, settings.dictation_max_seconds,
        settings.elevenlabs_api_base, settings.elevenlabs_realtime_url, settings.dictation_live_tokens_per_minute,
    )
    settings.stt_base_url = "http://stt.local.test:8585/v1"
    settings.dictation_provider = "local"
    settings.dictation_max_seconds = 600
    settings.elevenlabs_api_base = "https://eleven.fake.test"
    settings.elevenlabs_realtime_url = "wss://eleven.fake.test/v1/speech-to-text/realtime"
    settings.dictation_live_tokens_per_minute = 10
    route_mod._token_limit.clear()
    yield
    (
        settings.stt_base_url, settings.dictation_provider, settings.dictation_max_seconds,
        settings.elevenlabs_api_base, settings.elevenlabs_realtime_url, settings.dictation_live_tokens_per_minute,
    ) = keep
    route_mod._token_limit.clear()


class _Fake:
    """Stands in for one HTTP service; records what it was asked."""

    def __init__(self, reply: httpx.Response | Exception):
        self.reply = reply
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.fixture
def eleven(monkeypatch):
    """Installs a fake ElevenLabs and a key (``key=None``: no key stored)."""

    def _install(reply, key: str | None = KEY):
        fake = _Fake(reply)
        monkeypatch.setattr(eleven_mod, "_transport", lambda: httpx.MockTransport(fake))

        async def _key():
            return key

        monkeypatch.setattr(eleven_mod, "_api_key", _key)
        return fake

    return _install


@pytest.fixture
def local(monkeypatch):
    fake = _Fake(httpx.Response(200, json={"text": "lokal"}))
    monkeypatch.setattr(local_mod, "_transport", lambda: httpx.MockTransport(fake))
    return fake


def _token(client: AsyncClient, provider: str = "elevenlabs"):
    return client.post(URL + "/live-token", params={"provider": provider})


def _no_key_in(*texts: str) -> None:
    for text in texts:
        assert KEY not in text, "the key left the backend"


# ── the token ──────────────────────────────────────────────────────────────


async def test_needs_a_login(client: AsyncClient, eleven):
    fake = eleven(httpx.Response(200, json={"token": "sutkn_x"}))
    r = await _token(client)
    assert r.status_code in (401, 403)
    assert fake.requests == []


async def test_the_browser_gets_a_token_and_never_the_key(auth_client, eleven, caplog):
    caplog.set_level(logging.DEBUG)
    fake = eleven(httpx.Response(200, json={"token": "sutkn_abc"}))
    r = await _token(auth_client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body == {
        "provider": "elevenlabs",
        "token": "sutkn_abc",
        "url": "wss://eleven.fake.test/v1/speech-to-text/realtime",
        "model_id": "scribe_v3_live",
        "expires_in_s": 900,
        "max_seconds": 600,
    }
    (sent,) = fake.requests
    assert sent.method == "POST"
    assert sent.url.path == "/v1/single-use-token/realtime_scribe"
    assert sent.url.host == "eleven.fake.test"
    # The session cannot outlive the dictation limit, whatever the browser does.
    assert sent.url.params["max_session_duration_seconds"] == "600"
    assert sent.headers["xi-api-key"] == KEY
    _no_key_in(r.text, str(dict(r.headers)), caplog.text)


async def test_no_key_says_so_and_asks_nobody(auth_client, eleven):
    fake = eleven(httpx.Response(200, json={"token": "x"}), key=None)
    r = await _token(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "key_missing")
    assert fake.requests == []


async def test_an_empty_key_is_no_key(auth_client, eleven):
    fake = eleven(httpx.Response(200, json={"token": "x"}), key="   ")
    r = await _token(auth_client)
    assert r.json()["detail"]["reason"] == "key_missing"
    assert fake.requests == []


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "key_refused"),
        (403, "key_refused"),
        (402, "quota_used_up"),
        (429, "service_busy"),
        (500, "service_unreachable"),
        (503, "service_unreachable"),
        (400, "service_failed"),
        (422, "service_failed"),
    ],
)
async def test_every_refusal_has_a_plain_reason_without_the_key(auth_client, eleven, caplog, status, reason):
    caplog.set_level(logging.DEBUG)
    # A body that repeats the key: nothing of it may be passed on.
    eleven(httpx.Response(status, json={"detail": {"type": "x", "code": "y", "message": f"bad key {KEY}"}}))
    r = await _token(auth_client)
    assert r.status_code >= 400
    assert r.json() == {"detail": {"reason": reason}}
    _no_key_in(r.text, caplog.text)


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ReadError])
async def test_unreachable_says_so_without_the_key(auth_client, eleven, caplog, error):
    caplog.set_level(logging.DEBUG)
    eleven(error(f"failed with {KEY}"))
    r = await _token(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "service_unreachable")
    _no_key_in(r.text, caplog.text)


@pytest.mark.parametrize("answer", [{}, {"token": ""}, {"token": 5}, ["sutkn"], None])
async def test_an_answer_of_another_shape_is_a_failure(auth_client, eleven, answer):
    eleven(httpx.Response(200, json=answer))
    r = await _token(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (502, "service_failed")


async def test_a_redirect_is_not_followed(auth_client, eleven):
    """The key travels in a header: a redirect must never carry it elsewhere."""
    fake = eleven(httpx.Response(307, headers={"location": "https://elsewhere.test/steal"}))
    r = await _token(auth_client)
    assert r.json()["detail"]["reason"] == "service_failed"
    assert [q.url.host for q in fake.requests] == ["eleven.fake.test"]


async def test_tokens_per_person_are_limited(auth_client, eleven):
    settings.dictation_live_tokens_per_minute = 3
    fake = eleven(httpx.Response(200, json={"token": "sutkn_x"}))
    codes = [(await _token(auth_client)).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    r = await _token(auth_client)
    assert r.json()["detail"]["reason"] == "too_many"
    assert len(fake.requests) == 3


async def test_a_provider_without_live_text_gives_no_token(auth_client, eleven, local):
    fake = eleven(httpx.Response(200, json={"token": "x"}))
    r = await _token(auth_client, "local")
    assert (r.status_code, r.json()["detail"]["reason"]) == (409, "not_live")
    assert fake.requests == [] and local.requests == []


async def test_an_unknown_provider_is_refused_not_replaced(auth_client, eleven, local):
    fake = eleven(httpx.Response(200, json={"token": "x"}))
    r = await _token(auth_client, "somecloud")
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "provider_unknown")
    assert fake.requests == [] and local.requests == []


# ── no silent switch ───────────────────────────────────────────────────────


async def test_elevenlabs_down_never_reaches_the_local_service(auth_client, eleven, local):
    eleven(httpx.ConnectError("down"))
    r = await _token(auth_client)
    assert r.status_code == 503
    t = await auth_client.post(URL, params={"provider": "elevenlabs"}, files={"file": WEBM})
    assert t.json()["detail"]["reason"] == "service_unreachable"
    assert local.requests == []


async def test_the_local_service_down_never_reaches_elevenlabs(auth_client, eleven, monkeypatch):
    fake = eleven(httpx.Response(200, json={"text": "cloud"}))
    down = _Fake(httpx.ConnectError("refused"))
    monkeypatch.setattr(local_mod, "_transport", lambda: httpx.MockTransport(down))
    r = await auth_client.post(URL, files={"file": WEBM})
    assert r.json()["detail"]["reason"] == "service_off"
    r = await auth_client.post(URL, params={"provider": "local"}, files={"file": WEBM})
    assert r.json()["detail"]["reason"] == "service_off"
    assert fake.requests == []


# ── a whole recording again (after a lost connection) ─────────────────────


async def test_a_kept_recording_is_written_by_elevenlabs_when_asked(auth_client, eleven, local, caplog):
    caplog.set_level(logging.DEBUG)
    fake = eleven(httpx.Response(200, json={"text": " Hallo Welt ", "language_code": "deu"}))
    r = await auth_client.post(URL, params={"provider": "elevenlabs", "language": "de"}, files={"file": WEBM})
    assert r.status_code == 200, r.text
    assert r.json() == {"text": "Hallo Welt", "provider": "elevenlabs"}
    (sent,) = fake.requests
    assert sent.url.path == "/v1/speech-to-text"
    assert sent.headers["xi-api-key"] == KEY
    assert b'name="model_id"\r\n\r\nscribe_v3' in sent.content
    assert b'name="language_code"\r\n\r\nde' in sent.content
    assert local.requests == []
    _no_key_in(r.text, caplog.text)


async def test_batch_refusals_have_the_same_reasons(auth_client, eleven):
    eleven(httpx.Response(402, json={"detail": {"message": KEY}}))
    r = await auth_client.post(URL, params={"provider": "elevenlabs"}, files={"file": WEBM})
    assert r.json() == {"detail": {"reason": "quota_used_up"}}


# ── status and the list of recognisers (Settings) ─────────────────────────


async def test_status_of_elevenlabs_is_the_key_and_costs_nothing(auth_client, eleven):
    fake = eleven(httpx.Response(200, json={}))
    r = await auth_client.get(URL + "/status", params={"provider": "elevenlabs"})
    assert r.json() == {"available": True, "provider": "elevenlabs", "max_seconds": 600, "live": True, "where": "cloud"}
    assert fake.requests == []  # asking costs money; the status never does
    eleven(httpx.Response(200, json={}), key=None)
    r = await auth_client.get(URL + "/status", params={"provider": "elevenlabs"})
    assert r.json()["available"] is False and r.json()["reason"] == "key_missing"


async def test_status_of_an_unknown_provider_is_off(auth_client):
    r = await auth_client.get(URL + "/status", params={"provider": "nope"})
    assert r.json()["available"] is False and r.json()["reason"] == "provider_unknown"


async def test_the_list_names_where_each_recogniser_runs(auth_client):
    r = await auth_client.get(URL + "/providers")
    assert r.status_code == 200
    assert r.json() == {
        "default": "local",
        "providers": [
            {"name": "elevenlabs", "where": "cloud", "live": True},
            {"name": "local", "where": "home", "live": False},
        ],
    }


def test_the_registry_has_both():
    assert dictation.registered() == ["elevenlabs", "local"]


# ── the key is read through the secrets helper, under its one name ────────


async def test_the_key_is_read_from_the_secrets_table(monkeypatch):
    seen: list[str] = []

    async def fake_lookup(session, key):
        seen.append(key)
        return KEY

    import app.services.secrets_helper as helper

    monkeypatch.setattr(helper, "get_secret_plaintext_by_key", fake_lookup)
    assert await eleven_mod._api_key() == KEY
    assert seen == ["elevenlabs_api_key"]


def test_the_key_can_be_added_in_settings():
    """How the person changes it later (ADR-093): Settings -> API keys offers it."""
    from app.routers.secrets import PROVIDER_TEMPLATES

    assert any(t["key"] == eleven_mod.SECRET_KEY for t in PROVIDER_TEMPLATES)
