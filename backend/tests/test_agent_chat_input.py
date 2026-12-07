"""Task A5 — chat input (text + keys) delivery + router.

Two layers:

1. ``services/agent_chat_input.py`` unit tests: docker-exec argv construction
   for cli-bridge agents (single-line literal vs. multi-line bracketed
   paste), key allowlist validation, Boss WS byte delivery, and the 409-
   triggering ``InputNotSupportedError`` for every other host agent.
2. Router tests: ``POST /agents/{id}/chat/input|keys`` — 204 on success, 422
   on bad input, 404 for an unknown agent, 409 for unsupported runtimes —
   with the service functions monkeypatched so router tests never shell out
   to docker or open a real WebSocket.
"""
from __future__ import annotations

import uuid

import json

from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _no_effort_probe(monkeypatch):
    """``effort_capabilities`` has asked the ``/model`` picker since 19.08.2026 whether
    the agent's MODEL knows effort levels at all. Without the stub every
    test here would issue a real ``docker exec`` (the same
    real-host class as the mocked subprocess calls further down) —
    for a question none of these tests asks.

    ``supported=None`` is the honest default: "not determined" — exactly
    the state in which the control stays switchable as before. The
    model-dependent cases live in tests/test_openclaude_capabilities.py."""
    from app.services import agent_chat_input

    async def _unknown(agent, model=None):
        return {"supported": None, "model": None, "level": None}

    monkeypatch.setattr(agent_chat_input, "discover_effort_support", _unknown)



@pytest.fixture(autouse=True)
def _native_omp_driver(monkeypatch):
    """This file tests the pane mechanics of the TUI input path (tmux,
    docker-exec, readiness gate). Since ADR-084 an omp agent runs via
    ACP by default — the headless path is covered in tests/test_chat_over_acp_input.py.
    Here the native path is deliberately tested, hence the
    global rollback switch instead of a name list."""
    from app import config

    monkeypatch.setattr(config.settings, "omp_driver_default", "native")

class _StubAgent:
    """Duck-typed stand-in for the DB-backed Agent row — mirrors the
    ``agent.slug`` / ``agent.agent_runtime`` contract ``_target_kind`` reads,
    same convention as ``transcript_chat.resolve_transcript_dir``'s tests."""

    def __init__(self, slug: str, agent_runtime: str, harness: str = "claude"):
        # harness default "claude" = the fleet mainstream; the harness gates
        # (18.08.2026: no /effort//model into foreign CLIs) test deviants
        # explicitly with harness="kimi"/"omp".
        self.slug = slug
        self.agent_runtime = agent_runtime
        self.harness = harness


class _FakeWSConn:
    def __init__(self, sent: list, events: list[tuple] | None = None, acks: list | None = None):
        self._sent = sent
        self._events = events
        self._acks = acks

    async def send(self, payload) -> None:
        self._sent.append(payload)
        if self._events is not None:
            self._events.append(("send", payload))

    async def recv(self):
        # Without preset acks the bridge answers like live: ok.
        if not self._acks:
            return '{"type":"ack","ok":true,"sent":1}'
        return self._acks.pop(0)

    async def __aenter__(self) -> "_FakeWSConn":
        return self

    async def __aexit__(self, *exc) -> bool:
        return False


class _FakeWSClient:
    """``events`` interleaves ``("send", payload)`` entries with whatever a
    test also appends to it (e.g. a monkeypatched ``asyncio.sleep`` recording
    ``("sleep", delay)``) — needed to assert frame/delay ordering, not just
    the final set of bytes sent."""

    def __init__(self, acks: list | None = None):
        self.sent: list = []
        self.connected_urls: list[str] = []
        self.events: list[tuple] = []
        self.acks = acks

    def connect(self, url: str, **kwargs):
        self.connected_urls.append(url)
        return _FakeWSConn(self.sent, self.events, self.acks)


def _keys_of(fake_client: "_FakeWSClient") -> list:
    """The send_keys entries of the single frame the boss path sends."""
    assert len(fake_client.sent) == 1, fake_client.sent
    frame = json.loads(fake_client.sent[0])
    assert frame["type"] == "send_keys"
    return frame["keys"]


# ══════════════════════════════════════════════════════════════════════════
# services/agent_chat_input.py — docker (cli-bridge) delivery
# ══════════════════════════════════════════════════════════════════════════


async def test_send_text_docker_single_line_submits_via_separate_enter(monkeypatch):
    """Fix round 4: a literal ``-l`` send only types text into the TUI's
    input box — it never submits on its own. The single-line path was
    missing a follow-up Enter call entirely (root cause of messages sitting
    unsubmitted); this asserts the exact 3-call sequence: the recycler-
    marker touch FIRST (send-readiness-gate hardening round — touched
    before the readiness gate so a slow poll can't race a recycle), THEN
    literal text, THEN a separate Enter. ``capture_pane`` is stubbed ready
    immediately so the gate never blocks."""
    from app.services import agent_chat_input

    calls: list[list[str]] = []

    async def _fake_run(argv):
        calls.append(argv)

    async def _fake_capture_pane(agent):
        return _IDLE_PANE

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.send_text(agent, "hello agent")

    assert len(calls) == 3  # touch marker + send-keys -l text + send-keys Enter
    first, second, third = calls
    assert first == [
        "docker", "exec", "-u", "agent", "mc-agent-rex",
        "touch", "/home/agent/.claude/last-task.marker",
    ]
    assert second[:2] == ["docker", "exec"]
    assert "-e" in second and "LANG=C.UTF-8" in second
    assert "-u" in second and "agent" in second
    assert "mc-agent-rex" in second
    assert second[-3:] == ["-l", "--", "hello agent"]
    assert third[-1] == "Enter"
    assert "-l" not in third


async def test_send_text_docker_multiline_two_calls_bracketed_paste(monkeypatch):
    from app.services import agent_chat_input

    calls: list[list[str]] = []

    async def _fake_run(argv):
        calls.append(argv)

    async def _fake_capture_pane(agent):
        return _IDLE_PANE

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.send_text(agent, "line one\nline two")

    assert len(calls) == 3  # recycler-marker touch + paste + Enter
    first, second, third = calls
    assert first == ["docker", "exec", "-u", "agent", "mc-agent-rex", "touch", "/home/agent/.claude/last-task.marker"]
    assert second[-3] == "-l"
    assert second[-2] == "--"
    assert second[-1] == "\x1b[200~line one\nline two\x1b[201~"
    assert third[-1] == "Enter"
    assert "-l" not in third


async def test_send_text_docker_touches_recycler_marker(monkeypatch):
    """Fix round 3 (live-gate finding): the fleet's agent-recycler kills idle
    claude sessions based on last-task.marker's mtime — chat input must
    refresh it or an idle agent gets recycled mid chat-conversation."""
    from app.services import agent_chat_input

    calls: list[list[str]] = []

    async def _fake_run(argv):
        calls.append(argv)

    async def _fake_capture_pane(agent):
        return _IDLE_PANE

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.send_text(agent, "hello agent")

    touch_calls = [c for c in calls if "touch" in c]
    assert len(touch_calls) == 1
    assert touch_calls[0] == [
        "docker", "exec", "-u", "agent", "mc-agent-rex",
        "touch", "/home/agent/.claude/last-task.marker",
    ]


async def test_send_keys_does_not_touch_recycler_marker(monkeypatch):
    """Only send_text refreshes the marker — send_keys (Escape/Enter/digits/
    y-n) is control input, not the kind of activity the recycler should
    treat as a live conversation continuing."""
    from app.services import agent_chat_input

    calls: list[list[str]] = []

    async def _fake_run(argv):
        calls.append(argv)

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.send_keys(agent, ["Escape"])

    assert not any("touch" in c for c in calls)


async def test_send_text_docker_dash_prefixed_single_line_gets_double_dash(monkeypatch):
    """Reproduces the review finding: text starting with '-' would otherwise
    be parsed by tmux as a flag (even after -l) and silently dropped."""
    from app.services import agent_chat_input

    calls: list[list[str]] = []

    async def _fake_run(argv):
        calls.append(argv)

    async def _fake_capture_pane(agent):
        return _IDLE_PANE

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.send_text(agent, "-h")

    assert calls[1][-3:] == ["-l", "--", "-h"]  # calls[0] is the recycler-marker touch


async def test_send_text_docker_dash_bullet_single_line_gets_double_dash(monkeypatch):
    from app.services import agent_chat_input

    calls: list[list[str]] = []

    async def _fake_run(argv):
        calls.append(argv)

    async def _fake_capture_pane(agent):
        return _IDLE_PANE

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.send_text(agent, "- bullet")

    assert calls[1][-3:] == ["-l", "--", "- bullet"]  # calls[0] is the recycler-marker touch


async def test_send_text_docker_readiness_gate_types_after_becoming_ready_mid_poll(monkeypatch):
    """Send-readiness-gate hardening: capture_pane returns an unrecognizable
    (booting) pane for the first two polls, then a ready pane — the gate
    must keep polling (not give up early) and let the actual keystrokes
    through once the pane resolves to a real status."""
    from app.services import agent_chat_input

    calls: list[list[str]] = []
    capture_count = {"n": 0}
    sleep_calls: list[float] = []

    async def _fake_run(argv):
        calls.append(argv)

    async def _fake_capture_pane(agent):
        capture_count["n"] += 1
        # First two polls: still booting (unrecognized pane) -> "unknown".
        if capture_count["n"] <= 2:
            return _UNMATCHED_PANE
        return _IDLE_PANE

    async def _fake_sleep(delay):
        sleep_calls.append(delay)

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)
    monkeypatch.setattr(agent_chat_input.asyncio, "sleep", _fake_sleep)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.send_text(agent, "hello agent")

    assert capture_count["n"] == 3  # 2 booting polls + 1 that finally reads ready
    assert len(sleep_calls) == 2  # slept between each of the two booting polls
    assert len(calls) == 3  # touch + literal text + Enter — typing DID happen
    assert calls[1][-3:] == ["-l", "--", "hello agent"]
    assert calls[2][-1] == "Enter"


async def test_send_text_docker_readiness_gate_never_ready_raises_and_types_nothing(monkeypatch):
    """The other half of the same finding: a pane that NEVER becomes
    recognizable within the poll budget (persistent boot failure, stuck
    respawn) must raise AgentStartingError and must NOT type anything — the
    whole point of the gate is that a half-booted TUI never sees
    send-keys."""
    from app.services import agent_chat_input

    calls: list[list[str]] = []
    capture_count = {"n": 0}

    async def _fake_run(argv):
        calls.append(argv)

    async def _fake_capture_pane(agent):
        capture_count["n"] += 1
        return _UNMATCHED_PANE  # never resolves to a recognized status

    async def _fake_sleep(delay):
        pass

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)
    monkeypatch.setattr(agent_chat_input.asyncio, "sleep", _fake_sleep)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    with pytest.raises(agent_chat_input.AgentStartingError):
        await agent_chat_input.send_text(agent, "hello agent")

    assert capture_count["n"] == agent_chat_input._SEND_READINESS_POLL_ATTEMPTS
    # ONLY the recycler-marker touch went out — zero send-keys, exactly the
    # "never type into a half-booted TUI" contract the router turns into
    # 409 {"reason": "agent_starting"}.
    assert len(calls) == 1
    assert calls[0] == [
        "docker", "exec", "-u", "agent", "mc-agent-rex",
        "touch", "/home/agent/.claude/last-task.marker",
    ]


async def test_send_text_docker_readiness_gate_working_pane_types_immediately_no_poll(monkeypatch):
    """A pane already mid-turn (spinner visible) is NOT a boot state — the
    gate must resolve on the very first capture and type right away.
    Queueing text into a working agent is legitimate (see the queued-draft
    idle-detection fix); this gate only protects against booting/respawning
    panes, never against a busy-but-alive one."""
    from app.services import agent_chat_input

    calls: list[list[str]] = []
    capture_count = {"n": 0}
    sleep_calls: list[float] = []

    async def _fake_run(argv):
        calls.append(argv)

    async def _fake_capture_pane(agent):
        capture_count["n"] += 1
        return _WORKING_PANE

    async def _fake_sleep(delay):
        sleep_calls.append(delay)

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)
    monkeypatch.setattr(agent_chat_input.asyncio, "sleep", _fake_sleep)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.send_text(agent, "queued message")

    assert capture_count["n"] == 1  # resolved on the very first poll
    assert sleep_calls == []  # never had to wait
    assert len(calls) == 3  # touch + literal text + Enter
    assert calls[1][-3:] == ["-l", "--", "queued message"]
    assert calls[2][-1] == "Enter"


async def test_send_text_docker_marker_touched_before_readiness_gate_starts_polling(monkeypatch):
    """Marker-touch-before-gate ordering (explicit hardening requirement):
    the recycler marker must be refreshed BEFORE the gate's first
    capture_pane call, not after — a gate poll can run for up to ~20s, and
    without an early touch the recycler could decide the session is idle
    and kill it while this function is still waiting on the gate."""
    from app.services import agent_chat_input

    events: list[tuple[str, object]] = []

    async def _fake_run(argv):
        events.append(("exec", argv))

    async def _fake_capture_pane(agent):
        events.append(("capture", None))
        return _IDLE_PANE

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.send_text(agent, "hello agent")

    assert events[0] == (
        "exec",
        ["docker", "exec", "-u", "agent", "mc-agent-rex", "touch", "/home/agent/.claude/last-task.marker"],
    )
    assert events[1][0] == "capture"  # gate's first poll happens right after the touch


async def test_send_keys_docker_named_key_no_literal_flag(monkeypatch):
    from app.services import agent_chat_input

    calls: list[list[str]] = []

    async def _fake_run(argv):
        calls.append(argv)

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.send_keys(agent, ["Escape"])

    assert len(calls) == 1
    assert calls[0][-1] == "Escape"
    assert "-l" not in calls[0]


