"""Chat over ACP (PR B) — transport layer + headless detection.

Three layers, all without a real container and without a real host:

1. ``headless_chat_kind`` / ``Agent.headless_chat`` — the truth table from
   the specification (docs/specs/chat-over-acp.md), incl. sabotage: the
   global emergency exit OMP_DRIVER_DEFAULT=native puts the whole omp squad
   back on the TUI path.
2. ``DockerCtlTransport`` — argv construction, JSON evaluation, exit 3 (socket dead).
   The subprocess is mocked; a ``docker exec`` never runs here.
3. ``HttpCtlTransport`` — URL/body against an ``httpx.MockTransport``.

Slugs are deliberately made up (``acp-one``/``hermes``), not those of the real
fleet — the same rule as in the rest of the test suite.
"""
from __future__ import annotations

import json

import httpx
import pytest

# asyncio_mode = "auto" (pyproject): async tests need no marker,
# and half of them here are deliberately synchronous (pure functions).


class _StubAgent:
    """Duck-typed replacement for the agent row — exactly the three fields
    that ``headless_chat_kind`` reads."""

    def __init__(self, slug=None, agent_runtime="cli-bridge", harness="omp"):
        self.slug = slug
        self.agent_runtime = agent_runtime
        self.harness = harness


@pytest.fixture
def acp_slug():
    """Neutral slugs — under ADR-084 the driver hangs on the harness, the
    name is irrelevant for the decision."""
    return "acp-one"


# ══════════════════════════════════════════════════════════════════════════
# Wahrheitstabelle: wer chattet kopflos?
# ══════════════════════════════════════════════════════════════════════════


def test_headless_kind_docker_for_omp_agent(acp_slug):
    """ADR-084: ACP is a property of the omp harness — every omp agent
    (even a freshly created one) chats headless."""
    from app.services.acp_chat_transport import headless_chat_kind

    agent = _StubAgent(slug=acp_slug, agent_runtime="cli-bridge", harness="omp")
    assert headless_chat_kind(agent) == "acp-docker"


def test_headless_kind_none_under_global_native_rollback(acp_slug, monkeypatch):
    """Sabotage: OMP_DRIVER_DEFAULT=native is the ONE global emergency exit —
    the whole omp squad falls back to the TUI path, without a name list."""
    from app import config
    from app.services.acp_chat_transport import headless_chat_kind

    monkeypatch.setattr(config.settings, "omp_driver_default", "native")
    agent = _StubAgent(slug=acp_slug, agent_runtime="cli-bridge", harness="omp")
    assert headless_chat_kind(agent) is None


def test_headless_kind_none_for_claude_harness(acp_slug):
    from app.services.acp_chat_transport import headless_chat_kind

    agent = _StubAgent(slug=acp_slug, agent_runtime="cli-bridge", harness="claude")
    assert headless_chat_kind(agent) is None


def test_headless_kind_http_for_hermes_with_acp_driver(monkeypatch):
    from app import config
    from app.services.acp_chat_transport import headless_chat_kind

    monkeypatch.setattr(config.settings, "hermes_driver", "acp")
    agent = _StubAgent(slug="hermes", agent_runtime="host", harness="hermes")
    assert headless_chat_kind(agent) == "acp-http"


def test_headless_kind_none_for_hermes_on_native_driver(monkeypatch):
    from app import config
    from app.services.acp_chat_transport import headless_chat_kind

    monkeypatch.setattr(config.settings, "hermes_driver", "native")
    agent = _StubAgent(slug="hermes", agent_runtime="host", harness="hermes")
    assert headless_chat_kind(agent) is None

def test_agent_model_serializes_headless_chat(acp_slug):
    """The field must appear in EVERY serialization (GET /agents and
    /agents/{id}) — same construction as ``runtime_switchable``."""
    from app.models.agent import Agent

    agent = Agent(name="Acp One", slug=acp_slug, agent_runtime="cli-bridge", harness="omp")
    dumped = agent.model_dump()
    assert dumped["headless_chat"] is True

    other = Agent(name="Tui One", slug="tui-one", agent_runtime="cli-bridge", harness="claude")
    assert other.model_dump()["headless_chat"] is False


# ══════════════════════════════════════════════════════════════════════════
# DockerCtlTransport
# ══════════════════════════════════════════════════════════════════════════


