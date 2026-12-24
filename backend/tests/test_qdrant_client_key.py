"""Every real user of qdrant sends the key, and a refusal says what to do
without saying the key."""
import asyncio
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.config import Settings
from app.services import qdrant_service as qs

KEY = "k3y-" + "a1b2" * 8
WRONG = "wr0ng-" + "c3d4" * 8


class _Fake(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *a):  # silence
        pass

    def do_GET(self):
        _Fake.seen.append(self.headers.get("api-key"))
        if self.path == "/":
            body, code = {"title": "qdrant", "version": "1.19.2"}, 200
        elif self.headers.get("api-key") == KEY:
            body, code = {"result": {"collections": []}, "status": "ok", "time": 0}, 200
        else:
            raw = b"Invalid API key or JWT"
            self.send_response(401)
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(raw)

    do_POST = do_GET


@pytest.fixture()
def server():
    _Fake.seen = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Fake)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv.server_address[1]
    srv.shutdown()


def _settings(port, key):
    return Settings(_env_file=None, qdrant_host="127.0.0.1", qdrant_port=port, qdrant_api_key=key)


def test_the_client_sends_the_key(server):
    async def go():
        c = qs.make_qdrant_client(_settings(server, KEY))
        return await c.get_collections()

    assert asyncio.run(go()).collections == []
    assert KEY in _Fake.seen


def test_no_key_configured_sends_no_header(server):
    async def go():
        c = qs.make_qdrant_client(_settings(server, ""))
        with pytest.raises(Exception):
            await c.get_collections()

    asyncio.run(go())
    assert KEY not in _Fake.seen and "" not in _Fake.seen
    assert _Fake.seen.count(None) >= 1


def test_the_service_client_is_built_from_the_setting(server, monkeypatch):
    monkeypatch.setenv("QDRANT_HOST", "127.0.0.1")
    monkeypatch.setenv("QDRANT_PORT", str(server))
    monkeypatch.setenv("QDRANT_API_KEY", KEY)
    svc = qs.QdrantService()

    async def go():
        c = await svc._get_client()
        return await c.get_collections()

    assert asyncio.run(go()).collections == []


def test_a_wrong_key_gives_a_clear_message_without_any_key(server, caplog, monkeypatch):
    monkeypatch.setenv("QDRANT_HOST", "127.0.0.1")
    monkeypatch.setenv("QDRANT_PORT", str(server))
    monkeypatch.setenv("QDRANT_API_KEY", WRONG)
    svc = qs.QdrantService()
    caplog.set_level(logging.DEBUG)

    async def go():
        assert await svc.query("semantic", vector=[0.0] * qs.EMBED_DIM, top_k=3) == []
        await svc.delete("semantic", "id-1")

    asyncio.run(go())
    text = caplog.text
    assert text.count("Qdrant refused the key") >= 2  # query and delete both say it
    assert "QDRANT_API_KEY" in text
    assert WRONG not in text and KEY not in text


def test_describe_error_names_the_fix_and_hides_the_key():
    from qdrant_client.http.exceptions import UnexpectedResponse

    exc = UnexpectedResponse(401, "Unauthorized", b"Invalid API key or JWT", {})
    msg = qs.describe_qdrant_error(exc)
    assert "QDRANT_API_KEY" in msg and "401" in msg and "Invalid" not in msg, "the answer of the database is dropped"
    other = qs.describe_qdrant_error(RuntimeError("boom"))
    assert other == "boom"


def test_the_key_stays_out_of_the_settings_text():
    s = Settings(_env_file=None, qdrant_api_key=KEY)
    assert KEY not in repr(s) and KEY not in str(s) and KEY not in s.model_dump_json()


def test_vault_embeddings_error_text_hides_the_key():
    from app.services.vault_embeddings import VaultEmbeddings
    from qdrant_client.http.exceptions import UnexpectedResponse

    class Boom:
        async def get_collections(self):
            raise UnexpectedResponse(401, "Unauthorized", b"Invalid API key or JWT", {})

    ve = VaultEmbeddings(dgx_client=None, qdrant_client=Boom())
    err = asyncio.run(ve._ensure_collection())
    assert "QDRANT_API_KEY" in err and KEY not in err


def test_a_wrong_key_at_index_setup_is_a_warning_not_a_debug_line(server, caplog, monkeypatch):
    monkeypatch.setenv("QDRANT_HOST", "127.0.0.1")
    monkeypatch.setenv("QDRANT_PORT", str(server))
    monkeypatch.setenv("QDRANT_API_KEY", WRONG)
    svc = qs.QdrantService()
    caplog.set_level(logging.WARNING)

    class Refusing:
        async def create_payload_index(self, **kw):
            from qdrant_client.http.exceptions import UnexpectedResponse
            raise UnexpectedResponse(401, "Unauthorized", b"Invalid API key or JWT", {})

    async def go():
        svc._client = Refusing()
        svc._collections_ready = True
        await svc.ensure_payload_indexes()

    asyncio.run(go())
    assert caplog.text.count("Qdrant refused the key") == 1  # said once, not six times
    assert WRONG not in caplog.text
