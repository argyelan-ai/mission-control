"""Silent delegation is a bug (live incident 2026-09-16).

`mc delegate --description "..."` ended with exit 0, without output and without
a created card. The original hypothesis "$ is swallowed by the shell"
was wrong (empirically refuted: a `$` in the description arrives unchanged
at the server). The real cause: `client._send` returned `None` on an empty
2xx body, `_emit(None)` is a silent no-op, and `_cmd_delegate`
ended with `return 0`.

Two layers close this now:
  1. `_send` fails hard on an empty 2xx body (unless the caller explicitly
     wants no body — `allow_empty`, e.g. the 204 of
     `GET /tasks/next` as "no work").
  2. `_require_result` catches the `null` body that passes layer 1
     (not empty, but literally "null").

The test runs a real local HTTP server (no mock of the HTTP layer)
and checks both directions plus the counter-check that a valid result
still passes and yields exit 0.
"""

import json
import os
import sys
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import pytest  # noqa: E402

from mc_cli.client import Client  # noqa: E402
from mc_cli.config import Config  # noqa: E402
from mc_cli.commands import _cmd_delegate, _require_result  # noqa: E402
from mc_cli.errors import ServerError  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    """Answers with the body/status that the respective test sets."""

    mode = "json201"

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)

        mode = _Handler.mode
        if mode == "json201":
            body = json.dumps(
                {"subtask_id": "s1", "assigned_to": "Dev", "your_status": "in_progress"}
            ).encode()
            self.send_response(201)
        elif mode == "empty201":
            body = b""
            self.send_response(201)
        elif mode == "empty204":
            body = b""
            self.send_response(204)
        elif mode == "null201":
            body = b"null"
            self.send_response(201)
        else:  # pragma: no cover - Sicherheitsnetz
            body = b"{}"
            self.send_response(201)

        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    do_PATCH = do_POST

    def log_message(self, *args):  # do not clutter the test run
        pass


@pytest.fixture(scope="module")
def stub_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def client(stub_server, monkeypatch):
    monkeypatch.setenv("MC_API_URL", stub_server)
    monkeypatch.setenv("MC_AGENT_TOKEN", "tok")
    return Client(Config.from_env())


@dataclass(frozen=True)
class _Cfg:
    board_id: str = "b1"
    task_id: str = "t1"

    def require_task_context(self):
        return self.board_id, self.task_id


class _Args:
    def __init__(self, **kw):
        defaults = dict(
            title="Sub",
            to="d5c1e6f0-9c2a-4b1a-8f0a-000000000001",
            description="Do the concrete thing please",
            priority=None,
            no_callback=False,
            origin_thread=None,
            parent=None,
            repo=None,
            no_repo_reason=None,
        )
        defaults.update(kw)
        self.__dict__.update(defaults)


# ── Schicht 1: leere 2xx-Bodies ──────────────────────────────────────────


@pytest.mark.parametrize("mode", ["empty201", "empty204"])
def test_empty_body_is_not_a_silent_success(client, mode):
    """The incident itself: the server confirms but delivers nothing. An
    exit 0 would be a lie — there is no evidence that a card was created."""
    _Handler.mode = mode
    with pytest.raises(ServerError) as exc:
        client.request("POST", "/api/v1/x", body={"a": 1})
    assert "empty response" in str(exc.value)
    assert exc.value.exit_code == 2


# ── Schicht 2: wortwoertliches `null` ────────────────────────────────────


def test_null_body_reaches_the_verb_and_is_caught_there(client):
    """`null` is NOT empty and passes `_send`. Exactly this gap is closed by
    `_require_result` — without it the second layer would be ineffective."""
    _Handler.mode = "null201"
    resp = client.request("POST", "/api/v1/x", body={"a": 1})
    assert resp is None  # layer 1 lets this through, as intended

    with pytest.raises(ServerError) as exc:
        _require_result(resp, verb="mc delegate")
    assert "unproven" in str(exc.value)
    assert exc.value.exit_code == 2


# ── Erlaubter Fall: echtes Ergebnis geht durch ───────────────────────────


def test_valid_json_still_passes(client):
    _Handler.mode = "json201"
    resp = client.request("POST", "/api/v1/x", body={"a": 1})
    assert resp == {"subtask_id": "s1", "assigned_to": "Dev", "your_status": "in_progress"}
    assert _require_result(resp, verb="mc delegate") is resp


def test_allow_empty_is_an_explicit_opt_in(client):
    """The 204 of `GET /tasks/next` deliberately means "no work" — a caller
    that expects this may get `None`. The default stays strict."""
    _Handler.mode = "empty204"
    assert client.request("POST", "/api/v1/x", allow_empty=True) is None


# ── The verb itself: end to end over real HTTP ───────────────────────────


def test_delegate_fails_loudly_on_empty_body(client):
    _Handler.mode = "empty201"
    with pytest.raises(ServerError):
        _cmd_delegate(_Args(), client, _Cfg())


def test_delegate_fails_loudly_on_null_body(client):
    _Handler.mode = "null201"
    with pytest.raises(ServerError) as exc:
        _cmd_delegate(_Args(), client, _Cfg())
    assert "unproven" in str(exc.value)


def test_delegate_succeeds_with_real_receipt(client, capsys):
    """Counter-check: with a real result exit 0 stays and the card number
    is on stdout — the fixes must not break the normal case."""
    _Handler.mode = "json201"
    rc = _cmd_delegate(_Args(), client, _Cfg())
    assert rc == 0
    assert "s1" in capsys.readouterr().out


# ── Mutation-Guard ───────────────────────────────────────────────────────


def test_require_result_is_not_a_noop():
    """Mutation guard: if `_require_result` were a pass-through, the
    `null` case would again end silently with 0. The contrast case pins down that
    the function raises on `None` and lets content through."""
    with pytest.raises(ServerError):
        _require_result(None, verb="mc delegate")
    payload = {"subtask_id": "s1"}
    assert _require_result(payload, verb="mc delegate") == payload


def test_shell_dollar_hypothesis_still_reaches_the_server(client):
    """The refuted hypothesis as a counter-check: a `$` in the description
    arrives unchanged. Had shell expansion been the cause,
    $TOKEN would have to be missing here — the opposite is recorded."""
    _Handler.mode = "json201"
    seen = {}

    class _Cap(Client):
        def request(self, method, path, body=None, **kw):
            seen["body"] = body
            return super().request(method, path, body=body, **kw)

    cap = _Cap(Config.from_env())
    _cmd_delegate(_Args(description="Kosten von $100 pruefen"), cap, _Cfg())
    assert seen["body"]["description"] == "Kosten von $100 pruefen"