class _FakeProc:
    def __init__(self, rc: int, stdout: bytes = b"", stderr: bytes = b""):
        self.returncode = rc
        self._out = (stdout, stderr)

    async def communicate(self):
        return self._out

    def kill(self):  # pragma: no cover - nur im Timeout-Pfad
        pass


def _fake_exec(recorder: list, proc: _FakeProc):
    async def _run(*argv, **kwargs):
        recorder.append(list(argv))
        return proc

    return _run


async def test_docker_transport_prompt_argv_and_json(monkeypatch, acp_slug):
    from app.services import acp_chat_transport

    calls: list[list[str]] = []
    monkeypatch.setattr(
        acp_chat_transport.asyncio, "create_subprocess_exec",
        _fake_exec(calls, _FakeProc(0, b'{"ok": true, "turn": 7}\n')),
    )

    transport = acp_chat_transport.DockerCtlTransport(acp_slug)
    result = await transport.prompt("hallo")

    assert result == {"ok": True, "turn": 7}
    assert len(calls) == 1
    argv = calls[0]
    assert argv[:2] == ["docker", "exec"]
    assert f"mc-agent-{acp_slug}" in argv
    assert argv[-3:-1] == ["prompt", "--json"]
    assert json.loads(argv[-1]) == {"text": "hallo"}


async def test_docker_transport_queue_and_new_session_ops(monkeypatch, acp_slug):
    from app.services import acp_chat_transport

    calls: list[list[str]] = []
    monkeypatch.setattr(
        acp_chat_transport.asyncio, "create_subprocess_exec",
        _fake_exec(calls, _FakeProc(0, b'{"ok": true}')),
    )
    transport = acp_chat_transport.DockerCtlTransport(acp_slug)

    await transport.prompt("afterwards", mode="queue")
    await transport.new_session(mode="queue")
    await transport.queue_clear()

    assert calls[0][-3:-1] == ["prompt", "--json"]
    assert json.loads(calls[0][-1]) == {"text": "afterwards", "mode": "queue"}
    assert calls[1][-3:-1] == ["new_session", "--json"]
    assert json.loads(calls[1][-1]) == {"mode": "queue"}
    assert calls[2][-1] == "queue_clear"


async def test_both_transports_send_the_request_id_of_a_reset(monkeypatch, acp_slug):
    """Incident 21.10.2026: ``new_session`` names MC's request, so the
    daemon's card and its ``resets`` record point at the activity event of
    who asked. Without one, nothing extra is sent (an older daemon)."""
    from app.services import acp_chat_transport

    calls: list[list[str]] = []
    monkeypatch.setattr(
        acp_chat_transport.asyncio, "create_subprocess_exec",
        _fake_exec(calls, _FakeProc(0, b'{"ok": true}')),
    )
    await acp_chat_transport.DockerCtlTransport(acp_slug).new_session(
        mode="queue", request_id="req-1")
    await acp_chat_transport.DockerCtlTransport(acp_slug).new_session()
    assert json.loads(calls[0][-1]) == {"mode": "queue", "requestId": "req-1"}
    assert calls[1][-1] == "new_session"

    seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    http = acp_chat_transport.HttpCtlTransport(
        "http://host.example:18794", transport=httpx.MockTransport(_handler)
    )
    await http.new_session(mode="queue", request_id="req-2")
    assert json.loads(seen[0].content) == {"mode": "queue", "requestId": "req-2"}


async def test_docker_transport_cancel_sends_no_payload(monkeypatch, acp_slug):
    from app.services import acp_chat_transport

    calls: list[list[str]] = []
    monkeypatch.setattr(
        acp_chat_transport.asyncio, "create_subprocess_exec",
        _fake_exec(calls, _FakeProc(0, b'{"ok": true}')),
    )

    assert await acp_chat_transport.DockerCtlTransport(acp_slug).cancel() == {"ok": True}
    assert calls[0][-1] == "cancel"


async def test_docker_transport_busy_is_a_normal_answer(monkeypatch, acp_slug):
    """Exit 2 = ``ok:false``: an ANSWER, not a transport error."""
    from app.services import acp_chat_transport

    monkeypatch.setattr(
        acp_chat_transport.asyncio, "create_subprocess_exec",
        _fake_exec([], _FakeProc(2, b'{"ok": false, "error": "busy"}')),
    )

    result = await acp_chat_transport.DockerCtlTransport(acp_slug).prompt("x")
    assert result == {"ok": False, "error": "busy"}


