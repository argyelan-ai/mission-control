"""Dictation: a recording in, text out — local only, never a quiet detour.

``POST /api/v1/chat/dictation`` takes the recording of the composer's
microphone and gives back text for the message field. Three rules are pinned
here, each with a test that breaks when the rule is broken:

* it asks the local speech service and NO other address, whatever keys exist;
* when the service is off the answer says so and the recording is not lost on
  the server side (the server never keeps one — the device does);
* limits and login hold before the service is called.
"""
from __future__ import annotations

import socket

import httpx
import pytest
from httpx import AsyncClient

from app.config import settings
from app.services import dictation
from app.services.dictation import local as local_mod

URL = "/api/v1/chat/dictation"
MP4 = ("rec.mp4", b"\x00\x00\x00\x18ftypmp42" + b"x" * 64, "audio/mp4")
WEBM = ("rec.webm", b"\x1aE\xdf\xa3" + b"x" * 64, "audio/webm;codecs=opus")


@pytest.fixture(autouse=True)
def _settings():
    keep = (
        settings.stt_base_url, settings.stt_model, settings.openai_api_key,
        settings.dictation_provider, settings.dictation_max_bytes,
        settings.dictation_max_seconds,
    )
    settings.stt_base_url = "http://stt.local.test:8585/v1"
    settings.stt_model = ""
    settings.dictation_provider = "local"
    yield
    (
        settings.stt_base_url, settings.stt_model, settings.openai_api_key,
        settings.dictation_provider, settings.dictation_max_bytes,
        settings.dictation_max_seconds,
    ) = keep


class _Service:
    """Stands in for the local speech service; records what it was asked."""

    def __init__(self, reply: httpx.Response | Exception):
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


def _post(client: AsyncClient, upload=MP4, **params):
    name, data, ctype = upload
    return client.post(URL, files={"file": (name, data, ctype)}, params=params)


async def test_needs_a_login(client: AsyncClient):
    r = await _post(client)
    assert r.status_code in (401, 403)


async def test_text_comes_back_for_an_iphone_recording(auth_client, service):
    svc = service(httpx.Response(200, json={"text": " Hallo Welt "}))
    r = await _post(auth_client, MP4)
    assert r.status_code == 200
    assert r.json() == {"text": "Hallo Welt", "provider": "local"}
    (sent,) = svc.requests
    assert str(sent.url) == "http://stt.local.test:8585/v1/audio/transcriptions"
    # The service converts by file ending, so the ending must be right — and
    # must come from the content type, never from what the client named it.
    assert b'filename="dictation.m4a"' in sent.content


async def test_webm_recording_keeps_its_ending(auth_client, service):
    svc = service(httpx.Response(200, json={"text": "x"}))
    r = await _post(auth_client, WEBM)
    assert r.status_code == 200
    assert b'filename="dictation.webm"' in svc.requests[0].content


async def test_silence_is_an_empty_answer_not_an_error(auth_client, service):
    service(httpx.Response(200, json={"text": "  "}))
    r = await _post(auth_client)
    assert r.status_code == 200
    assert r.json() == {"text": "", "provider": "local", "empty": True}


async def test_service_off_says_so(auth_client, service):
    service(httpx.ConnectError("refused"))
    r = await _post(auth_client)
    assert r.status_code == 503
    assert r.json()["detail"]["reason"] == "service_off"


@pytest.mark.parametrize("error", [httpx.ReadError, httpx.WriteError, httpx.WriteTimeout, httpx.DecodingError])
async def test_a_service_that_goes_away_in_the_middle_is_off_too(auth_client, service, error):
    service(error("gone"))
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "service_off")


async def test_a_slow_service_is_called_slow(auth_client, service):
    service(httpx.ReadTimeout("slow"))
    r = await _post(auth_client)
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "service_slow")


@pytest.mark.parametrize("answer", [["a"], "a", None, {}, {"text": None}, {"text": 5}])
async def test_an_answer_of_another_shape_is_a_failure_not_silence(auth_client, service, answer):
    service(httpx.Response(200, json=answer))
    r = await _post(auth_client)
    assert r.status_code >= 500 and r.json()["detail"]["reason"] == "transcription_failed"


async def test_no_address_set_says_so(auth_client, service):
    svc = service(httpx.Response(200, json={"text": "x"}))
    settings.stt_base_url = ""
    r = await _post(auth_client)
    assert r.status_code == 503
    assert r.json()["detail"]["reason"] == "service_off"
    assert svc.requests == []


async def test_service_error_is_a_failure_not_an_outage(auth_client, service):
    service(httpx.Response(500, json={"error": "RuntimeError"}))
    r = await _post(auth_client)
    assert r.status_code == 502
    assert r.json()["detail"]["reason"] == "transcription_failed"


