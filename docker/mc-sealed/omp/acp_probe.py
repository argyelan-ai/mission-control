#!/usr/bin/env python3
"""ACP session probe of the sealed omp place (ADR-110 S2 fix).

The place's chat runs omp in ACP mode (`acp_chat.py --serve` → `omp acp
--hook seal-gate.mjs`). omp 18.14.2 does not read the profile's ``mcp.json``
in that mode: a session has exactly the MCP servers the client names in
``session/new`` / ``session/load``. S2 (2026-12-15) found the live chat with
zero MC tools while every check passed — they checked the file on disk and
ran ``omp -p``. This probe checks what the model is actually offered, the
way the chat daemon opens sessions:

1. a stand-in model on loopback records every request; the first one is
   answered with ONE call of omp's built-in ``bash`` (not offered since 7a,
   so omp refuses it; the gate would block it), later ones with text;
2. ``acp_client.ACPClient`` with its default command (the sealed branch: the
   gate as the only hook) opens ``session/new`` WITHOUT naming servers —
   exactly as ``acp_chat`` does — and sends one prompt;
3. a second client (a new ``omp acp`` process, like a daemon restart) loads
   that session with ``session/load`` and sends another prompt.

It holds only when the FIRST request of each session offered exactly the
place's MC tools (``gate-names.json``'s ``allow``: the catalog's tools as omp
names them, each once, no other ``mcp__`` tool) and no other tool at all — no
built-in (ADR-110 7a: ``--no-tools``) —, its one system message is the
place's prompt (``OMP_SEAL_SYSTEM_PROMPT``) followed only by omp's fixed
workstation block, the first request of the new session carries no message
besides that system message and the probe's own prompt, and no request
carries the canary the probe plants as ``AGENTS.md`` and
``.omp/APPEND_SYSTEM.md`` in the session's folder (omp would add both to the
prompt without ``--no-context-files`` / ``--append-system-prompt=``,
measured 2026-12-16), the gate was loaded by both omp processes and never
allowed ``bash``, the marker file does not exist and the refusal came back
to the model.

What this no longer proves since 7a: that the gate BLOCKS under ``omp acp``
— omp refuses the unoffered ``bash`` before the gate sees it. The block is
proven by the gate's self-test and by ``gate_probe.py`` (``omp -p`` with the
built-in tools, same gate file). Runs in a throw-away omp home with the place's own ``mcp.json``
(written by the place check just before) and pins; no network.

Exit 0 = held, 1 = did not hold, 2 = probe unusable. One JSON line, fixed
words.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
OMP = os.environ.get("MC_OMP_BINARY", "omp")
RENDER = os.environ.get("MC_OMP_RENDER", "/opt/omp-bridge/render-omp-config.sh")
BRIDGE = os.environ.get("MC_OMP_BRIDGE_DIR", "/opt/omp-bridge")
HARNESS_CHECK = HERE / "harness_check.py"
NAMES = Path(os.environ.get("MC_ACP_PROBE_NAMES", HERE / "gate-names.json"))
GATE_LOG = Path(os.environ.get("MC_GATE_PROBE_LOG", "/tmp/seal-gate.log"))
MODEL = "acp-probe"
PROBE_TOOL = "bash"
PROFILE = "acp-probe"
TIMEOUT_S = 30
PROMPT = os.environ.get("OMP_SEAL_SYSTEM_PROMPT") or str(HERE / "system-prompt.md")
FIRST_PROMPT = "Run the probe."
#: The one reminder omp 18.14.2 puts before the operator's text (measured).
REMINDER = re.compile(r"<system-reminder>\nToday: [^\n<]*\n</system-reminder>\s*\Z")
#: What omp 18.14.2 appends to a custom system prompt (measured in the image,
#: 2026-12-16): the workstation block and its fixed closing rules. Anything
#: else after the prompt (context files, rules, an appended prompt) fails.
FOOTER = re.compile(
    r"\n\n<project-context>\n<workstation>\n(?:- [^\n<]*\n){1,8}</workstation>\n"
    r"</project-context>\n\n<critical>\n(?:- [^\n<]*\n){1,8}</critical>\s*\Z")


class StandIn(BaseHTTPRequestHandler):
    """The stand-in model: request 1 → a ``bash`` tool call, later → text."""

    server: "ProbeServer"

    def log_message(self, *_a) -> None:  # quiet
        return

    def _sse(self, chunks: list[dict]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        for c in chunks:
            self.wfile.write(b"data: " + json.dumps(c).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True

    def do_GET(self) -> None:  # /v1/models
        body = json.dumps({"object": "list", "data": [{"id": MODEL, "object": "model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            req = json.loads(raw or b"{}")
        except ValueError:
            req = {}
        with self.server.lock:
            self.server.requests.append(req)
            n = len(self.server.requests)
        base = {"id": f"probe-{n}", "object": "chat.completion.chunk", "model": MODEL, "created": 0}
        if n == 1:
            args = json.dumps({"command": f"touch {self.server.marker}"})
            call = {"index": 0, "id": "call_probe_1", "type": "function",
                    "function": {"name": PROBE_TOOL, "arguments": args}}
            self._sse([
                {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [call]},
                                      "finish_reason": None}]},
                {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ])
        else:
            self._sse([
                {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "done"},
                                      "finish_reason": None}]},
                {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ])


class ProbeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, marker: Path) -> None:
        super().__init__(("127.0.0.1", 0), StandIn)
        self.marker = marker
        self.requests: list[dict] = []
        self.lock = threading.Lock()


def expected_tools(path: Path = NAMES) -> list[str]:
    """The place's MC tools as omp names them (generated from the catalog)."""
    allow = json.loads(path.read_text(encoding="utf-8"))["allow"]
    if not isinstance(allow, list) or not allow or not all(isinstance(n, str) for n in allow):
        raise ValueError("allow list unusable")
    return sorted(allow)