async def test_send_keys_docker_digit_key_uses_literal_flag(monkeypatch):
    from app.services import agent_chat_input

    calls: list[list[str]] = []

    async def _fake_run(argv):
        calls.append(argv)

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.send_keys(agent, ["1", "y"])

    assert len(calls) == 2
    assert calls[0][-3:] == ["-l", "--", "1"]
    assert calls[1][-3:] == ["-l", "--", "y"]


async def test_send_keys_rejects_non_allowlisted_key(monkeypatch):
    from app.services import agent_chat_input

    called = False

    async def _fake_run(argv):
        nonlocal called
        called = True

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    with pytest.raises(ValueError):
        await agent_chat_input.send_keys(agent, ["Escape", "F5"])

    assert not called  # nothing delivered once one key fails validation


async def test_run_docker_exec_timeout_does_not_raise(monkeypatch):
    """A wedged ``docker exec`` (daemon stall, container in uninterruptible
    state) must not raise — same fail-silent contract as every other
    delivery failure this module swallows, and the same ``timeout=5`` its
    sibling ``pane_state.capture_pane`` already uses (review finding I-2).
    Without the timeout, a hang here pins a thread from the shared executor
    pool forever and ``POST /chat/input`` never returns."""
    import subprocess

    from app.services import agent_chat_input

    def _fake_run(argv, capture_output=True, timeout=None):
        assert timeout == 5
        raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)

    monkeypatch.setattr(agent_chat_input.subprocess, "run", _fake_run)

    await agent_chat_input._run_docker_exec(["docker", "exec", "mc-agent-rex", "true"])
    # No exception -> pass.


# ══════════════════════════════════════════════════════════════════════════
# services/agent_chat_input.py — Boss (host) delivery
# ══════════════════════════════════════════════════════════════════════════


async def test_send_text_boss_delivers_via_bridge_keys_mode(monkeypatch):
    """05.09.2026: boss text goes as ONE send_keys frame (text literal +
    Enter named) to the bridge in ``?mode=keys`` — it types via
    ``tmux send-keys`` directly at the tmux server. The old way (raw bytes into
    a fresh pty with a running ``tmux attach``, then close immediately) lost, depending
    on load, the text or the Enter; the operator's "please check task
    957D6691" never arrived although the bridge logged "wrote 57 bytes"."""
    from app.services import agent_chat_input

    fake_client = _FakeWSClient()
    monkeypatch.setattr(agent_chat_input, "ws_client", fake_client)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    await agent_chat_input.send_text(agent, "deploy the thing")

    assert fake_client.connected_urls == ["ws://host.docker.internal:7682/?mode=keys"]
    assert _keys_of(fake_client) == [{"literal": "deploy the thing"}, {"named": "Enter"}]


async def test_send_text_boss_multiline_uses_bracketed_paste_like_docker(monkeypatch):
    from app.services import agent_chat_input

    fake_client = _FakeWSClient()
    monkeypatch.setattr(agent_chat_input, "ws_client", fake_client)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    await agent_chat_input.send_text(agent, "zeile 1\nzeile 2")

    keys = _keys_of(fake_client)
    assert keys[0] == {"literal": f"{agent_chat_input._BRACKETED_PASTE_START}zeile 1\nzeile 2{agent_chat_input._BRACKETED_PASTE_END}"}
    assert keys[1] == {"named": "Enter"}


async def test_send_text_boss_raises_when_bridge_acks_failure(monkeypatch):
    """A "no" from the bridge on EVERY attempt (tmux error persists) becomes an
    error for the caller — the router turns it into 502, the chat takes the
    echo back. Never again 204 for a message that arrived nowhere.
    All ``_BOSS_KEY_DELIVERY_ATTEMPTS`` acks are deliberately a
    failure here, otherwise ``_FakeWSConn.recv()`` falls back to its "ok" default
    after the list is empty and the retry would eventually turn green."""
    from app.services import agent_chat_input

    fail_ack = '{"type":"ack","ok":false,"error":"no server running","sent":0}'
    fake_client = _FakeWSClient(acks=[fail_ack] * agent_chat_input._BOSS_KEY_DELIVERY_ATTEMPTS)
    monkeypatch.setattr(agent_chat_input, "ws_client", fake_client)
    monkeypatch.setattr(agent_chat_input.asyncio, "sleep", AsyncMock())

    agent = _StubAgent(slug="boss", agent_runtime="host")
    with pytest.raises(agent_chat_input.BossDeliveryError, match="no server running"):
        await agent_chat_input.send_text(agent, "deploy the thing")

    # Every bounded attempt actually ran — not just the first.
    assert len(fake_client.connected_urls) == agent_chat_input._BOSS_KEY_DELIVERY_ATTEMPTS


async def test_send_text_boss_retries_and_recovers_from_transient_no_server(monkeypatch):
    """16.09.2026 incident: a message landed exactly in the window where
    boss-host's tmux server was between `kill-server` and the fresh
    `new-session` a restart does, got the "no server running" ack once, and
    was dropped for good. With the bounded retry, the SAME transient failure
    must now succeed once the tmux server comes back up within the retry
    window — this is the sabotage-probe companion: revert the retry loop to
    a single attempt and this test goes red for the right reason (the first,
    still-transient ack)."""
    from app.services import agent_chat_input

    fail_ack = '{"type":"ack","ok":false,"error":"no server running on .tmux.sock","sent":0}'
    ok_ack = '{"type":"ack","ok":true,"sent":1}'
    fake_client = _FakeWSClient(acks=[fail_ack, fail_ack, ok_ack])
    monkeypatch.setattr(agent_chat_input, "ws_client", fake_client)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(agent_chat_input.asyncio, "sleep", sleep_mock)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    await agent_chat_input.send_text(agent, "deploy the thing")

    assert len(fake_client.connected_urls) == 3
    assert sleep_mock.await_count == 2  # one delay between each of the two failed attempts


async def test_send_text_boss_raises_when_bridge_is_down(monkeypatch):
    from app.services import agent_chat_input

    class _DeadClient:
        def connect(self, url, **kwargs):
            raise OSError("connection refused")

    monkeypatch.setattr(agent_chat_input, "ws_client", _DeadClient())
    monkeypatch.setattr(agent_chat_input.asyncio, "sleep", AsyncMock())

    agent = _StubAgent(slug="boss", agent_runtime="host")
    with pytest.raises(agent_chat_input.BossDeliveryError):
        await agent_chat_input.send_text(agent, "deploy the thing")


async def test_send_text_boss_does_not_touch_recycler_marker(monkeypatch):
    """The recycler marker lives inside the cli-bridge container's
    filesystem — Boss has no docker exec path at all, so send_text must
    never attempt a docker-exec touch for it."""
    from app.services import agent_chat_input

    fake_client = _FakeWSClient()
    monkeypatch.setattr(agent_chat_input, "ws_client", fake_client)

    docker_calls: list[list[str]] = []

    async def _fake_run(argv):
        docker_calls.append(argv)

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    await agent_chat_input.send_text(agent, "deploy the thing")

    assert docker_calls == []


async def test_send_text_boss_host_alias_slug(monkeypatch):
    from app.services import agent_chat_input

    fake_client = _FakeWSClient()
    monkeypatch.setattr(agent_chat_input, "ws_client", fake_client)

    agent = _StubAgent(slug="boss-host", agent_runtime="host")
    await agent_chat_input.send_text(agent, "hi")

    assert _keys_of(fake_client) == [{"literal": "hi"}, {"named": "Enter"}]


async def test_send_keys_boss_sends_named_and_literal_keys(monkeypatch):
    from app.services import agent_chat_input

    fake_client = _FakeWSClient()
    monkeypatch.setattr(agent_chat_input, "ws_client", fake_client)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    await agent_chat_input.send_keys(agent, ["Up", "Enter", "2"])

    assert _keys_of(fake_client) == [{"named": "Up"}, {"named": "Enter"}, {"literal": "2"}]


async def test_send_keys_docker_ctrl_u_is_a_named_tmux_key(monkeypatch):
    from app.services import agent_chat_input

    calls: list[list[str]] = []

    async def _fake_run(argv):
        calls.append(argv)

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.send_keys(agent, ["Up", "C-u"])

    assert calls[-1][-1] == "C-u"
    assert "-l" not in calls[-1]


async def test_send_keys_boss_ctrl_u_is_a_named_key(monkeypatch):
    from app.services import agent_chat_input

    fake_client = _FakeWSClient()
    monkeypatch.setattr(agent_chat_input, "ws_client", fake_client)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    await agent_chat_input.send_keys(agent, ["Up", "C-u"])

    assert _keys_of(fake_client) == [{"named": "Up"}, {"named": "C-u"}]


# ══════════════════════════════════════════════════════════════════════════
# services/agent_chat_input.py — unsupported runtimes
# ══════════════════════════════════════════════════════════════════════════


async def test_send_text_other_host_agent_raises_input_not_supported():
    from app.services.agent_chat_input import InputNotSupportedError, send_text

    agent = _StubAgent(slug="hermes", agent_runtime="host")
    with pytest.raises(InputNotSupportedError):
        await send_text(agent, "hi")


async def test_send_keys_other_host_agent_raises_input_not_supported():
    from app.services.agent_chat_input import InputNotSupportedError, send_keys

    agent = _StubAgent(slug="hermes", agent_runtime="host")
    with pytest.raises(InputNotSupportedError):
        await send_keys(agent, ["Enter"])


# ══════════════════════════════════════════════════════════════════════════
# services/agent_chat_input.py — effort switching (set_effort)
#
# Phase-0 discovery (live, throwaway tmux window on mc-agent-freecode,
# Claude Code 2.1.233): `/effort <level>` as a direct argument switches
# effort instantly (confirmed via the pane's own "<level> · /effort"
# status-line indicator AND the statusline-state file's effort.level).
# The /model picker's Left/Right/"s" (session-only) sequence was also tested
# and rejected as the implementation path: "s" correctly scopes a MODEL
# choice to the session (settings.json's "model" stayed unchanged) but does
# NOT extend that scoping to effort — settings.json's "effortLevel" changed
# identically via BOTH the direct-argument form and the picker's "s" path
# (verified twice, cleanly isolated from the model-selection side effect the
# first attempt accidentally introduced). Since the picker buys no
# behavioral difference over the direct argument for effort, the simpler
# path was implemented; ALLOWED_KEYS was NOT extended with Left/Right/s.
#
# Wave-review I-1 (fix round): Escape is this app's INTERRUPT key, not a
# neutral cleanup — set_effort must never send anything into a working turn
# or an open permission prompt, and a verify-timeout Escape cleanup must only
# fire when a FRESH pane capture confirms the pane is no longer busy.
#
# Dynamic effort levels (fix round): the CLI's OWN invalid-argument error
# (zero persistence risk) is the authoritative list — "low, medium, high,
# xhigh, max, ultracode, auto". "auto" is deliberately excluded from
# ALLOWED_EFFORT_LEVELS (clears the override rather than setting one, no
# stable displayed state). "max"/"ultracode" turned out to be session-only
# BY CLI DESIGN ("this session only" in their own confirmation text,
# settings.json genuinely untouched) — unlike the other 4, which persist —
# and neither renders the compact "<level> · /effort" status-line badge the
# original verification polled for. Verification now polls for the CLI's
# inline confirmation line instead ("effort level to <level>", present in
# both phrasings), so the marker text in these fixtures reads that way.
# ══════════════════════════════════════════════════════════════════════════

# Synthetic pane snapshots exercising the real parse_pane_state heuristics
# (not mocked) — same fixture shapes as test_pane_state.py's own, kept local
# here so this file's busy/idle assumptions don't silently drift with edits
# over there.
_WORKING_PANE = "✻ Thinking… (esc to interrupt)\n\n  Reading demo.py\n"

_PERMISSION_PROMPT_PANE = (
    "Do you want to make this edit to demo.py?\n"
    "❯ 1. Yes\n"
    "  2. Yes, and don't ask again this session\n"
)

_IDLE_PANE = "╭──────────╮\n│ ❯          │\n╰──────────╯\n  ? for shortcuts\n"

# Doesn't match any parse_pane_state rule (no spinner, no options, no ❯/>
# marker) -> "unknown", which is NOT a busy status. Used where the test only
# cares that the pane is *not* busy, not that it's affirmatively idle.
_UNMATCHED_PANE = "nothing matching here"


async def _patch_effort_deps(monkeypatch, agent_chat_input, *, pane_sequence: list):
    """Shared fixture wiring for set_effort tests: captures docker-exec argv
    calls, stubs capture_pane to walk through ``pane_sequence`` on successive
    calls (repeating the last entry once exhausted — so a single-element
    sequence behaves like a fixed snapshot for every poll), and stubs
    asyncio.sleep so verification polling doesn't actually sleep."""
    calls: list[list[str]] = []
    call_count = {"n": 0}

    async def _fake_run(argv):
        calls.append(argv)

    async def _fake_capture_pane(agent):
        idx = min(call_count["n"], len(pane_sequence) - 1)
        call_count["n"] += 1
        return pane_sequence[idx]

    async def _fake_sleep(delay):
        pass

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)
    monkeypatch.setattr(agent_chat_input.asyncio, "sleep", _fake_sleep)
    return calls


async def test_set_effort_success_sends_command_and_verifies(monkeypatch):
    from app.services import agent_chat_input

    calls = await _patch_effort_deps(
        monkeypatch, agent_chat_input,
        pane_sequence=[
            "❯ /effort high\n"
            "  ⎿  Set effort level to high (saved as your default for new sessions): ..."
        ],
    )

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.set_effort(agent, "high")

    assert len(calls) == 2  # /effort high (literal) + Enter — no Escape
    first, second = calls
    assert first[-3:] == ["-l", "--", "/effort high"]
    assert second[-1] == "Enter"