async def test_docker_transport_exit_3_raises_unreachable(monkeypatch, acp_slug):
    from app.services import acp_chat_transport

    monkeypatch.setattr(
        acp_chat_transport.asyncio, "create_subprocess_exec",
        _fake_exec([], _FakeProc(3, b'{"ok": false, "error": "unreachable"}')),
    )

    with pytest.raises(acp_chat_transport.AcpChatUnreachableError):
        await acp_chat_transport.DockerCtlTransport(acp_slug).state()


async def test_docker_transport_garbage_stdout_raises_unreachable(monkeypatch, acp_slug):
    """Container gone -> ``docker exec`` itself fails (rc=1, no JSON).
    That is not an ``ok:false``, that is "no answer"."""
    from app.services import acp_chat_transport

    monkeypatch.setattr(
        acp_chat_transport.asyncio, "create_subprocess_exec",
        _fake_exec([], _FakeProc(1, b"", b"No such container")),
    )

    with pytest.raises(acp_chat_transport.AcpChatUnreachableError):
        await acp_chat_transport.DockerCtlTransport(acp_slug).state()


# ══════════════════════════════════════════════════════════════════════════
# HttpCtlTransport (Hermes)
# ══════════════════════════════════════════════════════════════════════════


async def test_http_transport_posts_config_to_chat_endpoint():
    from app.services import acp_chat_transport

    seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "configOptions": []})

    transport = acp_chat_transport.HttpCtlTransport(
        "http://host.example:18794", transport=httpx.MockTransport(_handler)
    )
    result = await transport.config("thinking", "high")

    assert result == {"ok": True, "configOptions": []}
    assert str(seen[0].url) == "http://host.example:18794/chat/config"
    assert json.loads(seen[0].content) == {"id": "thinking", "value": "high"}


async def test_http_transport_posts_new_session_and_queue_clear():
    from app.services import acp_chat_transport

    seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    transport = acp_chat_transport.HttpCtlTransport(
        "http://host.example:18794", transport=httpx.MockTransport(_handler)
    )
    await transport.prompt("afterwards", mode="queue")
    await transport.new_session(mode="queue")
    await transport.queue_clear()

    assert [str(r.url).rsplit("/", 1)[1] for r in seen] == ["prompt", "new_session", "queue_clear"]
    assert json.loads(seen[0].content) == {"text": "afterwards", "mode": "queue"}
    assert json.loads(seen[1].content) == {"mode": "queue"}


async def test_http_transport_409_is_busy_not_an_exception():
    from app.services import acp_chat_transport

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"ok": False, "error": "busy"})

    transport = acp_chat_transport.HttpCtlTransport(
        "http://host.example:18794", transport=httpx.MockTransport(_handler)
    )
    assert await transport.prompt("x") == {"ok": False, "error": "busy"}


async def test_http_transport_connect_error_raises_unreachable():
    from app.services import acp_chat_transport

    def _handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    transport = acp_chat_transport.HttpCtlTransport(
        "http://host.example:18794", transport=httpx.MockTransport(_handler)
    )
    with pytest.raises(acp_chat_transport.AcpChatUnreachableError):
        await transport.state()


async def test_http_transport_502_raises_unreachable():
    from app.services import acp_chat_transport

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"ok": False, "error": "unreachable"})

    transport = acp_chat_transport.HttpCtlTransport(
        "http://host.example:18794", transport=httpx.MockTransport(_handler)
    )
    with pytest.raises(acp_chat_transport.AcpChatUnreachableError):
        await transport.state()


# ══════════════════════════════════════════════════════════════════════════
# transport_for + Zustandsdatei
# ══════════════════════════════════════════════════════════════════════════


def test_transport_for_picks_channel_by_target_kind(acp_slug, monkeypatch):
    from app import config
    from app.services import acp_chat_transport

    monkeypatch.setattr(config.settings, "hermes_driver", "acp")

    docker = acp_chat_transport.transport_for(
        _StubAgent(slug=acp_slug, agent_runtime="cli-bridge", harness="omp")
    )
    assert isinstance(docker, acp_chat_transport.DockerCtlTransport)

    http = acp_chat_transport.transport_for(
        _StubAgent(slug="hermes", agent_runtime="host", harness="hermes")
    )
    assert isinstance(http, acp_chat_transport.HttpCtlTransport)