async def test_unreadable_recording_is_refused_by_the_service(auth_client, service):
    service(httpx.Response(400, json={"error": "bad"}))
    r = await _post(auth_client)
    assert r.status_code == 422
    assert r.json()["detail"]["reason"] == "unreadable"


async def test_too_long_by_the_service(auth_client, service):
    service(httpx.Response(413, json={"error": "too long"}))
    r = await _post(auth_client)
    assert r.status_code == 413
    assert r.json()["detail"]["reason"] == "too_long"


async def test_size_limit_holds_before_the_service_is_asked(auth_client, service):
    svc = service(httpx.Response(200, json={"text": "x"}))
    settings.dictation_max_bytes = 100
    r = await _post(auth_client, ("rec.mp4", b"y" * 101, "audio/mp4"))
    assert r.status_code == 413
    assert r.json()["detail"]["reason"] == "too_large"
    assert svc.requests == []


async def test_reported_length_limit_holds_before_the_service_is_asked(auth_client, service):
    svc = service(httpx.Response(200, json={"text": "x"}))
    settings.dictation_max_seconds = 60
    r = await _post(auth_client, MP4, duration_ms=60_001)
    assert r.status_code == 413
    assert r.json()["detail"]["reason"] == "too_long"
    assert svc.requests == []
    ok = await _post(auth_client, MP4, duration_ms=60_000)
    assert ok.status_code == 200


async def test_other_file_types_are_refused(auth_client, service):
    svc = service(httpx.Response(200, json={"text": "x"}))
    r = await _post(auth_client, ("a.png", b"\x89PNG", "image/png"))
    assert r.status_code == 415
    assert r.json()["detail"]["reason"] == "unsupported_type"
    assert svc.requests == []


async def test_empty_recording_is_refused(auth_client, service):
    svc = service(httpx.Response(200, json={"text": "x"}))
    r = await _post(auth_client, ("rec.mp4", b"", "audio/mp4"))
    assert r.status_code == 422
    assert r.json()["detail"]["reason"] == "unreadable"
    assert svc.requests == []


async def test_a_provider_that_is_not_registered_is_refused_not_replaced(auth_client, service):
    svc = service(httpx.Response(200, json={"text": "x"}))
    settings.dictation_provider = "cloud"
    r = await _post(auth_client)
    assert r.status_code == 503
    assert r.json()["detail"]["reason"] == "provider_unknown"
    assert svc.requests == []


async def test_the_server_keeps_no_recording(auth_client, service, tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    service(httpx.Response(200, json={"text": "x"}))
    r = await _post(auth_client)
    assert r.status_code == 200
    assert list(tmp_path.iterdir()) == []


# ── the status check (the microphone asks once before it records) ─────────


async def test_status_is_available_when_the_service_answers(auth_client, service):
    svc = service(httpx.Response(200, json={"ok": True}))
    r = await auth_client.get(URL + "/status")
    assert r.status_code == 200
    assert r.json() == {"available": True, "provider": "local", "max_seconds": settings.dictation_max_seconds, "live": False, "where": "home"}
    assert str(svc.requests[0].url) == "http://stt.local.test:8585/health"


async def test_status_is_unavailable_when_the_service_is_off(auth_client, service):
    service(httpx.ConnectError("refused"))
    r = await auth_client.get(URL + "/status")
    assert r.status_code == 200
    assert r.json() == {"available": False, "provider": "local", "max_seconds": settings.dictation_max_seconds, "live": False, "where": "home"}


# ── THE rule: no other address, whatever else is configured ───────────────


async def test_service_off_contacts_no_other_address(auth_client, monkeypatch):
    """Local service down, a cloud key present, the old chain importable: the
    only address anything may try is the configured one — and the cloud
    function of the shared chain is never called."""
    from jarvis_core import brain

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()  # nothing listens here now
    settings.stt_base_url = f"http://127.0.0.1:{port}/v1"
    settings.openai_api_key = "sk-test-not-real"

    seen: list[str] = []
    real_send = httpx.AsyncClient.send

    async def spy(self, request, **kw):
        if request.url.host != "test":  # the test client's own call
            seen.append(str(request.url))
        return await real_send(self, request, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "send", spy)

    def boom(*a, **k):
        raise AssertionError("the cloud chain was called")

    monkeypatch.setattr(brain, "transcribe_audio", boom)

    r = await _post(auth_client)
    assert r.status_code == 503
    assert r.json()["detail"]["reason"] == "service_off"
    assert seen, "the spy saw nothing: the test proves nothing"
    assert all(u.startswith(f"http://127.0.0.1:{port}/") for u in seen), seen


def test_the_registry_knows_only_what_is_registered():
    assert dictation.registered() == ["elevenlabs", "local"]