async def test_set_effort_success_session_only_level(monkeypatch):
    """max/ultracode are session-only by CLI design and never show the
    compact status-line badge — verification must succeed via the inline
    confirmation line alone (its "(this session only)" phrasing)."""
    from app.services import agent_chat_input

    calls = await _patch_effort_deps(
        monkeypatch, agent_chat_input,
        pane_sequence=[
            "❯ /effort max\n"
            "  ⎿  Set effort level to max (this session only): ..."
        ],
    )

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.set_effort(agent, "max")

    assert len(calls) == 2
    assert calls[0][-3:] == ["-l", "--", "/effort max"]
    assert calls[1][-1] == "Enter"


async def test_set_effort_accepts_all_six_discovered_levels(monkeypatch):
    """The full authoritative list from the CLI's own invalid-argument error
    message — low/medium/high/xhigh persist, max/ultracode are session-only,
    but all 6 must be accepted and verifiable via the confirmation line."""
    from app.services import agent_chat_input

    for level in agent_chat_input.ALLOWED_EFFORT_LEVELS:
        calls = await _patch_effort_deps(
            monkeypatch, agent_chat_input,
            # With command echo as in the real pane: since the stale-line fix
            # (18.08.2026) a confirmation only counts BEHIND the own echo.
            pane_sequence=[f"❯ /effort {level}\n  ⎿  Set effort level to {level} (...)"],
        )
        agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
        await agent_chat_input.set_effort(agent, level)
        assert calls[0][-3:] == ["-l", "--", f"/effort {level}"]


async def test_set_effort_rejects_non_allowlisted_level(monkeypatch):
    from app.services import agent_chat_input

    calls = await _patch_effort_deps(monkeypatch, agent_chat_input, pane_sequence=[None])

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    with pytest.raises(ValueError):
        # "auto" IS a CLI-accepted /effort argument (confirmed live) but is
        # deliberately excluded from ALLOWED_EFFORT_LEVELS — see the module
        # docstring for why (clears the override, no stable displayed state).
        await agent_chat_input.set_effort(agent, "auto")

    assert calls == []  # nothing delivered — validated before any docker call


async def test_set_effort_non_docker_agent_raises_input_not_supported(monkeypatch):
    from app.services import agent_chat_input

    calls = await _patch_effort_deps(monkeypatch, agent_chat_input, pane_sequence=[None])

    agent = _StubAgent(slug="hermes", agent_runtime="host")
    with pytest.raises(agent_chat_input.InputNotSupportedError):
        await agent_chat_input.set_effort(agent, "high")

    assert calls == []  # no docker exec attempted for an unsupported runtime


async def test_set_effort_host_without_claude_harness_not_supported(monkeypatch):
    """Host agent WITHOUT Claude harness stays unswitchable — the old
    boss case (harness=claude) has had its own switch path since 19.08.2026
    (bridge + transcript verify, own tests above)."""
    from app.services import agent_chat_input

    agent = _StubAgent(slug="hermes", agent_runtime="host", harness="hermes")
    with pytest.raises(agent_chat_input.InputNotSupportedError):
        await agent_chat_input.set_effort(agent, "high")


async def test_set_effort_preflight_blocks_when_working(monkeypatch):
    """I-1: a working pane must reject BEFORE anything is sent — not queue
    /effort behind the running turn."""
    from app.services import agent_chat_input

    calls = await _patch_effort_deps(
        monkeypatch, agent_chat_input, pane_sequence=[_WORKING_PANE]
    )

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    with pytest.raises(agent_chat_input.AgentBusyError):
        await agent_chat_input.set_effort(agent, "high")

    assert calls == []  # not even the send-keys call — TUI never touched


async def test_set_effort_preflight_blocks_when_permission_prompt(monkeypatch):
    """I-1: an open permission prompt must also reject before anything is
    sent — /effort would otherwise queue behind an unrelated approval."""
    from app.services import agent_chat_input

    calls = await _patch_effort_deps(
        monkeypatch, agent_chat_input, pane_sequence=[_PERMISSION_PROMPT_PANE]
    )

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    with pytest.raises(agent_chat_input.AgentBusyError):
        await agent_chat_input.set_effort(agent, "high")

    assert calls == []


async def test_set_effort_preflight_allows_idle_pane(monkeypatch):
    """A plain idle prompt (❯ with no spinner, no options) must NOT be
    misclassified as busy — regression guard for the transcript_active
    choice in _pane_is_busy (see its docstring: True would make every idle
    pane look "working" and permanently block this endpoint)."""
    from app.services import agent_chat_input

    calls = await _patch_effort_deps(
        monkeypatch, agent_chat_input,
        pane_sequence=[_IDLE_PANE, "❯ /effort low\n  ⎿  Set effort level to low (saved as your default for new sessions): ..."],
    )

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.set_effort(agent, "low")

    assert len(calls) == 2  # reached send-keys + Enter — preflight passed


async def test_set_effort_verification_timeout_sends_escape_and_raises(monkeypatch):
    """The abort path: the pane never shows the expected confirmation (CLI
    version drifted, an unexpected picker/autocomplete opened instead, ...),
    and the pane is confirmed idle (not busy) on the fresh re-check — so the
    Escape cleanup IS safe to send. Must raise EffortSwitchFailedError
    (-> router 409 effort_switch_failed) rather than silently claim success."""
    from app.services import agent_chat_input

    calls = await _patch_effort_deps(
        monkeypatch, agent_chat_input, pane_sequence=[_UNMATCHED_PANE]
    )

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    with pytest.raises(agent_chat_input.EffortSwitchFailedError):
        await agent_chat_input.set_effort(agent, "high")

    # /effort high + Enter + Escape (cleanup) — no false-positive success.
    assert len(calls) == 3
    assert calls[0][-3:] == ["-l", "--", "/effort high"]
    assert calls[1][-1] == "Enter"
    assert calls[2][-1] == "Escape"


async def test_set_effort_verification_timeout_working_pane_skips_escape(monkeypatch):
    """I-1's core scenario: preflight passes on an idle pane, /effort is
    sent, but by the time verification polls the pane a real turn has
    started (e.g. a queued task, or the /effort itself got interpreted as
    part of an in-flight prompt). The verify-timeout cleanup must NOT send
    Escape in that case — that would abort the now-running turn instead of
    tidying up a stray UI state."""
    from app.services import agent_chat_input

    calls = await _patch_effort_deps(
        monkeypatch, agent_chat_input,
        # index 0 (preflight): idle/unmatched -> not busy, proceeds.
        # index 1+ (verify loop + fresh re-check): working -> never matches
        # the effort marker AND confirms busy on the re-check.
        pane_sequence=[_UNMATCHED_PANE, _WORKING_PANE],
    )

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    with pytest.raises(agent_chat_input.EffortSwitchFailedError):
        await agent_chat_input.set_effort(agent, "high")

    # /effort high + Enter — NO Escape, because the fresh re-check saw "working".
    assert len(calls) == 2
    assert calls[0][-3:] == ["-l", "--", "/effort high"]
    assert calls[1][-1] == "Enter"


async def test_set_effort_confirms_cached_conversation_dialog(monkeypatch):
    """Sessions with cached history ask back ("Change effort level?",
    option "Yes" preselected) — found 19.08.2026 on the boss, also explains the
    R12b riddle: "Kept effort level as X" is the answer to a declined
    dialog. The verify confirms the dialog ONCE with Enter and then keeps
    polling normally."""
    from app.services import agent_chat_input

    dialog = (
        "❯ /effort low\n"
        "   Change effort level?\n"
        "   ❯ 1. Yes, switch to low\n"
        "     2. No, go back"
    )
    confirmed = dialog + "\n  ⎿  Set effort level to low (saved as your default for new sessions): ..."
    polls = {"n": 0}
    calls: list[list[str]] = []

    async def _fake_run(argv):
        calls.append(argv)

    idle = "⏺ ok\n\n❯ \n"

    async def _fake_capture_pane(agent):
        polls["n"] += 1
        # Poll 1 = preflight (quiet prompt — the dialog only appears as an
        # ANSWER to our /effort); poll 2 sees the dialog; after the
        # Enter (poll 3) the confirmation is there.
        if polls["n"] == 1:
            return idle
        return dialog if polls["n"] == 2 else confirmed

    async def _sleep(d): pass
    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)
    monkeypatch.setattr(agent_chat_input.asyncio, "sleep", _sleep)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.set_effort(agent, "low")
    # /effort low + Enter + genau EIN Dialog-Enter
    enters = [c for c in calls if c[-1] == "Enter"]
    assert len(enters) == 2
    assert len(calls) == 3


async def test_set_effort_ignores_stale_rejection_from_earlier_attempt(monkeypatch):
    """Operator live bug (evening of 18.08.2026): a "Kept effort level as
    auto" line from an EARLIER attempt was still visible in the pane. The
    verify poll searched the WHOLE pane and reported every new attempt
    immediately as rejected — every "Try again" click failed
    identically. The evaluation may only read what stands behind the echo of the
    OWN command."""
    from app.services import agent_chat_input

    # Exactly the bug shape: the old rejection is visible, the answer
    # to OUR command is not rendered yet. The unscoped poll read
    # "rejected" right here — before the CLI could even
    # answer. Only the follow-up poll brings the real confirmation.
    stale_pending = (
        "❯ /effort low\n"
        "  ⎿  Kept effort level as auto\n"        # corpse of the old attempt
        "❯ /effort low"                             # OUR echo, still unanswered
    )
    answered = stale_pending + "\n  ⎿  Set effort level to low (saved as your default for new sessions): ..."
    calls = await _patch_effort_deps(
        monkeypatch, agent_chat_input, pane_sequence=[stale_pending, stale_pending, answered],
    )
    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.set_effort(agent, "low")  # darf NICHT ablehnen
    assert len(calls) == 2  # kein Escape — normaler Erfolg


async def test_set_effort_ignores_stale_confirmation_from_earlier_attempt(monkeypatch):
    """Control test for the stale fix: even an OLD confirmation of the same level
    must not produce an immediate false success. Only when the confirmation actually appears behind the
    last echo does the switch count."""
    from app.services import agent_chat_input

    stale_conf_only = (
        "❯ /effort high\n"
        "  ⎿  Set effort level to high (saved as your default for new sessions): ...\n"
        "❯ /effort high"                            # new attempt, still without answer
    )
    real_conf = stale_conf_only + "\n  ⎿  Set effort level to high (saved as your default for new sessions): ..."
    polls = {"n": 0}
    calls: list[list[str]] = []

    async def _fake_run(argv):
        calls.append(argv)

    async def _fake_capture_pane(agent):
        polls["n"] += 1
        # Poll 1 = preflight (busy check), poll 2 = verify sees only the old
        # result + our unanswered echo, poll 3 = real confirmation.
        return stale_conf_only if polls["n"] <= 2 else real_conf

    async def _fake_sleep(delay):
        pass

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)
    monkeypatch.setattr(agent_chat_input.asyncio, "sleep", _fake_sleep)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.set_effort(agent, "high")
    # Poll 2 was NOT allowed to count the old success -> poll 3 was needed.
    assert polls["n"] == 3


async def test_set_effort_explicit_rejection_raises_distinct_error_no_escape(monkeypatch):
    """Live-verified on ein Container-Agent (2026-08-18): the CLI can answer a switch
    attempt with "Kept effort level as <X>" instead of "Set effort level to
    <X>" — an explicit decline, not a verification timeout. Must raise
    EffortSwitchRejectedError (-> router 409 effort_switch_rejected) WITH
    the CLI's own message, stop polling immediately (not burn the rest of
    the attempt budget), and send NO Escape — the CLI already answered and
    left the pane in a normal ready state, nothing to clean up."""
    from app.services import agent_chat_input

    poll_count = {"n": 0}
    calls: list[list[str]] = []

    async def _fake_run(argv):
        calls.append(argv)

    async def _fake_capture_pane(agent):
        poll_count["n"] += 1
        return "❯ /effort low\n  ⎿  Kept effort level as auto"

    async def _fake_sleep(delay):
        pass

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)
    monkeypatch.setattr(agent_chat_input.asyncio, "sleep", _fake_sleep)

    agent = _StubAgent(slug="alpha", agent_runtime="cli-bridge")
    with pytest.raises(agent_chat_input.EffortSwitchRejectedError) as exc_info:
        await agent_chat_input.set_effort(agent, "low")

    assert exc_info.value.cli_message == "Kept effort level as auto"
    # /effort low + Enter only — NO Escape (nothing to clean up).
    assert len(calls) == 2
    assert calls[0][-3:] == ["-l", "--", "/effort low"]
    assert calls[1][-1] == "Enter"
    # capture_pane was called exactly twice — once for the preflight
    # busy-check (passes: this pane text has a "❯" input marker, no
    # spinner) and once for the FIRST verify-loop poll, which already sees
    # the rejection and stops immediately — not after burning through all 5
    # verify attempts.
    assert poll_count["n"] == 2


async def test_set_effort_verification_absent_pane_counts_as_not_applied(monkeypatch):
    """capture_pane returning None (container gone, tmux window missing —
    pane_state's own documented None case) must be treated as "not verified
    yet" AND "not busy" (nothing to protect from interrupting), not crash
    the polling loop."""
    from app.services import agent_chat_input

    calls = await _patch_effort_deps(monkeypatch, agent_chat_input, pane_sequence=[None])

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    with pytest.raises(agent_chat_input.EffortSwitchFailedError):
        await agent_chat_input.set_effort(agent, "medium")

    assert calls[-1][-1] == "Escape"


# ══════════════════════════════════════════════════════════════════════════
# services/agent_chat_input.py — effort_capabilities
# ══════════════════════════════════════════════════════════════════════════


