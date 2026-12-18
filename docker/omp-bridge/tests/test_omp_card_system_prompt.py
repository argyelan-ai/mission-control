#!/usr/bin/env python3
"""The Operating Card is part of omp's system prompt in EVERY ACP session.

Found live (2026-12): an omp chat got no MC instructions at all. The chat
daemon starts ``omp acp`` through ``acp_client.default_command()``, which
passed no prompt option; the card only reached TASK prompts, prepended as
text by the bridge. An omp agent in a chat then installed a skill by hand
(git clone, npm, pip --break-system-packages) — it had never seen the rule.

Contract:

1. ``default_command()`` (fleet branch) appends
   ``--append-system-prompt=$HOME/.claude/CARD.md`` when that file is
   readable and non-empty — the file only exists while the agent's
   ``use_operating_card`` flag is on (docker_agent_sync). Append, not
   replace: omp keeps its own coder prompt.
2. No card, an empty card, an unreadable card → no flag at all: omp would
   otherwise take the PATH STRING as the appended prompt.
3. The sealed command is unchanged, card or not.
4. Under OMP_DRIVER=acp the card is NOT also prepended to the task prompt,
   the wake-up nudge or the ACP context prefix (no double card). The native
   driver keeps its prepend (it does not start through default_command).
5. Against a real ``omp`` binary (skipped when none is installed): the card
   text is in the system message of the first model request, after omp's
   own prompt; without a card it is not.

    pytest docker/omp-bridge/tests/test_omp_card_system_prompt.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import acp_client  # noqa: E402
import bridge  # noqa: E402

CANARY = "CARD-CANARY-5f3a"
CARD_TEXT = f"# Operating Card — Probe\n\n{CANARY}: never install a skill yourself.\n"


@pytest.fixture
def fleet(monkeypatch, tmp_path):
    """A fleet (non-sealed) environment with its own HOME and no guard hook."""
    monkeypatch.delenv("MC_SEAL_PROFILE", raising=False)
    monkeypatch.setenv("OMP_GUARD_HOOK_FILE", str(tmp_path / "no-hook.mjs"))
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    return home


def _card(home: Path, text: str = CARD_TEXT) -> Path:
    path = home / ".claude" / "CARD.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ── 1-3. the command ─────────────────────────────────────────────────────────

def test_card_is_appended_to_the_system_prompt(fleet):
    card = _card(fleet)
    assert acp_client.default_command() == [
        "omp", "acp", f"--append-system-prompt={card}"]


def test_card_comes_after_the_guard_hook(fleet, monkeypatch, tmp_path):
    hook = tmp_path / "guard-hook.mjs"
    hook.write_text("export default () => {};\n")
    monkeypatch.setenv("OMP_GUARD_HOOK_FILE", str(hook))
    card = _card(fleet)
    assert acp_client.default_command() == [
        "omp", "acp", "--hook", str(hook), f"--append-system-prompt={card}"]


def test_never_replaces_omps_own_prompt(fleet):
    _card(fleet)
    cmd = acp_client.default_command()
    assert not any(a.startswith("--system-prompt") for a in cmd), cmd


def test_no_card_no_flag(fleet):
    assert acp_client.default_command() == ["omp", "acp"]


@pytest.mark.parametrize("text", ["", "  \n\t\n"])
def test_empty_card_no_flag(fleet, text):
    _card(fleet, text)
    assert acp_client.default_command() == ["omp", "acp"]


def test_unreadable_card_no_flag(fleet):
    (fleet / ".claude" / "CARD.md").mkdir()  # a directory: open() fails
    assert acp_client.default_command() == ["omp", "acp"]


def test_acp_client_starts_with_the_card(fleet):
    card = _card(fleet)
    c = acp_client.ACPClient(cwd=str(fleet))
    assert c._command[-1] == f"--append-system-prompt={card}"


def test_sealed_command_is_unchanged_by_a_card(fleet, monkeypatch, tmp_path):
    gate = tmp_path / "seal-gate.mjs"
    gate.write_text("export default () => {}")
    prompt = tmp_path / "system-prompt.md"
    prompt.write_text("You are a sealed place.\n")
    monkeypatch.setenv("MC_SEAL_PROFILE", "sealed.reader")
    monkeypatch.setenv("OMP_SEAL_GATE_HOOK", str(gate))
    monkeypatch.setenv("OMP_SEAL_SYSTEM_PROMPT", str(prompt))
    without = acp_client.default_command()
    _card(fleet)
    assert acp_client.default_command() == without == [
        "omp", "acp", "--hook", str(gate),
        "--no-tools", "--no-context-files", "--no-skills", "--no-rules",
        "--append-system-prompt=", f"--system-prompt={prompt}"]


# ── 4. no double card under ACP ──────────────────────────────────────────────

def test_acp_context_prefix_never_inlines_a_card(tmp_path):
    (tmp_path / "TASK.md").write_text("# Task\nDo the thing.")
    (tmp_path / "CARD.md").write_text(CARD_TEXT)
    prefix = bridge.acp_context_prefix(str(tmp_path))
    assert "Do the thing." in prefix
    assert CANARY not in prefix and "CARD.md" not in prefix


def _delivery(tmp: Path, **kw):
    return bridge._MsgDelivery(
        _NoTui(),
        signal_file=str(tmp / "sig.ndjson"), queue_dir=str(tmp / "queue"),
        ack_dir=str(tmp / "ack"), task_lock_path=str(tmp / "task.lock"),
        nudge_state_file=str(tmp / "nudge-state"), nudge_msg_file=str(tmp / "nudge.msg"),
        log=lambda _m: None, **kw,
    )


class _NoTui:
    def inject_file(self, path, **_kw):
        return True


def _msg(seq):
    return {"id": f"m{seq}", "thread_id": "th", "seq": seq, "sender": "op",
            "message_type": "dm", "body": "hi"}


def test_acp_nudge_carries_no_card(tmp_path):
    _card(tmp_path)
    sent: list[str] = []
    dv = _delivery(tmp_path, acp_prompt=lambda text: (sent.append(text), True)[1])
    dv.home_dir = str(tmp_path)
    dv.nudge([_msg(3)])
    assert sent, "the wake-up was not sent"
    assert CANARY not in sent[0], sent[0]
    assert "mc inbox" in sent[0]


def test_native_nudge_still_carries_the_card(tmp_path):
    _card(tmp_path)
    dv = _delivery(tmp_path)
    dv.home_dir = str(tmp_path)
    dv.nudge([_msg(3)])
    assert Path(dv.nudge_msg_file).read_text(encoding="utf-8").startswith("# Operating Card")


_ENV_KEYS = (
    "HOME", "PI_CODING_AGENT_DIR", "OMP_DRIVER", "OMP_ACP_CWD", "OMP_ACP_PERMISSIONS",
    "MSG_DELIVERY_MODE", "OMP_HOME", "OMP_TURN_SIGNAL_FILE", "OMP_TASK_LOCK_FILE",
    "OMP_MSG_QUEUE_DIR", "OMP_MSG_ACK_DIR", "OMP_MSG_NUDGE_STATE_FILE",
    "OMP_MSG_NUDGE_MSG_FILE", "OMP_MAX_RETRIES", "OMP_MAX_CONTINUES",
    "OMP_TASK_DEADLINE", "OMP_PROFILE",
)


def test_acp_task_prompt_carries_no_card():
    """The real serve loop on the ACP branch: what reaches omp's
    `session/prompt` is the task (+ completion contract), not the card —
    the card is already in the process's system prompt."""
    from test_ack_on_first_activity import NORMAL, Recording
    from test_acp_adapter import InProcessFake

    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    orig_run = bridge.run_acp_once
    fakes: list = []
    seen: list[str] = []
    try:
        with tempfile.TemporaryDirectory(prefix="card-acp-") as td:
            tmp = Path(td)
            for d in ("agent", "workspace", "home/.claude"):
                (tmp / d).mkdir(parents=True)
            _card(tmp / "home")
            (tmp / "workspace" / "CARD.md").write_text(CARD_TEXT)  # a stray cwd copy
            os.environ.update({
                "HOME": str(tmp / "home"),
                "PI_CODING_AGENT_DIR": str(tmp / "agent"),
                "OMP_DRIVER": "acp", "OMP_ACP_CWD": str(HERE),
                "OMP_ACP_PERMISSIONS": "yolo", "MSG_DELIVERY_MODE": "nudge",
                "OMP_HOME": str(tmp / "omp"),
                "OMP_TURN_SIGNAL_FILE": str(tmp / "turn-signal.ndjson"),
                "OMP_TASK_LOCK_FILE": str(tmp / "task.lock"),
                "OMP_MSG_QUEUE_DIR": str(tmp / "msg-q"),
                "OMP_MSG_ACK_DIR": str(tmp / "msg-ack"),
                "OMP_MSG_NUDGE_STATE_FILE": str(tmp / "nudge-state"),
                "OMP_MSG_NUDGE_MSG_FILE": str(tmp / "nudge-msg"),
                "OMP_MAX_RETRIES": "0", "OMP_MAX_CONTINUES": "0",
            })
            os.environ.pop("OMP_TASK_DEADLINE", None)
            os.environ.pop("OMP_PROFILE", None)

            def spy_run(prompt, **kw):
                fake = InProcessFake(NORMAL, [])
                fakes.append(fake)
                real_prompt = fake.client.prompt

                def recording_prompt(sid, text, *a, **k):
                    seen.append(text)
                    return real_prompt(sid, text, *a, **k)

                fake.client.prompt = recording_prompt
                kw["client_factory"] = lambda: fake.client
                return orig_run(prompt, **kw)

            bridge.run_acp_once = spy_run
            task = {"id": "task-1", "board_id": "board-1", "dispatch_attempt_id": "att-1",
                    "prompt": "# New Task: Probe\n\nDo the thing.",
                    "workspace_path": str(tmp / "workspace")}
            states = iter([{"state": "new_task", "task": task}])
            bridge.serve_loop(
                poll_interval=0, max_iterations=1,
                _poll_fn=lambda: next(states, {"state": "idle"}),
                _lifecycle_factory=lambda t: Recording(), _run_factory=None,
                _sleep=lambda _s: None,
                _context_env_path=str(tmp / "mc-context.env"),
            )
    finally:
        bridge.run_acp_once = orig_run
        for f in fakes:
            try:
                f.close()
            except Exception:  # noqa: BLE001
                pass
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    assert seen, "no prompt reached omp"
    assert "Do the thing." in seen[0]
    assert CANARY not in seen[0], seen[0][:400]


