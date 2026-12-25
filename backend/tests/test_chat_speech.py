"""Reading an answer aloud: text in, audio out — local only, never a quiet detour.

``POST /api/v1/chat/speech`` takes the text of an answer and gives back audio.
Rules pinned here, each with a test that breaks when the rule is broken:

* it asks the local speech service and NO other address, whatever keys exist;
* a service that is off is "off": a clear refusal, no substitute voice;
* login and the length limits hold before the service is called;
* the text is cleaned in code first: the service never hears code or markup.
"""
from __future__ import annotations

import json
import socket
import threading

import httpx
import pytest
from httpx import AsyncClient

from app.config import settings
from app.services import speech
from app.services.speech import local as local_mod

URL = "/api/v1/chat/speech"
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 40


@pytest.fixture(autouse=True)
def _settings():
    keep = (
        settings.tts_base_url, settings.openai_api_key, settings.speech_provider,
        settings.speech_max_chars, settings.speech_max_input_chars,
    )
    settings.tts_base_url = "http://tts.local.test:8587/v1"
    settings.speech_provider = "local"
    yield
    (
        settings.tts_base_url, settings.openai_api_key, settings.speech_provider,
        settings.speech_max_chars, settings.speech_max_input_chars,
    ) = keep


class _Service:
    def __init__(self, reply):
        self.reply = reply
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.fixture
def service(monkeypatch):
    def _install(reply):
        svc = _Service(reply)
        monkeypatch.setattr(local_mod, "_transport", lambda: httpx.MockTransport(svc))
        return svc

    return _install


def _post(client: AsyncClient, text="Hallo zusammen.", **extra):  # lang-de-ok
    return client.post(URL, json={"text": text, **extra})


async def test_needs_a_login(client: AsyncClient):
    r = await _post(client)
    assert r.status_code in (401, 403)
    s = await client.get(URL + "/status")
    assert s.status_code in (401, 403)


async def test_audio_comes_back(auth_client, service):
    svc = service(httpx.Response(200, content=WAV, headers={"content-type": "audio/wav"}))
    r = await _post(auth_client)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("audio/wav")
    assert r.content == WAV
    assert r.headers.get("cache-control") == "no-store"
    assert [str(q.url) for q in svc.requests] == ["http://tts.local.test:8587/v1/audio/speech"]
    assert json.loads(svc.requests[0].content)["input"] == "Hallo zusammen."  # lang-de-ok


async def test_the_service_hears_cleaned_text_never_code_or_markup(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    md = "## Done\n\nSee [the docs](https://example.com/x).\n\n```sh\nrm -rf /\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
    r = await _post(auth_client, md, language="en")
    assert r.status_code == 200
    heard = json.loads(svc.requests[0].content)["input"]
    for bad in ("rm -rf", "```", "http", "|", "##", "]("):
        assert bad not in heard
    assert "the docs" in heard and "code block" in heard and "table" in heard


async def test_cleaning_runs_off_the_event_loop(auth_client, service, monkeypatch):
    service(httpx.Response(200, content=WAV))
    from app.routers import chat_speech

    real = chat_speech.clean_for_speech
    seen: dict[str, int] = {}

    def spy(text, language=None):
        seen["thread"] = threading.get_ident()
        return real(text, language)

    monkeypatch.setattr(chat_speech, "clean_for_speech", spy)
    main = threading.get_ident()
    r = await _post(auth_client, "Hallo zusammen.")  # lang-de-ok
    assert r.status_code == 200
    assert seen["thread"] != main


async def test_service_off_says_so_and_nothing_else_is_tried(auth_client, service):
    service(httpx.ConnectError("refused"))
    r = await _post(auth_client)
    assert r.status_code == 503
    assert r.json()["detail"]["reason"] == "service_off"


@pytest.mark.parametrize("error", [httpx.ReadError, httpx.WriteError, httpx.DecodingError])
async def test_a_service_that_goes_away_in_the_middle_is_off_too(auth_client, service, error):
    service(error("gone"))
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "service_off")


async def test_a_slow_service_is_called_slow(auth_client, service):
    service(httpx.ReadTimeout("slow"))
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "service_slow")