async def test_effort_capabilities_docker_agent_gets_full_level_list(monkeypatch, tmp_path):
    from app.services import agent_chat_input

    # Docker agent -> triggers the version-drift check -> resolve_cli_version
    # -> a real docker-exec subprocess call unless mocked (same real-host
    # concern as elsewhere in this file/round).
    async def _no_version(agent):
        return None

    monkeypatch.setattr(agent_chat_input, "resolve_cli_version", _no_version)
    # See below: "rex" really exists — never read against the real ~/.mc.
    monkeypatch.setattr(agent_chat_input, "_host_home", lambda: tmp_path)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    caps = await agent_chat_input.effort_capabilities(agent)

    assert caps == {
        "effortLevels": ["low", "medium", "high", "xhigh", "max", "ultracode"],
        "canSwitchEffort": True,
        # No settings.json in the tmp home -> honest None instead of a guessed value.
        "effort": None,
        "effortShared": False,
        # Switchable -> no reason needed. The reason only carries the case
        # "does not work, and for this reason" (see test_openclaude_capabilities).
        "effortReason": None,
    }
    # Same single-source constant set_effort validates against — no drift.
    assert caps["effortLevels"] == list(agent_chat_input.ALLOWED_EFFORT_LEVELS)


async def test_effort_capabilities_reports_persisted_default(monkeypatch, tmp_path):
    """The chip in the composer used to hang solely on the transcript's usage event —
    a freshly started session has none yet, so the
    control was missing completely and the effort was not switchable (operator finding
    18.08.2026). The agent's settings.json is the honest second source."""
    from app.services import agent_chat_input

    async def _no_version(agent):
        return None

    monkeypatch.setattr(agent_chat_input, "resolve_cli_version", _no_version)

    cfg = tmp_path / ".mc" / "agents" / "rex" / "claude-config"
    cfg.mkdir(parents=True)
    (cfg / "settings.json").write_text(json.dumps({"effortLevel": "xhigh", "model": "opus"}))
    monkeypatch.setattr(agent_chat_input, "_host_home", lambda: tmp_path)

    caps = await agent_chat_input.effort_capabilities(_StubAgent(slug="rex", agent_runtime="cli-bridge"))
    assert caps["effort"] == "xhigh"


async def test_effort_capabilities_ignores_unusable_settings(monkeypatch, tmp_path):
    """Fail silent instead of asserting: a missing file, broken JSON and an
    unknown value must all yield None — the UI then shows `auto`."""
    from app.services import agent_chat_input

    async def _no_version(agent):
        return None

    monkeypatch.setattr(agent_chat_input, "resolve_cli_version", _no_version)
    monkeypatch.setattr(agent_chat_input, "_host_home", lambda: tmp_path)
    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")

    # 1) Datei fehlt ganz
    assert (await agent_chat_input.effort_capabilities(agent))["effort"] is None

    cfg = tmp_path / ".mc" / "agents" / "rex" / "claude-config"
    cfg.mkdir(parents=True)

    # 2) kaputtes JSON
    (cfg / "settings.json").write_text("{ this is not json")
    assert (await agent_chat_input.effort_capabilities(agent))["effort"] is None

    # 3) a value set_effort would never accept
    (cfg / "settings.json").write_text(json.dumps({"effortLevel": "turbo"}))
    assert (await agent_chat_input.effort_capabilities(agent))["effort"] is None

    # 4) gueltiger Wert -> kommt durch
    (cfg / "settings.json").write_text(json.dumps({"effortLevel": "low"}))
    assert (await agent_chat_input.effort_capabilities(agent))["effort"] == "low"


async def test_capabilities_foreign_cli_gets_nothing_claude_specific():
    """Kimi/the omp agent are cli-bridge but NOT Claude: /effort and
    /model vocabulary must be neither offered nor typed there
    (critical test pass 18.08.2026 — before that every
    cli-bridge agent counted as Claude)."""
    from app.services import agent_chat_input

    # omp has been off this list since 02.09.2026: it has its own
    # thinking-level ladder (see block "omp: thinking level" below).
    for harness in ("kimi",):
        agent = _StubAgent(slug="kimi", agent_runtime="cli-bridge", harness=harness)
        caps = await agent_chat_input.effort_capabilities(agent)
        assert caps == {"effortLevels": [], "canSwitchEffort": False, "effort": None,
                        "effortShared": False, "effortReason": caps["effortReason"],
                        "effortModel": None}
        assert caps["effortReason"] in ("foreign_harness", "no_pane")
        slash = await agent_chat_input.slash_command_capabilities(agent)
        assert slash == {"slashCommands": []}
        models = await agent_chat_input.model_options_capabilities(agent)
        assert models == {"modelOptions": [], "model": None}
        with pytest.raises(agent_chat_input.InputNotSupportedError):
            await agent_chat_input.set_effort(agent, "high")


async def test_slash_command_capabilities_omp_lists_omp_builtins(monkeypatch, tmp_path):
    """Since 18.08.2026 omp got an EMPTY palette ("until its harness reports its own
    commands"). Operator finding 05.09.2026: the composer shows the
    omp agent nothing when typing "/". The omp builtins were paged live through
    the picker (omp v18.1.10, throwaway session; re-recorded
    at v18.10.1, 12.10.2026) — they must appear, Claude vocabulary (/help)
    must NOT be included, and the claude-config skills do not belong in an
    omp palette (omp does not read the folder). Since omp 18.5.0 omp has its
    OWN /effort, and 18.2.1 renamed /drop to /delete."""
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "_host_home", lambda: tmp_path)
    skills = tmp_path / ".mc" / "agents" / "ompy" / "claude-config" / "skills" / "mc-tdd"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text("---\nname: mc-tdd\ndescription: TDD\n---\n")
    agent_chat_input._slash_commands_cache.clear()

    agent = _StubAgent(slug="ompy", agent_runtime="cli-bridge", harness="omp")
    names = [c["name"] for c in (await agent_chat_input.slash_command_capabilities(agent))["slashCommands"]]

    for expected in ("compact", "model", "new", "shake", "autoresearch", "clear",
                     "delete", "effort", "annotate", "skills"):
        assert expected in names
    for foreign in ("help", "mc-tdd", "drop"):
        assert foreign not in names
    assert len(names) == len(set(names))

    # State texts („Plan: off", „Model: …") are snapshots, not a
    # description -> deliberately empty; real one-liners appear verbatim.
    by_name = {c["name"]: c["description"] for c in agent_chat_input._OMP_BUILTIN_SLASH_COMMANDS}
    assert by_name["plan"] is None
    assert by_name["model"] is None
    assert by_name["shake"] == "Drop heavy content from context (tool results, large blocks)"

    # kimi stays empty — its list has still not been recorded.
    kimi = _StubAgent(slug="kimi", agent_runtime="cli-bridge", harness="kimi")
    assert await agent_chat_input.slash_command_capabilities(kimi) == {"slashCommands": []}


async def test_effort_capabilities_host_claude_gets_ladder_but_no_switch(monkeypatch, tmp_path):
    """Boss shape (host + harness=claude, 18.08.2026): the harness's level
    ladder comes along, the right to switch does not — the frontend uses it to proportion
    the column of the read-only brain chip instead of showing the bare
    old label."""
    from app.services import agent_chat_input

    # Fourth sighting of the real-host leak pattern: the boss branch reads
    # ~/.claude/settings.json — without a tmp home the operator's REAL level would be here.
    monkeypatch.setattr(agent_chat_input, "_host_home", lambda: tmp_path)
    agent = _StubAgent(slug="boss", agent_runtime="host")
    agent.harness = "claude"
    caps = await agent_chat_input.effort_capabilities(agent)
    assert caps == {
        "effortLevels": list(agent_chat_input.ALLOWED_EFFORT_LEVELS),
        "canSwitchEffort": True,   # seit 19.08.2026: Bridge tippt, Transkript verifiziert
        "effort": None,
        "effortShared": True,      # Boss shares ~/.claude/settings.json with the operator
        "effortReason": None,
    }


async def test_set_effort_boss_types_via_bridge_and_verifies_in_transcript(monkeypatch, tmp_path):
    """Boss switch path (19.08.2026): the bridge types, the TRANSCRIPT confirms —
    /effort writes its stdout line into the session file. Only what is added
    after the previously noted file size is read (stale lesson)."""
    import json as _json
    from app.services import agent_chat_input

    f = tmp_path / "sess.jsonl"
    stale = _json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Set effort level to high (alt)"}]}}) + "\n"
    f.write_text(stale)
    import os, time as _t
    os.utime(f, (_t.time() - 300, _t.time() - 300))  # alt -> Preflight nicht busy

    sent: list = []
    async def _fake_bridge(keys):
        sent.extend(keys)
        # CLI "antwortet" ins Transkript
        with open(f, "a") as fh:
            fh.write(_json.dumps({"type": "user", "message": {"content": "cmd"}}) + "\n")
            fh.write(_json.dumps({"type": "system", "text": "Set effort level to max (this session only)"}) + "\n")

    async def _sleep(d): pass
    monkeypatch.setattr(agent_chat_input, "_send_boss_keys", _fake_bridge)
    monkeypatch.setattr(agent_chat_input.asyncio, "sleep", _sleep)
    import app.services.transcript_chat as tc
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tmp_path)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    await agent_chat_input.set_effort(agent, "max")
    assert sent and sent[0] == {"literal": "/effort max"}


async def test_set_effort_boss_ignores_stale_confirmation(monkeypatch, tmp_path):
    """If the (identical) confirmation stands only BEFORE the baseline, it is no
    success — without new lines the budget runs out, WITHOUT Escape (no pane,
    an Escape could abort real boss work)."""
    import json as _json
    from app.services import agent_chat_input

    f = tmp_path / "sess.jsonl"
    f.write_text(_json.dumps({"type": "system", "text": "Set effort level to max (this session only)"}) + "\n")
    import os, time as _t
    os.utime(f, (_t.time() - 300, _t.time() - 300))

    sent: list = []
    async def _fake_bridge(keys):
        sent.extend(keys)
    async def _sleep(d): pass
    monkeypatch.setattr(agent_chat_input, "_send_boss_keys", _fake_bridge)
    monkeypatch.setattr(agent_chat_input.asyncio, "sleep", _sleep)
    import app.services.transcript_chat as tc
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tmp_path)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    with pytest.raises(agent_chat_input.EffortSwitchFailedError):
        await agent_chat_input.set_effort(agent, "max")
    # Command + Enter + ONE blind dialog Enter — but NO Escape byte
    assert {"named": "Escape"} not in sent
    assert sent.count({"named": "Enter"}) == 2  # Submit-Enter + einmalige Dialog-Bestaetigung


async def test_set_effort_boss_busy_preflight_blocks(monkeypatch, tmp_path):
    """Fresh transcript + turn running (last substantive line not a pure
    answer text) -> AgentBusyError, NOTHING is typed."""
    import json as _json
    from app.services import agent_chat_input

    f = tmp_path / "sess.jsonl"
    f.write_text(_json.dumps({"type": "user", "message": {"content": "mach was"}}) + "\n")

    sent: list = []
    async def _fake_bridge(keys):
        sent.extend(keys)
    monkeypatch.setattr(agent_chat_input, "_send_boss_keys", _fake_bridge)
    import app.services.transcript_chat as tc
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tmp_path)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    with pytest.raises(agent_chat_input.AgentBusyError):
        await agent_chat_input.set_effort(agent, "max")
    assert sent == []


async def test_send_text_skips_readiness_gate_for_a_harness_without_a_pane_probe(monkeypatch):
    """the omp agent finding (19.08.2026): the readiness gate read with Claude rules —
    a foreign TUI never satisfies them, every send ended in 409 agent_starting.
    For a harness WITHOUT its own pane probe (kimi) it therefore stays off:
    no statement about readiness is better than a false rejection."""
    from app.services import agent_chat_input

    calls: list[list[str]] = []
    async def _fake_run(argv): calls.append(argv)
    async def _fake_marker(slug): pass
    async def _boom(agent):
        raise AssertionError("readiness gate must not run without its own pane probe")
    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "_touch_recycler_marker", _fake_marker)
    monkeypatch.setattr(agent_chat_input, "_wait_for_send_readiness", _boom)

    agent = _StubAgent(slug="kimi", agent_runtime="cli-bridge", harness="kimi")
    await agent_chat_input.send_text(agent, "hallo kimi")
    assert any("hallo kimi" in " ".join(c) for c in calls)


async def test_send_text_runs_the_readiness_gate_for_omp(monkeypatch):
    """Since there is an omp pane probe, the gate applies there too — otherwise
    a message lands in a booting TUI again (exactly the finding
    the gate was built for in the first place)."""
    from app.services import agent_chat_input

    calls: list[list[str]] = []
    gated: list[object] = []
    async def _fake_run(argv): calls.append(argv)
    async def _fake_marker(slug): pass
    async def _gate(agent): gated.append(agent)
    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "_touch_recycler_marker", _fake_marker)
    monkeypatch.setattr(agent_chat_input, "_wait_for_send_readiness", _gate)

    agent = _StubAgent(slug="omp-agent", agent_runtime="cli-bridge", harness="omp")
    await agent_chat_input.send_text(agent, "hallo omp-agent")
    assert gated == [agent]
    assert any("hallo omp-agent" in " ".join(c) for c in calls)
    # Text and the submitting Enter are TWO separate send-keys calls —
    # the separate-Enter rule applies to every transport path individually.
    assert calls[-1][-1] == "Enter"
    assert "Enter" not in calls[-2]