def test_transport_for_rejects_tui_agent(acp_slug):
    from app.services import acp_chat_transport
    from app.services.agent_chat_input import InputNotSupportedError

    with pytest.raises(InputNotSupportedError):
        acp_chat_transport.transport_for(
            _StubAgent(slug="tui-one", agent_runtime="cli-bridge", harness="claude")
        )


def test_read_acp_chat_state_picks_newest_under_root(tmp_path, monkeypatch, acp_slug):
    from app.services import acp_chat_transport, omp_chat

    root = tmp_path / ".mc" / "agents" / acp_slug / "omp-sessions"
    old = root / "--workspace--"
    new = root / "--workspace-two--"
    for d in (old, new):
        d.mkdir(parents=True)
    (old / "acp-chat-state.json").write_text(json.dumps({"turn": 1}))
    (new / "acp-chat-state.json").write_text(json.dumps({"turn": 9}))
    import os
    os.utime(old / "acp-chat-state.json", (1, 1))

    monkeypatch.setattr(omp_chat, "_host_home", lambda: tmp_path)
    agent = _StubAgent(slug=acp_slug, agent_runtime="cli-bridge", harness="omp")
    assert acp_chat_transport.read_acp_chat_state(agent) == {"turn": 9}


def test_read_acp_chat_state_missing_is_none(tmp_path, monkeypatch, acp_slug):
    from app.services import acp_chat_transport, omp_chat

    monkeypatch.setattr(omp_chat, "_host_home", lambda: tmp_path)
    agent = _StubAgent(slug=acp_slug, agent_runtime="cli-bridge", harness="omp")
    assert acp_chat_transport.read_acp_chat_state(agent) is None


def test_read_acp_turn_status_busy_true_is_working(tmp_path, monkeypatch, acp_slug):
    """Operator finding 2026-10-02: an omp/ACP agent stayed permanently on
    "Status unknown" in the composer while the chat worked normally. Root
    cause: under OMP_DRIVER=acp there is no TUI pane left to probe —
    this branch reads the chat daemon's state file instead."""
    from app.services import acp_chat_transport, omp_chat

    root = tmp_path / ".mc" / "agents" / acp_slug / "omp-sessions"
    (root / "--workspace--").mkdir(parents=True)
    (root / "--workspace--" / "acp-chat-state.json").write_text(json.dumps({"busy": True}))

    monkeypatch.setattr(omp_chat, "_host_home", lambda: tmp_path)
    agent = _StubAgent(slug=acp_slug, agent_runtime="cli-bridge", harness="omp")
    assert acp_chat_transport.read_acp_turn_status(agent) == "working"


def test_read_acp_turn_status_busy_false_is_idle(tmp_path, monkeypatch, acp_slug):
    from app.services import acp_chat_transport, omp_chat

    root = tmp_path / ".mc" / "agents" / acp_slug / "omp-sessions"
    (root / "--workspace--").mkdir(parents=True)
    (root / "--workspace--" / "acp-chat-state.json").write_text(json.dumps({"busy": False}))

    monkeypatch.setattr(omp_chat, "_host_home", lambda: tmp_path)
    agent = _StubAgent(slug=acp_slug, agent_runtime="cli-bridge", harness="omp")
    assert acp_chat_transport.read_acp_turn_status(agent) == "idle"


def test_read_acp_turn_status_missing_file_is_none(tmp_path, monkeypatch, acp_slug):
    """No fresh turn state known -- the caller falls back to the
    mtime heuristic instead of inventing a wrong answer."""
    from app.services import acp_chat_transport, omp_chat

    monkeypatch.setattr(omp_chat, "_host_home", lambda: tmp_path)
    agent = _StubAgent(slug=acp_slug, agent_runtime="cli-bridge", harness="omp")
    assert acp_chat_transport.read_acp_turn_status(agent) is None