async def test_no_address_set_says_so(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    settings.tts_base_url = ""
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "service_off")
    assert svc.requests == []


@pytest.mark.parametrize("answer", [b"", b"not audio at all"])
async def test_an_answer_that_is_not_audio_is_a_failure(auth_client, service, answer):
    service(httpx.Response(200, content=answer))
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (502, "speech_failed")


async def test_service_error_is_a_failure_not_an_outage(auth_client, service):
    service(httpx.Response(500, json={"error": "RuntimeError"}))
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (502, "speech_failed")


async def test_too_long_by_the_service(auth_client, service):
    service(httpx.Response(413, json={"error": "too long"}))
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (413, "too_long")


async def test_length_limit_holds_before_the_service_is_asked(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    settings.speech_max_chars = 50
    r = await _post(auth_client, "word " * 20)
    assert (r.status_code, r.json()["detail"]["reason"]) == (413, "too_long")
    assert svc.requests == []
    ok = await _post(auth_client, "word " * 9)
    assert ok.status_code == 200


async def test_the_limit_counts_what_is_said_not_the_markup(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    settings.speech_max_chars = 80
    code = "```\n" + "x = 1\n" * 100 + "```"
    r = await _post(auth_client, "Short.\n\n" + code)
    assert r.status_code == 200
    assert len(svc.requests) == 1


async def test_the_raw_input_has_a_bound_too(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    settings.speech_max_input_chars = 100
    r = await _post(auth_client, "a" * 101)
    assert (r.status_code, r.json()["detail"]["reason"]) == (413, "too_long")
    assert svc.requests == []


async def test_nothing_to_say_is_refused_not_sent(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    r = await _post(auth_client, "✅ \U0001F680")
    assert (r.status_code, r.json()["detail"]["reason"]) == (422, "nothing_to_say")
    assert svc.requests == []


async def test_an_empty_text_is_refused(auth_client, service):
    r = await _post(auth_client, "   ")
    assert r.status_code == 422


async def test_a_bad_language_is_refused(auth_client, service):
    r = await _post(auth_client, "Hi", language="../etc")
    assert r.status_code == 422


async def test_a_provider_that_is_not_registered_is_refused_not_replaced(auth_client, service):
    svc = service(httpx.Response(200, content=WAV))
    settings.speech_provider = "cloud-voice"
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "provider_unknown")
    assert svc.requests == []


async def test_nothing_is_stored(auth_client, service, tmp_path, monkeypatch):
    service(httpx.Response(200, content=WAV))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    r = await _post(auth_client)
    assert r.status_code == 200
    assert list(tmp_path.iterdir()) == []


async def test_status_is_available_when_the_service_answers(auth_client, service):
    service(httpx.Response(200, json={"ok": True}))
    r = await auth_client.get(URL + "/status")
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is True and body["provider"] == "local"
    assert body["max_chars"] == settings.speech_max_chars


async def test_status_is_unavailable_when_the_service_is_off(auth_client, service):
    service(httpx.ConnectError("refused"))
    r = await auth_client.get(URL + "/status")
    assert r.status_code == 200 and r.json()["available"] is False


# ── THE rule: no other address, whatever else is configured ───────────────


async def test_service_off_contacts_no_other_address(auth_client, monkeypatch):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()  # nothing listens here now
    settings.tts_base_url = f"http://127.0.0.1:{port}/v1"
    settings.openai_api_key = "sk-test-not-real"

    seen: list[str] = []
    real_send = httpx.AsyncClient.send

    async def spy(self, request, **kw):
        if request.url.host != "test":  # the test client's own call
            seen.append(str(request.url))
        return await real_send(self, request, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "send", spy)
    r = await _post(auth_client)
    assert r.status_code == 503
    assert r.json()["detail"]["reason"] == "service_off"
    assert seen, "the spy saw nothing: the test proves nothing"
    assert all(u.startswith(f"http://127.0.0.1:{port}/") for u in seen), seen


def test_the_registry_knows_only_what_is_registered():
    assert speech.registered() == ["local"]