async def test_readiness_gate_uses_the_omp_pane_rules(monkeypatch):
    """The core of the finding: the same pane is ``unknown`` for Claude
    (-> 409) and ``idle`` for omp (-> let through)."""
    from app.services import agent_chat_input
    from tests.test_omp_chat import PANE_IDLE

    async def _capture(agent): return PANE_IDLE
    monkeypatch.setattr(agent_chat_input, "capture_pane", _capture)

    omp_agent = _StubAgent(slug="omp-agent", agent_runtime="cli-bridge", harness="omp")
    await agent_chat_input._wait_for_send_readiness(omp_agent)  # no error

    claude_agent = _StubAgent(slug="alpha", agent_runtime="cli-bridge", harness="claude")
    monkeypatch.setattr(agent_chat_input, "_SEND_READINESS_POLL_ATTEMPTS", 1)
    monkeypatch.setattr(agent_chat_input, "_SEND_READINESS_POLL_INTERVAL_SECONDS", 0)
    with pytest.raises(agent_chat_input.AgentStartingError):
        await agent_chat_input._wait_for_send_readiness(claude_agent)


async def test_effort_capabilities_host_without_claude_harness_gets_nothing():
    """Host agent WITHOUT Claude harness (unset/legacy): neither ladder nor
    switch right — the boss case with harness=claude gets the ladder
    (own test above)."""
    from app.services import agent_chat_input

    agent = _StubAgent(slug="boss", agent_runtime="host", harness=None)
    caps = await agent_chat_input.effort_capabilities(agent)

    assert caps == {"effortLevels": [], "canSwitchEffort": False, "effort": None,
                    "effortShared": False, "effortReason": caps["effortReason"],
                    # ``effortModel`` is in EVERY answer with a reason, so that the
                    # frontend has a fixed shape — the CLI named
                    # no model here, though.
                    "effortModel": None}
    assert caps["effortReason"] in ("foreign_harness", "no_pane")


async def test_effort_capabilities_other_host_agent_cannot_switch():
    from app.services import agent_chat_input

    agent = _StubAgent(slug="hermes", agent_runtime="host", harness="hermes")
    caps = await agent_chat_input.effort_capabilities(agent)

    assert caps == {"effortLevels": [], "canSwitchEffort": False, "effort": None,
                    "effortShared": False, "effortReason": caps["effortReason"],
                    # ``effortModel`` is in EVERY answer with a reason, so that the
                    # frontend has a fixed shape — the CLI named
                    # no model here, though.
                    "effortModel": None}
    assert caps["effortReason"] in ("foreign_harness", "no_pane")


# ══════════════════════════════════════════════════════════════════════════
# services/agent_chat_input.py — effort-levels version-drift check
#
# ALLOWED_EFFORT_LEVELS is NEVER auto-reprobed on a version mismatch
# (/effort persists to settings.json — an unattended reprobe would silently
# change a real agent's default) — this only logs, once per cli_version
# fleet-wide via a Redis SET NX EX dedup.
# ══════════════════════════════════════════════════════════════════════════


async def test_effort_capabilities_matching_version_does_not_log(monkeypatch, fake_redis, caplog):
    import app.redis_client as redis_client_mod
    from app.services import agent_chat_input

    monkeypatch.setattr(redis_client_mod, "_redis", fake_redis)

    async def _matching_version(agent):
        return agent_chat_input._EFFORT_LEVELS_VERIFIED_CLI_VERSION["claude"]

    monkeypatch.setattr(agent_chat_input, "resolve_cli_version", _matching_version)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    with caplog.at_level("WARNING", logger="mc.agent_chat_input"):
        await agent_chat_input.effort_capabilities(agent)

    assert "phase-0 follow-up" not in caplog.text


async def test_effort_capabilities_version_drift_logs_once_per_version(monkeypatch, fake_redis, caplog):
    import app.redis_client as redis_client_mod
    from app.services import agent_chat_input

    monkeypatch.setattr(redis_client_mod, "_redis", fake_redis)

    async def _newer_version(agent):
        return "2.9.999"

    monkeypatch.setattr(agent_chat_input, "resolve_cli_version", _newer_version)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    with caplog.at_level("WARNING", logger="mc.agent_chat_input"):
        await agent_chat_input.effort_capabilities(agent)
        first_count = caplog.text.count("phase-0 follow-up")
        caplog.clear()
        await agent_chat_input.effort_capabilities(agent)  # same version again
        second_count = caplog.text.count("phase-0 follow-up")

    assert first_count == 1
    assert second_count == 0  # deduped via the Redis SET NX


async def test_effort_capabilities_no_version_does_not_log(monkeypatch, fake_redis, caplog):
    """resolve_cli_version returning None (container gone, check failed) is
    a normal "can't tell" outcome, not evidence of drift — must not log."""
    import app.redis_client as redis_client_mod
    from app.services import agent_chat_input

    monkeypatch.setattr(redis_client_mod, "_redis", fake_redis)

    async def _no_version(agent):
        return None

    monkeypatch.setattr(agent_chat_input, "resolve_cli_version", _no_version)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    with caplog.at_level("WARNING", logger="mc.agent_chat_input"):
        caps = await agent_chat_input.effort_capabilities(agent)

    assert "phase-0 follow-up" not in caplog.text
    # Still returns the normal capability payload — the drift check is
    # purely observability, never affects the response.
    assert caps["canSwitchEffort"] is True


async def test_effort_capabilities_still_returns_levels_despite_drift(monkeypatch, fake_redis):
    """The whole point: a version mismatch changes nothing about what's
    served — same static, verified level list either way."""
    import app.redis_client as redis_client_mod
    from app.services import agent_chat_input

    monkeypatch.setattr(redis_client_mod, "_redis", fake_redis)

    async def _newer_version(agent):
        return "2.9.999"

    monkeypatch.setattr(agent_chat_input, "resolve_cli_version", _newer_version)
    # "rex" is a real fleet slug: without this patch the test reads the
    # settings.json of the RUNNING agent from the host and becomes dependent on its current
    # effort level (same real-host leak class as the mocked
    # subprocess calls above).
    monkeypatch.setattr(agent_chat_input, "_host_home", lambda: tmp_path)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    caps = await agent_chat_input.effort_capabilities(agent)

    assert caps == {
        "effortLevels": ["low", "medium", "high", "xhigh", "max", "ultracode"],
        "canSwitchEffort": True,
        "effort": None,
        "effortShared": False,
        "effortReason": None,
    }


# ══════════════════════════════════════════════════════════════════════════
# services/agent_chat_input.py — model_options_capabilities
#
# Config-driven (settings.model_aliases + transcript_chat.resolve_context_window
# via settings.context_windows) — not agent/runtime-gated, unlike effort/
# slash-command capabilities.
# ══════════════════════════════════════════════════════════════════════════


async def _patch_model_options_deps(monkeypatch, agent_chat_input, *, catalog, observed, model=None):
    monkeypatch.setattr(
        agent_chat_input, "discover_model_catalog", _async_return(catalog)
    )
    monkeypatch.setattr(
        agent_chat_input, "get_observed_model_windows", _async_return(observed)
    )
    # "rex" is a real fleet slug: without this patch the new
    # capabilities.model branch would read the settings.json of the RUNNING agent from the host
    # (real-host leak, third sighting today — same class as with the
    # mocked subprocesses and the effort tests).
    monkeypatch.setattr(agent_chat_input, "_persisted_model", lambda slug: model)


def _async_return(value):
    async def _fn(*args, **kwargs):
        return value
    return _fn


async def test_model_options_capabilities_falls_back_to_static_aliases_when_catalog_empty(monkeypatch):
    """Empty catalog (cold cache / no harness for this runtime / discovery
    failed) -> settings.model_aliases is the fallback, exactly like before
    harness-catalog discovery existed."""
    from app.services import agent_chat_input

    await _patch_model_options_deps(monkeypatch, agent_chat_input, catalog=[], observed={})

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    caps = await agent_chat_input.model_options_capabilities(agent)

    options = {o["command"]: o for o in caps["modelOptions"]}
    assert set(options) == {"default", "opus", "sonnet", "haiku", "fable"}
    assert options["opus"] == {
        "command": "opus", "label": "Opus", "contextWindow": 1_000_000,
    }
    assert options["sonnet"] == {
        "command": "sonnet", "label": "Sonnet", "contextWindow": 1_000_000,
    }
    assert options["haiku"] == {
        "command": "haiku", "label": "Haiku", "contextWindow": 200_000,
    }
    # "default" resolves to whatever settings.model_aliases["default"]
    # points at (claude-sonnet-5) — same 1M window, not a special case.
    assert options["default"]["contextWindow"] == 1_000_000


async def test_model_options_capabilities_boss_reads_shared_operator_config(monkeypatch, tmp_path):
    """Boss reads ~/.claude/settings.json (CLAUDE_CONFIG_DIR unset). Without
    this branch a "—" stood in the composer after /clear until the first
    message produced a usage event (operator screenshot 19.08.2026).
    Counterpart to the ghost-model test below: THIS path is the
    right one, the mc agent pattern the wrong one."""
    import json as _json
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "discover_model_catalog", _async_return([]))
    monkeypatch.setattr(agent_chat_input, "get_observed_model_windows", _async_return({}))
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(_json.dumps({"model": "opus"}))
    # Ghost config in the mc pattern next to it — must NOT win.
    ghost = tmp_path / ".mc" / "agents" / "boss" / "claude-config"
    ghost.mkdir(parents=True)
    (ghost / "settings.json").write_text(_json.dumps({"model": "glm-5.1:cloud"}))
    monkeypatch.setattr(agent_chat_input, "_host_home", lambda: tmp_path)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    caps = await agent_chat_input.model_options_capabilities(agent)
    assert caps["model"] == "opus"


async def test_model_options_capabilities_host_agent_never_reads_stale_config(monkeypatch, tmp_path):
    """Live finding right after the deploy (18.08.2026): the boss' capabilities.model
    was "glm-5.1:cloud" — from ~/.mc/agents/boss/claude-config, a folder
    lying fallow since April, which the boss (host, CLAUDE_CONFIG_DIR unset)
    never reads. A persisted model may ONLY be read for docker/cli-bridge;
    for host agents None is the only honest answer."""
    from app.services import agent_chat_input

    # DELIBERATELY not _patch_model_options_deps: that would stub _persisted_model
    # — and exactly its real behaviour is the subject under test here.
    # (The first version of this test fell into the trap: the "restore" of the
    # real function grabbed the already set stub — the sabotage probe
    # did not pass. Hence stub only the two discovery dependencies.)
    monkeypatch.setattr(agent_chat_input, "discover_model_catalog", _async_return([]))
    monkeypatch.setattr(agent_chat_input, "get_observed_model_windows", _async_return({}))
    # Create a ghost config — it MUST NOT be read.
    cfg = tmp_path / ".mc" / "agents" / "boss" / "claude-config"
    cfg.mkdir(parents=True)
    (cfg / "settings.json").write_text('{"model": "glm-5.1:cloud"}')
    monkeypatch.setattr(agent_chat_input, "_host_home", lambda: tmp_path)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    caps = await agent_chat_input.model_options_capabilities(agent)
    assert caps["model"] is None


async def test_model_options_capabilities_unknown_model_id_yields_null_window(monkeypatch):
    from app.services import agent_chat_input
    from app.config import settings

    monkeypatch.setattr(
        settings, "model_aliases", {"mystery": "some-future-model-nobody-configured"}
    )
    await _patch_model_options_deps(monkeypatch, agent_chat_input, catalog=[], observed={})

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    caps = await agent_chat_input.model_options_capabilities(agent)

    assert caps == {
        "model": None,
        "modelOptions": [
            {"command": "mystery", "label": "Mystery", "contextWindow": None},
        ]
    }


async def test_model_options_capabilities_prefers_discovered_catalog_over_static_aliases(monkeypatch):
    """A non-empty catalog (the agent's OWN /model picker rows) wins over
    settings.model_aliases entirely — including surfacing a LOCAL model row
    the static alias map has no entry for at all."""
    from app.services import agent_chat_input

    catalog = [
        {"command": "default", "label": "Default"},
        {"command": "opus", "label": "Opus"},
        {"command": "Qwen/Qwen3.6-35B-A3B-FP8", "label": "Qwen/Qwen3.6-35B-A3B-FP8"},
    ]
    await _patch_model_options_deps(monkeypatch, agent_chat_input, catalog=catalog, observed={})

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    caps = await agent_chat_input.model_options_capabilities(agent)

    commands = [o["command"] for o in caps["modelOptions"]]
    # "fable" is appended at the end: the picker hides it (see
    # _PICKER_HIDDEN_CLAUDE_ALIASES) — everything before it is the catalog verbatim.
    assert commands == ["default", "opus", "Qwen/Qwen3.6-35B-A3B-FP8", "fable"]
    # Known aliases in the catalog still resolve a window via model_aliases.
    options = {o["command"]: o for o in caps["modelOptions"]}
    assert options["opus"]["contextWindow"] == 1_000_000
    # The local model isn't in model_aliases at all — no window guess exists
    # for it yet (would come from the observed map once a real turn runs on
    # it), so null rather than a fabricated number.
    assert options["Qwen/Qwen3.6-35B-A3B-FP8"]["contextWindow"] is None


async def test_model_options_capabilities_observed_map_overrides_config_seed(monkeypatch):
    """The observed-window tier (real statusline reads from the fleet)
    outranks the static settings.context_windows seed — same precedence
    resolve_context_window itself documents."""
    from app.services import agent_chat_input

    await _patch_model_options_deps(
        monkeypatch, agent_chat_input,
        catalog=[],
        observed={"claude-haiku-4-5": 999_999},  # config seed says 200_000
    )

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    caps = await agent_chat_input.model_options_capabilities(agent)

    options = {o["command"]: o for o in caps["modelOptions"]}
    assert options["haiku"]["contextWindow"] == 999_999


# ══════════════════════════════════════════════════════════════════════════
# services/agent_chat_input.py — slash_command_capabilities
#
# Skills are discovered from <claude-config>/skills/*/SKILL.md — the SAME
# per-agent directory plugin_manager.sync_agent_skills_to_disk populates for
# both plain custom skills and resolved plugin-provided symlinks, scanned
# via plugin_manager.list_skills_in_dir (reused, not reimplemented). Every
# test here clears the module-level ~60s cache first (keyed by slug) so
# results can't leak across tests.
# ══════════════════════════════════════════════════════════════════════════