def test_read_acp_turn_status_busy_not_a_bool_is_none(tmp_path, monkeypatch, acp_slug):
    from app.services import acp_chat_transport, omp_chat

    root = tmp_path / ".mc" / "agents" / acp_slug / "omp-sessions"
    (root / "--workspace--").mkdir(parents=True)
    (root / "--workspace--" / "acp-chat-state.json").write_text(json.dumps({"busy": None}))

    monkeypatch.setattr(omp_chat, "_host_home", lambda: tmp_path)
    agent = _StubAgent(slug=acp_slug, agent_runtime="cli-bridge", harness="omp")
    assert acp_chat_transport.read_acp_turn_status(agent) is None


def test_omp_session_id_for_strips_timestamp_prefix():
    """The embedded session uuid is everything after the first underscore —
    the timestamp prefix (no underscore itself) is not part of it."""
    from app.services import omp_chat
    from pathlib import Path

    assert omp_chat.session_id_for(
        Path("2026-10-03T15-49-48_01a10275-0fbe-755f-be16-ecf54cfdfa41.jsonl")
    ) == "01a10275-0fbe-755f-be16-ecf54cfdfa41"


def test_omp_session_id_for_matches_across_sibling_filenames():
    """Operator-Befund 04.10.2026: the native omp CLI and the ACP bridge's
    own sink each write their OWN .jsonl for the SAME session into the same
    folder — identical embedded uuid, only the timestamp prefix differs in
    precision (seconds vs. milliseconds+Z). session_id_for must treat both
    as the same session."""
    from app.services import omp_chat
    from pathlib import Path

    a = Path("2026-10-03T15-49-48_01a10275-0fbe-755f-be16-ecf54cfdfa41.jsonl")
    b = Path("2026-10-03T15-49-48-606Z_01a10275-0fbe-755f-be16-ecf54cfdfa41.jsonl")
    assert omp_chat.session_id_for(a) == omp_chat.session_id_for(b)


def test_omp_session_id_for_differs_for_a_real_new_session():
    from app.services import omp_chat
    from pathlib import Path

    a = Path("2026-10-03T15-49-48_01a10275-0fbe-755f-be16-ecf54cfdfa41.jsonl")
    c = Path("2026-10-04T09-00-00_9999999-aaaa-bbbb-cccc-dddddddddddd.jsonl")
    assert omp_chat.session_id_for(a) != omp_chat.session_id_for(c)


def test_omp_session_id_for_has_no_underscore_falls_back_to_full_stem():
    from app.services import omp_chat
    from pathlib import Path

    assert omp_chat.session_id_for(Path("justauuid.jsonl")) == "justauuid"


# ── review #777 M1: an agent image older than new_session/queue_clear ────────

#: The control shim as it shipped BEFORE new_session/queue_clear: argparse
#: with choices limited to the four old ops. Run as a real process — the
#: point is argparse's real behaviour (exit 2, empty stdout, "invalid choice"
#: on stderr), which a mocked answer would only guess.
_OLD_CTL = """
import argparse, json, sys
OPS = ("prompt", "cancel", "config", "state")
parser = argparse.ArgumentParser(description="control the ACP chat daemon")
parser.add_argument("op", choices=OPS)
parser.add_argument("--json", dest="payload", default=None)
parser.add_argument("--socket", default=None)
parser.add_argument("--timeout", type=float, default=30.0)
args = parser.parse_args()
print(json.dumps({"ok": True}))
"""


def _run_old_ctl(tmp_path, monkeypatch):
    """Route the transport's `docker exec ... acp_chat_ctl.py <op>` to the
    old-style shim, as a real subprocess."""
    import sys

    from app.services import acp_chat_transport

    stub = tmp_path / "acp_chat_ctl_old.py"
    stub.write_text(_OLD_CTL)
    real_exec = acp_chat_transport.asyncio.create_subprocess_exec

    async def _exec(*argv, **kwargs):
        tail = list(argv[list(argv).index(acp_chat_transport.CTL_PATH) + 1:])
        return await real_exec(sys.executable, str(stub), *tail, **kwargs)

    monkeypatch.setattr(acp_chat_transport.asyncio, "create_subprocess_exec", _exec)