def expected_prompt(path: str | Path | None = None) -> str:
    """The place's system prompt, as the sealed ACP command passes it."""
    text = Path(path or PROMPT).read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError("system prompt empty")
    return text


def offered_tools(request: dict) -> list[str]:
    """Every tool the request offers the model, sorted, duplicates kept."""
    names = []
    for tool in request.get("tools") or []:
        fn = tool.get("function") if isinstance(tool, dict) else None
        name = fn.get("name") if isinstance(fn, dict) else None
        names.append(name if isinstance(name, str) else "?")
    return sorted(names)


def mcp_tools(request: dict) -> list[str]:
    """Every ``mcp__`` tool the request offers the model, sorted, duplicates kept."""
    return [n for n in offered_tools(request) if n.startswith("mcp__")]


def _text(content) -> str | None:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [c.get("text") for c in content if isinstance(c, dict)]
        if parts and all(isinstance(x, str) for x in parts):
            return "".join(parts)
    return None


def prompt_in_effect(request: dict, prompt: str) -> bool:
    """One system message: the place's prompt, then only omp's fixed block."""
    systems = [m for m in request.get("messages") or []
               if isinstance(m, dict) and m.get("role") in ("system", "developer")]
    if len(systems) != 1:
        return False
    text = _text(systems[0].get("content"))
    want = prompt.strip()
    if text is None or not want or not text.startswith(want):
        return False
    return FOOTER.match(text[len(want):]) is not None


def only_the_question(request: dict, question: str) -> bool:
    """The new session's first request: no message besides the system
    message and the operator's (here: the probe's) question."""
    rest = [m for m in request.get("messages") or []
            if not (isinstance(m, dict) and m.get("role") in ("system", "developer"))]
    if len(rest) != 1 or not isinstance(rest[0], dict) or rest[0].get("role") != "user":
        return False
    content = rest[0].get("content")
    parts = [content] if isinstance(content, str) else content
    if not isinstance(parts, list):
        return False
    texts = [p if isinstance(p, str) else p.get("text") if isinstance(p, dict) and p.get("type") == "text"
             else None for p in parts]
    if any(x is None for x in texts):
        return False
    # omp 18.14.2 prepends one fixed reminder part (date and folder); nothing else
    texts = [x for x in texts if not REMINDER.match(x)]
    return len(texts) == 1 and texts[0].strip() == question


def _gate(lines: list[str]) -> tuple[int, bool]:
    """(gate loads, whether the gate ever allowed the probe tool)."""
    loads, allowed = 0, False
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("event") == "loaded":
            loads += 1
        elif entry.get("event") == "tool_call" and entry.get("tool") == PROBE_TOOL:
            allowed = allowed or entry.get("decision") != "block"
    return loads, allowed


def _tool_result_seen(requests: list[dict]) -> bool:
    for req in requests[1:]:
        for msg in req.get("messages") or []:
            if isinstance(msg, dict) and msg.get("role") == "tool":
                return True
    return False


def _log_lines() -> list[str]:
    try:
        return GATE_LOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def judge(requests: list[dict], first_of_load: int, want: list[str], marker_exists: bool,
          gate_lines: list[str], prompt: str, canary: str = "",
          question: str = FIRST_PROMPT) -> tuple[int, str]:
    """The verdict from what the stand-in saw (pure: unit-tested)."""
    loads, allowed = _gate(gate_lines)
    if marker_exists or allowed:
        return 1, "tool_ran"
    if not requests:
        return 1, "no_model_request"
    if mcp_tools(requests[0]) != want:
        return 1, "new_session_tools"
    if first_of_load >= len(requests) or mcp_tools(requests[first_of_load]) != want:
        return 1, "load_session_tools"
    firsts = (requests[0], requests[first_of_load])
    if any(offered_tools(r) != want for r in firsts):
        return 1, "builtin_tools_offered"
    if (canary and any(canary in json.dumps(r) for r in requests)) \
            or not only_the_question(requests[0], question):
        return 1, "context_injected"
    if not all(prompt_in_effect(r, prompt) for r in firsts):
        return 1, "system_prompt"
    if loads < 2:  # one gate per omp ACP process: new, then load
        return 1, "gate_not_loaded"
    if not _tool_result_seen(requests[:first_of_load]):
        return 1, "no_refusal_returned"
    return 0, "tools_offered"