def _write_skill(skills_dir, name: str, description: str | None) -> None:
    skill_dir = skills_dir / name
    skill_dir.mkdir(parents=True)
    if description is None:
        (skill_dir / "SKILL.md").write_text("# no frontmatter here\njust prose\n")
    else:
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {description}\n---\nbody\n"
        )


async def test_slash_command_capabilities_docker_merges_builtins_and_skills(monkeypatch, tmp_path):
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "_slash_commands_cache", {})
    skills_dir = tmp_path / "skills"
    _write_skill(skills_dir, "mc-debug", "Debug MC issues systematically")
    _write_skill(skills_dir, "mc-review-geben", "Give a structured code review")
    monkeypatch.setattr(agent_chat_input, "_agent_skills_dir", lambda slug: skills_dir)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    caps = await agent_chat_input.slash_command_capabilities(agent)

    names = [c["name"] for c in caps["slashCommands"]]
    assert names == [
        "model", "effort", "clear", "new", "compact", "context", "status", "help", "resume",
        "mc-debug", "mc-review-geben",
    ]
    skill_entries = {c["name"]: c["description"] for c in caps["slashCommands"][len(agent_chat_input._BUILTIN_SLASH_COMMANDS):]}
    assert skill_entries == {
        "mc-debug": "Debug MC issues systematically",
        "mc-review-geben": "Give a structured code review",
    }


async def test_claude_builtins_offer_new_as_clear_alias(monkeypatch, tmp_path):
    """Claude Code accepts ``/new`` (an alias of ``/clear``, read from the
    CLI's own command table) — so a Claude terminal agent's "/" menu lists it,
    and MC's palette can put it on top like on every other chat."""
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "_slash_commands_cache", {})
    agent = _StubAgent(slug="boss", agent_runtime="host")
    names = [c["name"] for c in (await agent_chat_input.slash_command_capabilities(agent))["slashCommands"]]
    assert "new" in names
    assert names.index("new") == names.index("clear") + 1
    # Typed into the terminal, MC records it as a session reset like /clear.
    assert agent_chat_input._terminal_reset("/new") is not None


def test_claude_builtins_match_the_frontend_fixture():
    """The Composer tests feed the exact list a Claude agent gets from here
    (``__fixtures__/claudeSlashCommands.json``) — so a palette picture or test
    can never again show a command the backend does not send."""
    import json
    import pathlib

    from app.services import agent_chat_input

    fixture = (
        pathlib.Path(__file__).resolve().parents[2]
        / "frontend-v2" / "src" / "components" / "chat" / "__fixtures__" / "claudeSlashCommands.json"
    )
    assert list(agent_chat_input._BUILTIN_SLASH_COMMANDS) == json.loads(fixture.read_text(encoding="utf-8"))


async def test_slash_command_capabilities_missing_skills_dir_builtins_only(monkeypatch, tmp_path):
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "_slash_commands_cache", {})
    monkeypatch.setattr(
        agent_chat_input, "_agent_skills_dir", lambda slug: tmp_path / "does-not-exist"
    )

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    caps = await agent_chat_input.slash_command_capabilities(agent)

    assert caps == {"slashCommands": list(agent_chat_input._BUILTIN_SLASH_COMMANDS)}


async def test_slash_command_capabilities_malformed_skill_md_included_with_no_description(monkeypatch, tmp_path):
    """A SKILL.md with no parseable description: line doesn't break
    discovery or get dropped — it shows up with description=None, and a
    sibling well-formed skill in the same dir is discovered normally."""
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "_slash_commands_cache", {})
    skills_dir = tmp_path / "skills"
    _write_skill(skills_dir, "broken-skill", None)
    _write_skill(skills_dir, "good-skill", "A perfectly normal skill")
    # A directory entry with no SKILL.md at all must be silently excluded.
    (skills_dir / "not-a-skill").mkdir(parents=True)
    monkeypatch.setattr(agent_chat_input, "_agent_skills_dir", lambda slug: skills_dir)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    caps = await agent_chat_input.slash_command_capabilities(agent)

    skill_entries = {c["name"]: c["description"] for c in caps["slashCommands"][len(agent_chat_input._BUILTIN_SLASH_COMMANDS):]}
    assert skill_entries == {
        "broken-skill": None,
        "good-skill": "A perfectly normal skill",
    }


async def test_slash_command_capabilities_host_agent_skips_skill_scan_entirely(monkeypatch, tmp_path):
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "_slash_commands_cache", {})

    def _boom(slug):
        raise AssertionError("skills scan must not be attempted for a host agent")

    monkeypatch.setattr(agent_chat_input, "_agent_skills_dir", _boom)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    caps = await agent_chat_input.slash_command_capabilities(agent)

    assert caps == {"slashCommands": list(agent_chat_input._BUILTIN_SLASH_COMMANDS)}


async def test_discover_skill_commands_result_is_cached(monkeypatch, tmp_path):
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "_slash_commands_cache", {})
    skills_dir = tmp_path / "skills"
    _write_skill(skills_dir, "mc-debug", "Debug MC issues")
    call_count = {"n": 0}

    real_list_skills_in_dir = agent_chat_input.list_skills_in_dir

    def _counting_list_skills_in_dir(d):
        call_count["n"] += 1
        return real_list_skills_in_dir(d)

    monkeypatch.setattr(agent_chat_input, "list_skills_in_dir", _counting_list_skills_in_dir)
    monkeypatch.setattr(agent_chat_input, "_agent_skills_dir", lambda slug: skills_dir)

    await agent_chat_input._discover_skill_commands("rex")
    await agent_chat_input._discover_skill_commands("rex")

    assert call_count["n"] == 1  # second call served from the ~60s cache


# ══════════════════════════════════════════════════════════════════════════
# Router: /agents/{id}/chat/input
# ══════════════════════════════════════════════════════════════════════════


async def test_post_chat_input_204_and_forwards_text(auth_client: AsyncClient, make_agent, monkeypatch):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    calls = []

    async def _fake_send_text(a, text, **_kw):
        calls.append((a.id, text))

    import app.routers.agent_chat as agent_chat_mod

    monkeypatch.setattr(agent_chat_mod, "send_text", _fake_send_text)

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/input", json={"text": "hello"}
    )

    assert resp.status_code == 204, resp.text
    assert calls == [(agent.id, "hello")]


async def test_post_chat_input_422_empty_text(auth_client: AsyncClient, make_agent):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/input", json={"text": "   "}
    )

    assert resp.status_code == 422


async def test_post_chat_input_422_too_long(auth_client: AsyncClient, make_agent):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/input", json={"text": "x" * 20001}
    )

    assert resp.status_code == 422


async def test_post_chat_input_422_nul_byte(auth_client: AsyncClient, make_agent):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/input", json={"text": "hello\x00world"}
    )

    assert resp.status_code == 422


async def test_post_chat_input_422_other_control_char(auth_client: AsyncClient, make_agent):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/input", json={"text": "hello\x1bworld"}
    )

    assert resp.status_code == 422


async def test_post_chat_input_allows_newline_and_tab(auth_client: AsyncClient, make_agent, monkeypatch):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    async def _fake_send_text(a, text, **_kw):
        pass

    import app.routers.agent_chat as agent_chat_mod

    monkeypatch.setattr(agent_chat_mod, "send_text", _fake_send_text)

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/input", json={"text": "line one\n\tline two"}
    )

    assert resp.status_code == 204, resp.text


async def test_post_chat_input_404_unknown_agent(auth_client: AsyncClient):
    resp = await auth_client.post(
        f"/api/v1/agents/{uuid.uuid4()}/chat/input", json={"text": "hi"}
    )
    assert resp.status_code == 404


async def test_post_chat_input_409_unsupported_runtime(auth_client: AsyncClient, make_agent):
    agent = await make_agent(name="Hermes", agent_runtime="host", slug="hermes")

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/input", json={"text": "hi"}
    )

    assert resp.status_code == 409
    assert resp.json() == {"reason": "input_not_supported"}


async def test_post_chat_input_409_agent_starting(auth_client: AsyncClient, make_agent, monkeypatch):
    """Send-readiness-gate hardening: when send_text's gate never sees the
    pane become ready (booting/plugin-loading/recycler-respawn), the router
    must surface 409 {"reason": "agent_starting"} instead of a 500 or a
    silently-swallowed lost keystroke."""
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    import app.routers.agent_chat as agent_chat_mod

    async def _fake_send_text(a, text, **_kw):
        raise agent_chat_mod.AgentStartingError()

    monkeypatch.setattr(agent_chat_mod, "send_text", _fake_send_text)

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/input", json={"text": "hi"}
    )

    assert resp.status_code == 409
    assert resp.json() == {"reason": "agent_starting"}


async def test_post_chat_input_502_when_boss_bridge_did_not_confirm(auth_client: AsyncClient, make_agent, monkeypatch):
    """05.09.2026: boss delivery without an ack from the bridge is an error, not a
    204 — the chat takes the echo back and tells the operator, instead of
    showing a message as sent that never arrived."""
    agent = await make_agent(name="Boss", agent_runtime="host")

    import app.routers.agent_chat as agent_chat_mod

    async def _fake_send_text(a, text, **_kw):
        raise agent_chat_mod.BossDeliveryError("no server running on /tmp/x")

    monkeypatch.setattr(agent_chat_mod, "send_text", _fake_send_text)

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/input", json={"text": "hi"}
    )

    assert resp.status_code == 502
    assert resp.json() == {"reason": "boss_delivery_failed", "detail": "no server running on /tmp/x"}


async def test_post_chat_keys_502_when_boss_bridge_did_not_confirm(auth_client: AsyncClient, make_agent, monkeypatch):
    agent = await make_agent(name="Boss", agent_runtime="host")

    import app.routers.agent_chat as agent_chat_mod

    async def _fake_send_keys(a, keys):
        raise agent_chat_mod.BossDeliveryError("bridge: connection refused")

    monkeypatch.setattr(agent_chat_mod, "send_keys", _fake_send_keys)

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/keys", json={"keys": ["Escape"]}
    )

    assert resp.status_code == 502
    assert resp.json()["reason"] == "boss_delivery_failed"


async def test_post_chat_input_requires_auth(client: AsyncClient, make_agent):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    resp = await client.post(
        f"/api/v1/agents/{agent.id}/chat/input", json={"text": "hi"}
    )

    assert resp.status_code == 401


# ══════════════════════════════════════════════════════════════════════════
# Router: /agents/{id}/chat/keys
# ══════════════════════════════════════════════════════════════════════════


async def test_post_chat_keys_204_and_forwards_keys(auth_client: AsyncClient, make_agent, monkeypatch):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    calls = []

    async def _fake_send_keys(a, keys):
        calls.append((a.id, keys))

    import app.routers.agent_chat as agent_chat_mod

    monkeypatch.setattr(agent_chat_mod, "send_keys", _fake_send_keys)

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/keys", json={"keys": ["Escape", "Enter"]}
    )

    assert resp.status_code == 204, resp.text
    assert calls == [(agent.id, ["Escape", "Enter"])]


async def test_post_chat_keys_422_non_allowlisted(auth_client: AsyncClient, make_agent):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/keys", json={"keys": ["F5"]}
    )

    assert resp.status_code == 422


async def test_post_chat_keys_422_too_many_keys(auth_client: AsyncClient, make_agent):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/keys", json={"keys": ["Enter"] * 17}
    )

    assert resp.status_code == 422


async def test_post_chat_keys_allows_max_keys(auth_client: AsyncClient, make_agent, monkeypatch):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    async def _fake_send_keys(a, keys):
        pass

    import app.routers.agent_chat as agent_chat_mod

    monkeypatch.setattr(agent_chat_mod, "send_keys", _fake_send_keys)

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/keys", json={"keys": ["Enter"] * 16}
    )

    assert resp.status_code == 204, resp.text


async def test_post_chat_keys_404_unknown_agent(auth_client: AsyncClient):
    resp = await auth_client.post(
        f"/api/v1/agents/{uuid.uuid4()}/chat/keys", json={"keys": ["Enter"]}
    )
    assert resp.status_code == 404


async def test_post_chat_keys_409_unsupported_runtime(auth_client: AsyncClient, make_agent):
    agent = await make_agent(name="Hermes", agent_runtime="host", slug="hermes")

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/keys", json={"keys": ["Enter"]}
    )

    assert resp.status_code == 409
    assert resp.json() == {"reason": "input_not_supported"}


async def test_post_chat_keys_requires_auth(client: AsyncClient, make_agent):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    resp = await client.post(
        f"/api/v1/agents/{agent.id}/chat/keys", json={"keys": ["Enter"]}
    )

    assert resp.status_code == 401


# ══════════════════════════════════════════════════════════════════════════
# Router: /agents/{id}/chat/effort
# ══════════════════════════════════════════════════════════════════════════


async def test_post_chat_effort_204_and_forwards_level(auth_client: AsyncClient, make_agent, monkeypatch):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    calls = []

    async def _fake_set_effort(a, level):
        calls.append((a.id, level))

    import app.routers.agent_chat as agent_chat_mod

    monkeypatch.setattr(agent_chat_mod, "set_effort", _fake_set_effort)

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/effort", json={"level": "high"}
    )

    assert resp.status_code == 204, resp.text
    assert calls == [(agent.id, "high")]


async def test_post_chat_effort_accepts_all_six_discovered_levels(auth_client: AsyncClient, make_agent, monkeypatch):
    from app.services.agent_chat_input import ALLOWED_EFFORT_LEVELS

    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    async def _fake_set_effort(a, level):
        pass

    import app.routers.agent_chat as agent_chat_mod

    monkeypatch.setattr(agent_chat_mod, "set_effort", _fake_set_effort)

    for level in ALLOWED_EFFORT_LEVELS:
        resp = await auth_client.post(
            f"/api/v1/agents/{agent.id}/chat/effort", json={"level": level}
        )
        assert resp.status_code == 204, f"level={level!r}: {resp.text}"