async def test_old_image_ctl_answers_unknown_op_not_unreachable(tmp_path, monkeypatch, acp_slug):
    """The old shim rejects new ops in argparse (exit 2, empty stdout). That
    is "this agent does not know the op" — an answer — not "nobody there"
    (which would surface as 502 acp_unreachable)."""
    from app.services import acp_chat_transport

    _run_old_ctl(tmp_path, monkeypatch)
    transport = acp_chat_transport.DockerCtlTransport(acp_slug)

    for answer in (await transport.queue_clear(), await transport.new_session(mode="queue")):
        assert answer["ok"] is False and answer["error"] == "unknown_op"
    assert await transport.state() == {"ok": True}  # known ops still answer


async def test_one_message_by_its_id_on_both_transports(monkeypatch, acp_slug):
    from app.services import acp_chat_transport

    calls: list[list[str]] = []
    monkeypatch.setattr(
        acp_chat_transport.asyncio, "create_subprocess_exec",
        _fake_exec(calls, _FakeProc(2, b'{"ok": false, "error": "not_waiting"}')),
    )
    transport = acp_chat_transport.DockerCtlTransport(
        acp_slug, chat_id="aaaaaaaa-0000-4000-8000-000000000001")
    assert (await transport.withdraw("m-1"))["error"] == "not_waiting", "an answer, not a failure"
    await transport.delivery("m-1")
    await transport.cancel(take_back=True)
    await transport.cancel()
    await transport.cancel(take_back=["m-1"], turn="t-1")
    assert [c[-3] for c in calls] == ["withdraw", "delivery", "cancel", "cancel", "cancel_turn"]
    assert json.loads(calls[4][-1]) == {
        "takeBack": ["m-1"], "turn": "t-1", "chatId": "aaaaaaaa-0000-4000-8000-000000000001"}
    assert json.loads(calls[2][-1])["takeBack"] is True and "takeBack" not in calls[3][-1]
    assert json.loads(calls[0][-1]) == json.loads(calls[1][-1]) == {
        "messageId": "m-1", "chatId": "aaaaaaaa-0000-4000-8000-000000000001"}

    seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    http = acp_chat_transport.HttpCtlTransport(
        "http://host.example:18794", transport=httpx.MockTransport(_handler))
    await http.withdraw("m-1")
    await http.delivery("m-1")
    await http.cancel(take_back=True)
    await http.cancel(take_back=[], turn="t-1")
    await http.prompt("x", message_id="m-1", again=True)
    assert json.loads(seen.pop().content) == {"text": "x", "messageId": "m-1", "again": True}
    await http.cancel(take_back=["m-1"], others=[])
    assert json.loads(seen.pop().content) == {"takeBack": ["m-1"], "others": []}, "an empty list is a word: nothing else is meant"
    assert [str(r.url).rsplit("/", 1)[1] for r in seen] == ["withdraw", "delivery", "cancel", "cancel_turn"]
    assert json.loads(seen[3].content) == {"takeBack": [], "turn": "t-1"}, "an empty list is a list"
    assert json.loads(seen[2].content) == {"takeBack": True}
    assert json.loads(seen[0].content) == {"messageId": "m-1"}


async def test_an_agent_that_does_not_know_the_message_ops_yet_says_so(tmp_path, monkeypatch, acp_slug):
    """An image or a bridge older than the op: "this agent cannot do that
    yet" (the routes' 409 ``input_not_supported``), on both ways."""
    from app.services import acp_chat_transport, agent_chat_input

    _run_old_ctl(tmp_path, monkeypatch)
    old_bridge = acp_chat_transport.HttpCtlTransport(
        "http://host.example:18794", transport=httpx.MockTransport(lambda request: httpx.Response(
            404, json={"ok": False, "error": "unknown_op", "detail": "withdraw"})))
    for transport in (acp_chat_transport.DockerCtlTransport(acp_slug), old_bridge):
        for answer in (await transport.withdraw("m-1"), await transport.delivery("m-1")):
            assert answer["ok"] is False and answer["error"] == "unknown_op"
            with pytest.raises(agent_chat_input.InputNotSupportedError):
                agent_chat_input._raise_for_acp_refusal(answer["error"], acp_slug)


async def test_old_image_queue_clear_is_409_input_not_supported(
    tmp_path, monkeypatch, auth_client, make_agent
):
    _run_old_ctl(tmp_path, monkeypatch)
    agent = await make_agent(name="Acp Old", agent_runtime="cli-bridge", harness="omp")

    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/chat/queue/clear")
    assert resp.status_code == 409, resp.text
    assert resp.json()["reason"] == "input_not_supported"