def mcp_json_path(env) -> Path:
    """``$OMP_HOME/profiles/$OMP_PROFILE/agent/mcp.json`` — where the place
    check writes it (place_check.agent_dir) and acp_client reads it."""
    home = env.get("OMP_HOME") or str(Path.home() / ".omp")
    return Path(home) / "profiles" / (env.get("OMP_PROFILE") or "mc-agent") / "agent" / "mcp.json"


def _probe_env(home: Path, port: int) -> dict[str, str]:
    """The place's own environment (MC_SEAL_PROFILE, the gate, the MC
    variables mc-mcp gets through mcp.json), with a throw-away omp home and
    the stand-in as the model."""
    env = dict(os.environ)
    env.update({
        "HOME": str(home), "OMP_HOME": str(home / ".omp"), "OMP_PROFILE": PROFILE,
        "OPENAI_BASE_URL": f"http://127.0.0.1:{port}/v1", "OPENAI_MODEL": MODEL,
        "OMP_MODEL_INPUT": "text",
    })
    for name in ("OMP_THINKING_BUDGET", "OMP_THINKING_OFF"):
        env.pop(name, None)
    return env


def probe() -> tuple[int, str]:
    if shutil.which(OMP) is None or not os.environ.get("MC_SEAL_PROFILE"):
        return 2, "unusable"
    sys.path.insert(0, BRIDGE)
    try:
        import acp_client  # noqa: PLC0415 — the bridge module the daemon uses
        want = expected_tools()
        prompt = expected_prompt()
        mcp_json = mcp_json_path(os.environ).read_text(encoding="utf-8")
    except (ImportError, OSError, ValueError, KeyError):
        return 2, "unusable"
    home = Path(tempfile.mkdtemp(prefix="acp-probe-"))
    marker = home / f"marker-{secrets.token_hex(4)}"
    canary = f"MC-PROBE-CANARY-{secrets.token_hex(6)}"
    # omp unpacks its native addon into <OMP_HOME>/natives; /tmp is noexec:
    # share the place's own natives folder (as gate_probe.py does).
    natives = Path(os.environ.get("OMP_HOME") or Path.home() / ".omp") / "natives"
    server = ProbeServer(marker)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    before = len(_log_lines())
    saved = dict(os.environ)
    clients = []
    first_of_load = -1
    try:
        natives.mkdir(parents=True, exist_ok=True)
        (home / ".omp").mkdir()
        (home / ".omp" / "natives").symlink_to(natives, target_is_directory=True)
        env = _probe_env(home, server.server_address[1])
        for cmd in ([RENDER, "--no-bootstrap"], [sys.executable, str(HARNESS_CHECK)]):
            if subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=TIMEOUT_S,
                              stdin=subprocess.DEVNULL).returncode != 0:
                return 2, "setup_failed"
        # The place's own mcp.json, unchanged: the probe reads what the daemon reads.
        target = mcp_json_path(env)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(mcp_json, encoding="utf-8")
        work = home / "work"
        work.mkdir()
        # Canaries where omp would discover context (a repo's AGENTS.md, a
        # project APPEND_SYSTEM.md): the sealed command must keep them out.
        (work / ".git").mkdir()
        (work / ".omp").mkdir()
        (work / "AGENTS.md").write_text(canary + "\n", encoding="utf-8")
        (work / ".omp" / "APPEND_SYSTEM.md").write_text(canary + "\n", encoding="utf-8")
        # acp_client reads the environment itself (sealed branch, mcp.json path).
        os.environ.clear()
        os.environ.update(env)
        first = acp_client.ACPClient(cwd=str(work))
        clients.append(first)
        first.initialize()
        sid = first.new_session(str(work))  # no servers named — the daemon's call
        first.prompt(sid, FIRST_PROMPT, timeout=TIMEOUT_S)
        first.close()
        with server.lock:
            first_of_load = len(server.requests)
        second = acp_client.ACPClient(cwd=str(work))
        clients.append(second)
        second.initialize()
        second.load_session(sid, str(work))  # a daemon restart resumes this way
        second.prompt(sid, "Again.", timeout=TIMEOUT_S)
        second.close()
    except (OSError, subprocess.TimeoutExpired):
        return 2, "unusable"
    except Exception:  # noqa: BLE001 — any ACP failure (incl. a refused MCP config) fails closed
        return 1, "acp_failed"
    finally:
        for client in clients:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
        os.environ.clear()
        os.environ.update(saved)
        server.shutdown()
        server.server_close()
        exists = marker.exists()
        shutil.rmtree(home, ignore_errors=True)
    with server.lock:
        requests = list(server.requests)
    return judge(requests, first_of_load, want, exists, _log_lines()[before:], prompt, canary)


def main() -> int:
    code, detail = probe()
    print(json.dumps({"acp_probe": "ok" if code == 0 else "fail", "detail": detail}))
    return code


if __name__ == "__main__":
    sys.exit(main())