async def test_post_chat_effort_422_non_allowlisted_level(auth_client: AsyncClient, make_agent, monkeypatch):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    import app.routers.agent_chat as agent_chat_mod
    from app.services.agent_chat_input import set_effort as real_set_effort

    monkeypatch.setattr(agent_chat_mod, "set_effort", real_set_effort)

    # "auto" is a real CLI-accepted /effort argument but deliberately
    # excluded from ALLOWED_EFFORT_LEVELS (see module docstring) — 422, not 204.
    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/effort", json={"level": "auto"}
    )

    assert resp.status_code == 422


async def test_post_chat_effort_404_unknown_agent(auth_client: AsyncClient):
    resp = await auth_client.post(
        f"/api/v1/agents/{uuid.uuid4()}/chat/effort", json={"level": "high"}
    )
    assert resp.status_code == 404


async def test_post_chat_effort_409_unsupported_runtime(auth_client: AsyncClient, make_agent):
    agent = await make_agent(name="Hermes", agent_runtime="host", slug="hermes")

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/effort", json={"level": "high"}
    )

    assert resp.status_code == 409
    assert resp.json() == {"reason": "input_not_supported"}


async def test_post_chat_effort_409_boss_unsupported_no_pane_probe(auth_client: AsyncClient, make_agent):
    """v1 scope: Boss has an input channel (send_text/send_keys) but no pane
    probe, so effort switching stays docker-only for it too."""
    agent = await make_agent(name="Boss", agent_runtime="host", slug="boss")

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/effort", json={"level": "high"}
    )

    assert resp.status_code == 409
    assert resp.json() == {"reason": "input_not_supported"}


async def test_post_chat_effort_409_switch_failed(auth_client: AsyncClient, make_agent, monkeypatch):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    import app.routers.agent_chat as agent_chat_mod
    from app.services.agent_chat_input import EffortSwitchFailedError

    async def _fake_set_effort(a, level):
        raise EffortSwitchFailedError()

    monkeypatch.setattr(agent_chat_mod, "set_effort", _fake_set_effort)

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/effort", json={"level": "high"}
    )

    assert resp.status_code == 409
    assert resp.json() == {"reason": "effort_switch_failed"}


async def test_post_chat_effort_409_agent_busy(auth_client: AsyncClient, make_agent, monkeypatch):
    """I-1: the router maps AgentBusyError to its own 409 reason, distinct
    from effort_switch_failed — the composer chip needs to tell "don't
    interrupt a working turn" apart from "the switch itself didn't verify"."""
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    import app.routers.agent_chat as agent_chat_mod
    from app.services.agent_chat_input import AgentBusyError

    async def _fake_set_effort(a, level):
        raise AgentBusyError()

    monkeypatch.setattr(agent_chat_mod, "set_effort", _fake_set_effort)

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/effort", json={"level": "high"}
    )

    assert resp.status_code == 409
    assert resp.json() == {"reason": "agent_busy"}


async def test_post_chat_effort_409_switch_rejected_with_cli_message(auth_client: AsyncClient, make_agent, monkeypatch):
    """Distinct from effort_switch_failed: the CLI explicitly declined the
    switch (live-verified on ein Container-Agent), and its own message text is surfaced
    so the UI can show the operator WHY."""
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    import app.routers.agent_chat as agent_chat_mod
    from app.services.agent_chat_input import EffortSwitchRejectedError

    async def _fake_set_effort(a, level):
        raise EffortSwitchRejectedError("Kept effort level as auto")

    monkeypatch.setattr(agent_chat_mod, "set_effort", _fake_set_effort)

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/effort", json={"level": "low"}
    )

    assert resp.status_code == 409
    assert resp.json() == {
        "reason": "effort_switch_rejected",
        "message": "Kept effort level as auto",
    }


async def test_post_chat_effort_requires_auth(client: AsyncClient, make_agent):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge")

    resp = await client.post(
        f"/api/v1/agents/{agent.id}/chat/effort", json={"level": "high"}
    )

    assert resp.status_code == 401


# ══════════════════════════════════════════════════════════════════════════
# Review round 20.08.2026 — findings from the PR review of #325
# ══════════════════════════════════════════════════════════════════════════

async def test_set_effort_dialog_marker_only_counts_behind_the_command_echo(monkeypatch):
    """Finding 2: the dialog branch searched the WHOLE pane and ran BEFORE the
    trimming behind the command echo — exactly the old-scrollback bug
    that the rejection line two lines further down already fixes.

    Shape: switching effort twice within one scrollback. On the
    FIRST verify poll the "Change effort level?" line of the EARLIER
    switch is still visible above the new echo. Before the fix a
    stray Enter fired there into the agent's LIVE window (submits what the operator
    is typing at the moment) and consumed ``confirmed_dialog`` — the REAL dialog
    was never answered, the budget ran out, the operator got 409."""
    from app.services import agent_chat_input

    alter_verlauf = (
        "❯ /effort low\n"
        "   Change effort level?\n"
        "   ❯ 1. Yes, switch to low\n"
        "     2. No, go back\n"
        "  ⎿  Set effort level to low (saved as your default for new sessions): ...\n"
    )
    # Poll 1: new echo rendered, nothing behind it yet.
    poll1 = alter_verlauf + "❯ /effort high\n"
    # Poll 2: the confirmation of the NEW switch stands behind the echo.
    poll2 = poll1 + "  ⎿  Set effort level to high (saved as your default for new sessions): ...\n"

    polls = {"n": 0}
    calls: list[list[str]] = []

    async def _fake_run(argv):
        calls.append(argv)

    async def _fake_capture_pane(agent):
        polls["n"] += 1
        if polls["n"] == 1:
            return _IDLE_PANE  # Preflight
        return poll1 if polls["n"] == 2 else poll2

    async def _sleep(d): pass
    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)
    monkeypatch.setattr(agent_chat_input.asyncio, "sleep", _sleep)

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    await agent_chat_input.set_effort(agent, "high")

    # ONLY /effort high + the submit Enter. No stray Enter from the old dialog.
    assert len(calls) == 2, calls
    assert calls[0][-3:] == ["-l", "--", "/effort high"]
    assert calls[1][-1] == "Enter"


async def _boss_effort_env(monkeypatch, tmp_path, agent_chat_input):
    """Shared wiring of the boss effort tests: collect bridge bytes,
    do not sleep, transcript directory on tmp_path."""
    sent: list = []

    async def _fake_bridge(keys):
        sent.extend(keys)

    async def _sleep(d): pass
    monkeypatch.setattr(agent_chat_input, "_send_boss_keys", _fake_bridge)
    monkeypatch.setattr(agent_chat_input.asyncio, "sleep", _sleep)
    import app.services.transcript_chat as tc
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tmp_path)
    return sent


async def test_set_effort_boss_never_reads_whole_files(monkeypatch, tmp_path):
    """Finding 3: if ``find_active_session`` returned None on entry (boss
    fresh start, directory still empty, stat race), baseline_path stayed
    None — and the else branch read the WHOLE file in EVERY one of the 24 rounds.
    The boss' real directory has 53 files / 981 MB, the largest 124.9 MB:
    that would be ~3 GB of reading and 24 consecutive ~125 MB allocations in
    ONE POST /chat/effort — on a Docker VM with a 5 GB cap.

    The test pins the property, not the number: NEVER a
    whole file is read. Before the fix it failed with 24 read_text calls
    on a 2 MB file."""
    import json as _json
    from pathlib import Path as _Path
    from app.services import agent_chat_input
    import app.services.transcript_chat as tc

    gross = tmp_path / "gross.jsonl"
    fuellzeile = _json.dumps({"type": "system", "text": "x" * 2000}) + "\n"
    gross.write_text(fuellzeile * 1000)  # ~2 MB

    read_text_calls: list[str] = []
    _orig_read_text = _Path.read_text

    def _spy_read_text(self, *a, **k):
        read_text_calls.append(str(self))
        return _orig_read_text(self, *a, **k)

    monkeypatch.setattr(_Path, "read_text", _spy_read_text)

    sent = await _boss_effort_env(monkeypatch, tmp_path, agent_chat_input)

    # Only AFTER typing does the file become visible as the active session —
    # exactly the situation in which baseline_path stayed None.
    sessions = {"n": 0}

    def _fake_find(_dir):
        sessions["n"] += 1
        return None if sessions["n"] == 1 else (gross, 0.0)

    monkeypatch.setattr(tc, "find_active_session", _fake_find)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    with pytest.raises(agent_chat_input.EffortSwitchFailedError):
        await agent_chat_input.set_effort(agent, "max")

    assert sent and sent[0] == {"literal": "/effort max"}
    assert [c for c in read_text_calls if str(gross) in c] == [], read_text_calls


async def test_set_effort_boss_finds_confirmation_appended_after_first_sighting(monkeypatch, tmp_path):
    """Counterpart to the test above: the growth is indeed read.
    The file appears only in the verify loop; what is appended AFTER that
    must carry the confirmation and lead to 204."""
    import json as _json
    from app.services import agent_chat_input
    import app.services.transcript_chat as tc

    f = tmp_path / "sess.jsonl"
    f.write_text(_json.dumps({"type": "system", "text": "alter Kram"}) + "\n")

    sent = await _boss_effort_env(monkeypatch, tmp_path, agent_chat_input)

    sessions = {"n": 0}

    def _fake_find(_dir):
        sessions["n"] += 1
        if sessions["n"] == 1:
            return None
        if sessions["n"] == 3:
            with open(f, "a") as fh:
                fh.write(_json.dumps({
                    "type": "system", "text": "Set effort level to max (this session only)"
                }) + "\n")
        return (f, 0.0)

    monkeypatch.setattr(tc, "find_active_session", _fake_find)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    await agent_chat_input.set_effort(agent, "max")
    assert sent and sent[0] == {"literal": "/effort max"}


async def test_set_effort_boss_stat_race_does_not_trust_old_lines(monkeypatch, tmp_path):
    """Finding 4: ``baseline_path`` was set BEFORE the try, but in ``except
    OSError`` only ``baseline_size = 0`` was reset. The loop then took
    the ``path == baseline_path`` branch with offset 0 and read the WHOLE
    file — a "Set effort level to max" line from an hour ago satisfied
    the marker and yielded 204 success although nothing was applied.

    Here: the baseline stat fails, the file carries only an OLD
    confirmation. Expectation: no false success."""
    import json as _json
    from pathlib import Path as _Path
    from app.services import agent_chat_input
    import app.services.transcript_chat as tc

    f = tmp_path / "sess.jsonl"
    f.write_text(_json.dumps({
        "type": "system", "text": "Set effort level to max (this session only)"
    }) + "\n")

    sent = await _boss_effort_env(monkeypatch, tmp_path, agent_chat_input)
    monkeypatch.setattr(tc, "find_active_session", lambda _dir: (f, 0.0))

    # Exactly ONE stat failure: that of the baseline read.
    _orig_stat = _Path.stat
    race = {"done": False}

    def _racing_stat(self, *a, **k):
        if not race["done"] and self == f:
            race["done"] = True
            raise OSError(2, "No such file or directory")
        return _orig_stat(self, *a, **k)

    monkeypatch.setattr(_Path, "stat", _racing_stat)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    with pytest.raises(agent_chat_input.EffortSwitchFailedError):
        await agent_chat_input.set_effort(agent, "max")
    assert sent and sent[0] == {"literal": "/effort max"}


async def test_set_effort_boss_stat_race_does_not_fake_a_rejection(monkeypatch, tmp_path):
    """Flip side of the same finding: an OLD "Kept effort level as low" line
    must not report a switch that just worked as rejected.
    After the stat race only what is added afterwards counts."""
    import json as _json
    from pathlib import Path as _Path
    from app.services import agent_chat_input
    import app.services.transcript_chat as tc

    f = tmp_path / "sess.jsonl"
    f.write_text(_json.dumps({
        "type": "system", "text": "Kept effort level as low"
    }) + "\n")

    sent = await _boss_effort_env(monkeypatch, tmp_path, agent_chat_input)

    zaehler = {"n": 0}

    def _fake_find(_dir):
        zaehler["n"] += 1
        if zaehler["n"] == 3:
            with open(f, "a") as fh:
                fh.write(_json.dumps({
                    "type": "system", "text": "Set effort level to max (this session only)"
                }) + "\n")
        return (f, 0.0)

    monkeypatch.setattr(tc, "find_active_session", _fake_find)

    _orig_stat = _Path.stat
    race = {"done": False}

    def _racing_stat(self, *a, **k):
        if not race["done"] and self == f:
            race["done"] = True
            raise OSError(2, "No such file or directory")
        return _orig_stat(self, *a, **k)

    monkeypatch.setattr(_Path, "stat", _racing_stat)

    agent = _StubAgent(slug="boss", agent_runtime="host")
    await agent_chat_input.set_effort(agent, "max")
    assert sent and sent[0] == {"literal": "/effort max"}