# ── 5. the real omp binary ───────────────────────────────────────────────────

MODEL = "card-probe"


class _StandIn(BaseHTTPRequestHandler):
    """A model on loopback that records every request and answers `ok`."""

    def log_message(self, *_a):
        return

    def do_GET(self):  # /v1/models
        body = json.dumps({"object": "list", "data": [{"id": MODEL, "object": "model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            self.server.requests.append(json.loads(raw or b"{}"))
        except ValueError:
            self.server.requests.append({})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        base = {"id": "x", "object": "chat.completion.chunk", "model": MODEL, "created": 0}
        for chunk in (
            {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"},
                                  "finish_reason": None}]},
            {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ):
            self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True


def _system_text(request: dict) -> str:
    parts = []
    for m in request.get("messages") or []:
        if isinstance(m, dict) and m.get("role") in ("system", "developer"):
            c = m.get("content")
            parts.append(c if isinstance(c, str) else json.dumps(c))
    return "\n".join(parts)


def _real_omp_first_request(with_card: bool, monkeypatch, tmp_path) -> dict:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StandIn)
    server.requests = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    if with_card:
        _card(home)
    models = f"""providers:
  mc-openai:
    name: card probe
    baseUrl: http://127.0.0.1:{server.server_address[1]}/v1
    api: openai-completions
    apiKey: sk-noauth
    models:
      - id: {MODEL}
        name: {MODEL}
        contextWindow: 32768
        maxTokens: 1024
        input: [text]
"""
    for d in (home / ".omp" / "agent", home / ".omp" / "profiles" / "card-probe" / "agent"):
        d.mkdir(parents=True)
        (d / "models.yml").write_text(models, encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    for k, v in {"HOME": str(home), "OMP_HOME": str(home / ".omp"),
                 "OMP_PROFILE": "card-probe", "OMP_GUARD_HOOK": "0"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("MC_SEAL_PROFILE", raising=False)
    client = acp_client.ACPClient(cwd=str(work))  # the default command, as the daemons use it
    try:
        client.initialize()
        sid = client.new_session(str(work))
        client.set_config_option(sid, "model", f"mc-openai/{MODEL}")
        client.prompt(sid, "hello", timeout=60)
    finally:
        client.close()
        server.shutdown()
        server.server_close()
    assert server.requests, "omp never asked the model"
    return server.requests[0]


@pytest.mark.skipif(shutil.which("omp") is None, reason="no omp binary installed")
def test_real_omp_puts_the_card_into_the_system_message(monkeypatch, tmp_path):
    system = _system_text(_real_omp_first_request(True, monkeypatch, tmp_path))
    assert CANARY in system, system[-600:]
    # appended: omp's own prompt is still there, the card comes after it
    assert system.index(CANARY) > len(system) // 2, "card is not appended after omp's prompt"


@pytest.mark.skipif(shutil.which("omp") is None, reason="no omp binary installed")
def test_real_omp_without_a_card_gets_none(monkeypatch, tmp_path):
    system = _system_text(_real_omp_first_request(False, monkeypatch, tmp_path))
    assert system, "no system message at all"
    assert CANARY not in system