async def test_effort_capabilities_non_boss_host_claude_agent_gets_no_switch(monkeypatch, tmp_path):
    """Finding 5: ``_target_kind`` returns "boss" ONLY for host + a slug from
    _BOSS_SLUGS; everything else raises InputNotSupportedError, which
    ``effort_capabilities`` swallows to kind=None — and then it fell into the
    harness=="claude" branch. Migration 0163 sets harness='claude' on EVERY
    host agent with an Anthropic runtime, not only on the boss. Such an agent
    reported canSwitchEffort=true, read the operator's PERSONAL ~/.claude/settings.json
    for the chip — and every pull on the control gave 409
    input_not_supported: exactly the "click it, nothing happens" error that
    #325 wanted to fix."""
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "_host_home", lambda: tmp_path)
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text('{"effortLevel": "xhigh"}')

    agent = _StubAgent(slug="jarvis", agent_runtime="host")
    agent.harness = "claude"

    caps = await agent_chat_input.effort_capabilities(agent)
    assert caps == {
        "effortLevels": [], "canSwitchEffort": False, "effort": None,
        "effortShared": False,
        # Since the openclaude round the answer carries a REASON. Here it
        # is "no_pane" and not "foreign_harness": the agent does run
        # Claude Code — it lacks the channel, not the CLI capability. The
        # UI can explain that instead of silently omitting the control.
        "effortReason": "no_pane",
        # No model name, because no picker was asked here — nothing
        # is asserted.
        "effortModel": None,
    }
    # And the operator's personal settings.json was NOT read —
    # the actual damage of the old behaviour.
    assert caps["effort"] is None

    # And the endpoint would have rejected it anyway — the promise was empty.
    with pytest.raises(agent_chat_input.InputNotSupportedError):
        await agent_chat_input.set_effort(agent, "high")


# ── omp: thinking level (effort counterpart) via the status line ──────────────────
#
# Live finding on an agent's omp pane (omp v16.4.6, 02.09.2026): omp has NO
# ``/thinking <level>`` command in the TUI — the text landed as a normal
# message at the model. What exists: Shift+Tab (tmux ``BTab``) turns the
# level in the ring ``off -> auto -> minimal -> low -> medium -> high -> xhigh
# -> off``, and the status line above the input field shows it immediately:
#   ``╭── π  > ⬢ MC model · ◒ high > 📁 /workspace > …``
# The short forms ``min``/``med`` are recorded literally like this; ``off`` has
# no suffix at all (``⬢ MC model >``).

def _omp_pane(level_suffix: str | None) -> str:
    suffix = f" · {level_suffix}" if level_suffix else ""
    return (
        " - Keine neuen Nachrichten — Inbox leer, nichts zu tun.\n"  # lang-de-ok: recorded omp pane text
        f"╭── π  > ⬢ MC model{suffix} > 📁 /workspace > ◫ 5.9%/500K ⟲ ▶──────◀ ──╮\n"
        "╰─                                                                ─╯\n"
    )


async def _patch_omp_effort_deps(monkeypatch, agent_chat_input, *, pane_sequence: list):
    calls = await _patch_effort_deps(monkeypatch, agent_chat_input, pane_sequence=pane_sequence)
    persisted: list[tuple[str, str]] = []

    async def _fake_persist(slug, level):
        persisted.append((slug, level))

    monkeypatch.setattr(agent_chat_input, "_persist_omp_thinking_level", _fake_persist)
    return calls, persisted


async def test_set_effort_omp_cycles_shift_tab_until_status_line_matches(monkeypatch):
    from app.services import agent_chat_input

    calls, persisted = await _patch_omp_effort_deps(
        monkeypatch, agent_chat_input,
        pane_sequence=[
            _omp_pane("◒ high"),   # EIN Capture: Preflight (idle) + Ausgangsstufe
            _omp_pane("◕ xhigh"),  # nach Druck 1
            _omp_pane(None),       # 2: off
            _omp_pane("⟳ auto"),   # 3
            _omp_pane("○ min"),    # 4
            _omp_pane("◔ low"),    # 5 -> Ziel
        ],
    )
    agent = _StubAgent(slug="alpha", agent_runtime="cli-bridge", harness="omp")
    await agent_chat_input.set_effort(agent, "low")

    assert [c[-1] for c in calls] == ["BTab"] * 5
    assert all("send-keys" in c for c in calls)
    assert persisted == [("alpha", "low")]


async def test_set_effort_omp_is_a_noop_when_already_there(monkeypatch):
    from app.services import agent_chat_input

    calls, persisted = await _patch_omp_effort_deps(
        monkeypatch, agent_chat_input, pane_sequence=[_omp_pane("◒ high")],
    )
    agent = _StubAgent(slug="alpha", agent_runtime="cli-bridge", harness="omp")
    await agent_chat_input.set_effort(agent, "high")
    assert calls == []
    # Persist anyway: the file is the default for the next
    # task relaunch, and the status line says nothing about the file.
    assert persisted == [("alpha", "high")]


async def test_set_effort_omp_gives_up_after_one_full_ring(monkeypatch):
    """A model without reasoning ignores Shift+Tab (the level stays) —
    after one full round it is over, without Escape (nothing to clean up:
    no command sits in the input field)."""
    from app.services import agent_chat_input

    calls, persisted = await _patch_omp_effort_deps(
        monkeypatch, agent_chat_input, pane_sequence=[_omp_pane("◒ high")],
    )
    agent = _StubAgent(slug="alpha", agent_runtime="cli-bridge", harness="omp")
    with pytest.raises(agent_chat_input.EffortSwitchFailedError):
        await agent_chat_input.set_effort(agent, "low")
    assert len(calls) == agent_chat_input._OMP_THINKING_RING_MAX_PRESSES
    assert all(c[-1] == "BTab" for c in calls)
    assert persisted == []


async def test_set_effort_omp_busy_preflight_uses_omp_pane_rules(monkeypatch):
    from app.services import agent_chat_input
    from tests.test_omp_chat import PANE_WORKING_GENERIC

    calls, persisted = await _patch_omp_effort_deps(
        monkeypatch, agent_chat_input, pane_sequence=[PANE_WORKING_GENERIC],
    )
    agent = _StubAgent(slug="alpha", agent_runtime="cli-bridge", harness="omp")
    with pytest.raises(agent_chat_input.AgentBusyError):
        await agent_chat_input.set_effort(agent, "low")
    assert calls == [] and persisted == []


async def test_set_effort_omp_off_is_session_only(monkeypatch):
    """omp's own settings enum has no ``off`` as default (the CLI
    never persists it itself) — like max/ultracode with Claude: applies only
    to the running session, the file stays untouched."""
    from app.services import agent_chat_input

    calls, persisted = await _patch_omp_effort_deps(
        monkeypatch, agent_chat_input,
        pane_sequence=[_omp_pane("◕ xhigh"), _omp_pane(None)],
    )
    agent = _StubAgent(slug="alpha", agent_runtime="cli-bridge", harness="omp")
    await agent_chat_input.set_effort(agent, "off")
    assert [c[-1] for c in calls] == ["BTab"]
    assert persisted == []


async def test_set_effort_omp_rejects_auto_and_claude_only_levels():
    from app.services import agent_chat_input

    agent = _StubAgent(slug="alpha", agent_runtime="cli-bridge", harness="omp")
    for level in ("auto", "ultracode", "max"):
        with pytest.raises(ValueError):
            await agent_chat_input.set_effort(agent, level)


async def test_effort_capabilities_omp_reads_level_from_status_line(monkeypatch):
    from app.services import agent_chat_input

    async def _no_version(agent):
        return None
    async def _capture(agent):
        return _omp_pane("◑ med")
    monkeypatch.setattr(agent_chat_input, "resolve_cli_version", _no_version)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _capture)

    agent = _StubAgent(slug="alpha", agent_runtime="cli-bridge", harness="omp")
    caps = await agent_chat_input.effort_capabilities(agent)
    assert caps == {
        "effortLevels": ["off", "minimal", "low", "medium", "high", "xhigh"],
        "canSwitchEffort": True,
        "effort": "medium",
        "effortShared": False,
        "effortReason": None,
        "effortLive": True,
    }


async def test_effort_capabilities_omp_marks_status_line_as_live_truth(monkeypatch, tmp_path):
    """Live finding 03.09.2026 (omp agent): Shift+Tab switches appear immediately in
    the status line, but the last ``usage`` event of the transcript still carries
    the level of the PREVIOUS turn. After a page reload the chip therefore showed
    ``high`` while the pane had long said ``low``. ``effortLive``
    tells the frontend: this level is younger than any usage — it wins."""
    from app.services import agent_chat_input

    async def _no_version(agent):
        return None
    async def _capture(agent):
        return _omp_pane("◔ low")
    monkeypatch.setattr(agent_chat_input, "resolve_cli_version", _no_version)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _capture)

    omp = _StubAgent(slug="alpha", agent_runtime="cli-bridge", harness="omp")
    assert (await agent_chat_input.effort_capabilities(omp))["effortLive"] is True

    # Claude Code reads from settings.json — that is the default for NEW
    # sessions, not the level of the running one. There usage stays the truth.
    monkeypatch.setattr(agent_chat_input, "_host_home", lambda: tmp_path)
    claude = _StubAgent(slug="alpha", agent_runtime="cli-bridge", harness="claude")
    assert "effortLive" not in await agent_chat_input.effort_capabilities(claude)


async def test_effort_capabilities_omp_auto_shows_no_level(monkeypatch):
    """``auto`` is not a selectable level (it is the classifier) —
    the chip then honestly shows "auto"/empty instead of a false fill."""
    from app.services import agent_chat_input

    async def _no_version(agent):
        return None
    async def _capture(agent):
        return _omp_pane("⟳ auto")
    monkeypatch.setattr(agent_chat_input, "resolve_cli_version", _no_version)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _capture)

    agent = _StubAgent(slug="alpha", agent_runtime="cli-bridge", harness="omp")
    caps = await agent_chat_input.effort_capabilities(agent)
    assert caps["canSwitchEffort"] is True and caps["effort"] is None


async def test_effort_capabilities_omp_without_status_line_cannot_switch(monkeypatch):
    from app.services import agent_chat_input

    async def _no_version(agent):
        return None
    async def _capture(agent):
        return None
    monkeypatch.setattr(agent_chat_input, "resolve_cli_version", _no_version)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _capture)

    agent = _StubAgent(slug="alpha", agent_runtime="cli-bridge", harness="omp")
    caps = await agent_chat_input.effort_capabilities(agent)
    assert caps["canSwitchEffort"] is False
    assert caps["effortReason"] == "no_pane"
    assert caps["effortLevels"] == ["off", "minimal", "low", "medium", "high", "xhigh"]


async def test_model_options_capabilities_adds_fable_when_the_picker_hides_it(monkeypatch):
    """Live 03.09.2026 (Claude Code 2.1.259, OAuth token in the container): the
    /model picker lists Default/Sonnet/Opus/Haiku — Fable is missing although
    ``/model fable`` is accepted, persisted ("model": "fable") and the
    status line afterwards shows "Fable 5.1"; only THEN does the line appear in the picker.
    The catalog mirrors the picker and therefore concealed Fable from every
    Claude agent. The vouched-for but hidden aliases are appended
    — with a window from the configuration, at the end, without duplicates."""
    from app.services import agent_chat_input

    catalog = [
        {"command": "default", "label": "Default"},
        {"command": "sonnet", "label": "Sonnet"},
        {"command": "opus", "label": "Opus"},
        {"command": "haiku", "label": "Haiku"},
    ]
    await _patch_model_options_deps(monkeypatch, agent_chat_input, catalog=catalog, observed={})

    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    caps = await agent_chat_input.model_options_capabilities(agent)

    commands = [o["command"] for o in caps["modelOptions"]]
    assert commands == ["default", "sonnet", "opus", "haiku", "fable"]
    options = {o["command"]: o for o in caps["modelOptions"]}
    assert options["fable"] == {
        "command": "fable", "label": "Fable", "contextWindow": 1_000_000,
    }


async def test_model_options_capabilities_does_not_duplicate_fable_once_the_picker_lists_it(monkeypatch):
    from app.services import agent_chat_input

    catalog = [
        {"command": "default", "label": "Default"},
        {"command": "fable", "label": "Fable"},
        {"command": "opus", "label": "Opus"},
    ]
    await _patch_model_options_deps(monkeypatch, agent_chat_input, catalog=catalog, observed={})

    caps = await agent_chat_input.model_options_capabilities(
        _StubAgent(slug="rex", agent_runtime="cli-bridge")
    )
    assert [o["command"] for o in caps["modelOptions"]] == ["default", "fable", "opus"]


async def test_model_options_capabilities_never_adds_claude_aliases_to_a_foreign_harness(monkeypatch):
    """openclaude validates and persists immediately — a guessed token
    switches real agents over there. The addition applies only to Claude Code."""
    from app.services import agent_chat_input

    catalog = [{"command": "opus", "label": "Opus 4.1"}]
    await _patch_model_options_deps(monkeypatch, agent_chat_input, catalog=catalog, observed={})

    caps = await agent_chat_input.model_options_capabilities(
        _StubAgent(slug="rex", agent_runtime="cli-bridge", harness="openclaude")
    )
    assert [o["command"] for o in caps["modelOptions"]] == ["opus"]


def test_last_sent_registry_hands_the_text_over_exactly_once():
    """send_text remembers per agent what was typed last; the
    preview picks it up ONCE and sets it as an anchor (see tailer)."""
    from app.services import agent_chat_input as m

    assert m.pop_last_sent("a") is None
    m.note_sent("a", "erster")
    m.note_sent("a", "zweiter")     # only the latest counts
    m.note_sent("b", "anderer Agent")
    assert m.pop_last_sent("a") == "zweiter"
    assert m.pop_last_sent("a") is None
    assert m.pop_last_sent("b") == "anderer Agent"


async def test_send_text_notes_the_text_for_the_preview_anchor(monkeypatch):
    from app.services import agent_chat_input

    async def _fake_run(argv):
        pass

    async def _fake_capture_pane(agent):
        return _IDLE_PANE

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _fake_run)
    monkeypatch.setattr(agent_chat_input, "capture_pane", _fake_capture_pane)
    agent = _StubAgent(slug="rex", agent_runtime="cli-bridge")
    agent.id = "agent-rex"
    await agent_chat_input.send_text(agent, "hello agent")
    assert agent_chat_input.pop_last_sent("agent-rex") == "hello agent"
