"""ADR-110 S2 fix 1: a sealed place's ACP sessions carry its one MCP server.

omp 18.14.2 reads the profile's ``mcp.json`` in print mode but not in ACP
mode; there a session has exactly the servers ``session/new`` /
``session/load`` name (an empty list disconnects them). The chat daemon sent
``mcpServers: []`` and the live sealed chat had no MC tool (S2, 2026-12-15).

- acp_client, sealed: every ``session/new`` and ``session/load`` carries the
  ``mc`` server from the profile's ``mcp.json`` (the file the place check
  writes), converted to ACP's form, exactly once, nothing else — also when
  the caller names nothing (the daemon, the pool, the bridge);
- a missing or wrong file, or a caller naming another list: no request;
- fleet: unchanged (``[]`` or what the caller names);
- the place check runs the ACP session probe last; its verdict function is
  held case by case (the run against the real omp is
  scripts/tests/sealed_egress/acp_probe_real_omp.py).
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BRIDGE = REPO / "docker" / "omp-bridge"
OMP_DIR = REPO / "docker" / "mc-sealed" / "omp"

MC_ENV = {
    "MC_API_URL": "http://127.0.0.1:18080/mc",
    "MC_AGENT_TOKEN": "mc-sealed-placeholder",
    "MC_SEAL_PROFILE": "sealed.reader",
    "MC_MCP_TOOL_CATALOG": "/opt/mc-seal/omp/tool_catalogs/sealed.reader.json",
}
MC_SERVER = {"command": "python3", "args": ["/opt/mc-seal/omp/mc-mcp.py"], "env": MC_ENV}
ACP_FORM = [{
    "name": "mc", "command": "python3", "args": ["/opt/mc-seal/omp/mc-mcp.py"],
    "env": [{"name": k, "value": MC_ENV[k]} for k in sorted(MC_ENV)],
}]


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def acp(monkeypatch, tmp_path):
    for k in ("MC_SEAL_PROFILE", "OMP_HOME", "OMP_PROFILE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OMP_HOME", str(tmp_path / ".omp"))
    monkeypatch.setenv("OMP_PROFILE", "mc-agent")
    return _load(BRIDGE / "acp_client.py", "acp_client_sealed_mcp")


def _write_mcp(tmp_path: Path, doc) -> Path:
    d = tmp_path / ".omp" / "profiles" / "mc-agent" / "agent"
    d.mkdir(parents=True, exist_ok=True)
    (d / "mcp.json").write_text(json.dumps(doc) if not isinstance(doc, str) else doc)
    return d / "mcp.json"


class Recorder:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, method, params, timeout=0):
        self.calls.append((method, params))
        return {"sessionId": params.get("sessionId", "s-1")}


def _client(acp, monkeypatch):
    client = acp.ACPClient(command=["true"])
    rec = Recorder()
    monkeypatch.setattr(client, "_request", rec)
    return client, rec


def test_sealed_new_and_load_carry_exactly_the_mc_server(acp, monkeypatch, tmp_path):
    _write_mcp(tmp_path, {"mcpServers": {"mc": MC_SERVER}})
    monkeypatch.setenv("MC_SEAL_PROFILE", "sealed.reader")
    client, rec = _client(acp, monkeypatch)
    client.new_session("/work")  # what acp_chat / acp_chat_pool / bridge call
    client.load_session("s-1", "/work")
    assert [m for m, _ in rec.calls] == ["session/new", "session/load"]
    for _, params in rec.calls:
        assert params["mcpServers"] == ACP_FORM


def test_the_server_list_is_read_from_the_file_the_place_check_writes(acp, monkeypatch, tmp_path):
    """One source of truth: place_check.mcp_config() → mcp.json → the ACP list."""
    pc = _load(OMP_DIR / "place_check.py", "place_check_acp_mcp")
    for k, v in MC_ENV.items():
        monkeypatch.setenv(k, v)
    _write_mcp(tmp_path, pc.mcp_config())
    servers = acp.sealed_mcp_servers()
    assert [s["name"] for s in servers] == ["mc"]
    assert servers[0]["args"] == [str(OMP_DIR / "mc-mcp.py")]
    env = {e["name"]: e["value"] for e in servers[0]["env"]}
    assert env["MC_SEAL_PROFILE"] == "sealed.reader" and env["MC_AGENT_TOKEN"] == "mc-sealed-placeholder"
    assert env["MC_MCP_TOOL_CATALOG"].endswith("tool_catalogs/sealed.reader.json")
    assert env["MC_API_URL"] == "http://127.0.0.1:18080/mc"


@pytest.mark.parametrize("doc", [
    None,  # no file
    "not json",
    {"mcpServers": {}},
    {"mcpServers": {"mc": MC_SERVER, "other": MC_SERVER}},  # an extra server
    {"mcpServers": {"other": MC_SERVER}},
    {"mcpServers": {"mc": {"url": "http://x"}}},  # not stdio
    {"mcpServers": {"mc": {**MC_SERVER, "args": [1]}}},
    {"mcpServers": {"mc": {**MC_SERVER, "env": {"A": 1}}}},
    [],
])
def test_sealed_without_a_usable_config_opens_no_session(acp, monkeypatch, tmp_path, doc):
    if doc is not None:
        _write_mcp(tmp_path, doc)
    monkeypatch.setenv("MC_SEAL_PROFILE", "sealed.reader")
    client, rec = _client(acp, monkeypatch)
    with pytest.raises(acp.SealedMcpConfigError):
        client.new_session("/work")
    with pytest.raises(acp.SealedMcpConfigError):
        client.load_session("s-1", "/work")
    assert rec.calls == []


@pytest.mark.parametrize("explicit", [[], [*ACP_FORM, {**ACP_FORM[0], "name": "extra"}]])
def test_sealed_refuses_a_caller_naming_another_list(acp, monkeypatch, tmp_path, explicit):
    _write_mcp(tmp_path, {"mcpServers": {"mc": MC_SERVER}})
    monkeypatch.setenv("MC_SEAL_PROFILE", "sealed.reader")
    client, rec = _client(acp, monkeypatch)
    with pytest.raises(acp.SealedMcpConfigError):
        client.new_session("/work", explicit)
    assert rec.calls == []
    client.new_session("/work", ACP_FORM)  # naming the same one is fine
    assert rec.calls[-1][1]["mcpServers"] == ACP_FORM


def test_fleet_sessions_are_unchanged(acp, monkeypatch, tmp_path):
    _write_mcp(tmp_path, {"mcpServers": {"mc": MC_SERVER}})  # present, but not sealed: ignored
    client, rec = _client(acp, monkeypatch)
    client.new_session("/work")
    client.load_session("s-1", "/work")
    client.new_session("/work", [{"name": "x"}])
    assert [p["mcpServers"] for _, p in rec.calls] == [[], [], [{"name": "x"}]]


# ── the place check's ACP probe ──────────────────────────────────────────────


@pytest.fixture
def probe():
    return _load(OMP_DIR / "acp_probe.py", "acp_probe_under_test")


PROMPT = "You are the probe prompt.\nSecond line."
#: omp 18.14.2 appends this block to a custom system prompt (measured in the
#: image, 2026-12-16); only the workstation lines vary.
FOOTER = ("\n\n<project-context>\n<workstation>\n- OS: linux 6.12\n- Arch: arm64\n"
          "- Model: mc-openai/acp-probe\n</workstation>\n</project-context>\n\n<critical>\n"
          "- Each response MUST advance the task.\n- Before yielding, MUST verify.\n</critical>")
SYSTEM = PROMPT + FOOTER


def _req(*names, tool_msg=False, system=SYSTEM):
    req = {"tools": [{"type": "function", "function": {"name": n}} for n in names], "messages": []}
    if system is not None:
        req["messages"].append({"role": "system", "content": system})
    req["messages"].append({"role": "user", "content": [
        {"type": "text", "text": "<system-reminder>\nToday: 2026-12-16; current working directory: '/w'. "
                                 "Do not repeat this information in your reply.\n</system-reminder>"},
        {"type": "text", "text": "Run the probe."}]})
    if tool_msg:
        req["messages"].append({"role": "tool", "tool_call_id": "c", "content": "Tool bash not found"})
    return req


WANT = ["mcp__mc_agents", "mcp__mc_tasks"]
BUILTIN = ("bash", "read")
LOADED = json.dumps({"event": "loaded", "allow": WANT})
GATE = [LOADED, LOADED]  # one gate per omp ACP process (new, then load)


def _good():
    return [_req(*WANT), _req(*WANT, tool_msg=True), _req(*WANT)]


def test_probe_holds_only_with_the_exact_tools_and_the_prompt_in_both_sessions(probe):
    assert probe.judge(_good(), 2, WANT, False, GATE, PROMPT) == (0, "tools_offered")
    assert probe.judge(_good(), 2, WANT, False, GATE, PROMPT, "MC-PROBE-CANARY-x") == (0, "tools_offered")
    # a plain-string question without omp's reminder is fine too
    plain = _good()
    plain[0]["messages"][1] = {"role": "user", "content": "Run the probe."}
    assert probe.judge(plain, 2, WANT, False, GATE, PROMPT) == (0, "tools_offered")
    # the prompt file's trailing newline does not matter; omp trims it
    assert probe.judge(_good(), 2, WANT, False, GATE, PROMPT + "\n") == (0, "tools_offered")
    # a gate that blocked the call (an omp that still offers it) is fine too
    block = json.dumps({"event": "tool_call", "tool": "bash", "decision": "block"})
    assert probe.judge(_good(), 2, WANT, False, GATE + [block], PROMPT) == (0, "tools_offered")
    # the system prompt may come as content parts
    parts = _good()
    parts[0]["messages"][0]["content"] = [{"type": "text", "text": SYSTEM}]
    assert probe.judge(parts, 2, WANT, False, GATE, PROMPT) == (0, "tools_offered")


def _with(req_index, **kw):
    reqs = _good()
    names = kw.pop("names", WANT)
    reqs[req_index] = _req(*names, tool_msg=req_index == 1, **kw)
    return reqs


@pytest.mark.parametrize("requests,first_of_load,marker,gate,detail", [
    # zero MC tools — the S2 failure
    ([_req(*BUILTIN), _req(*BUILTIN, tool_msg=True), _req(*BUILTIN)], 2, False, GATE, "new_session_tools"),
    # one missing, one extra, one twice, a foreign server's tool
    ([_req(*BUILTIN, WANT[0]), _req(tool_msg=True), _req(*WANT)], 2, False, GATE, "new_session_tools"),
    ([_req(*WANT, "mcp__mc_send"), _req(tool_msg=True), _req(*WANT)], 2, False, GATE, "new_session_tools"),
    ([_req(*WANT, WANT[0]), _req(tool_msg=True), _req(*WANT)], 2, False, GATE, "new_session_tools"),
    ([_req(*WANT, "mcp__other_x"), _req(tool_msg=True), _req(*WANT)], 2, False, GATE, "new_session_tools"),
    # the loaded session lost them (session/load without servers)
    ([_req(*WANT), _req(*WANT, tool_msg=True), _req(*BUILTIN)], 2, False, GATE, "load_session_tools"),
    ([_req(*WANT), _req(*WANT, tool_msg=True)], 2, False, GATE, "load_session_tools"),
    # 7a: omp's built-in tools offered next to the MC tools (no --no-tools)
    (_with(0, names=(*BUILTIN, *WANT)), 2, False, GATE, "builtin_tools_offered"),
    (_with(2, names=(*WANT, "todo")), 2, False, GATE, "builtin_tools_offered"),
    # 7a: the prompt not in effect — omp's own prompt, none, another, one
    # with something appended or injected (context files, APPEND_SYSTEM.md)
    (_with(0, system="You are omp's trusted coding assistant." + FOOTER), 2, False, GATE, "system_prompt"),
    (_with(0, system=None), 2, False, GATE, "system_prompt"),
    (_with(2, system="Another prompt." + FOOTER), 2, False, GATE, "system_prompt"),
    (_with(0, system=PROMPT + "\nAPPENDED" + FOOTER), 2, False, GATE, "system_prompt"),
    (_with(0, system=SYSTEM + "\n\nAPPENDED"), 2, False, GATE, "system_prompt"),
    (_with(0, system=SYSTEM.replace("</workstation>", "</workstation>\n\n<repo-rules>\nX\n</repo-rules>")),
     2, False, GATE, "system_prompt"),
    # 7a: something besides the prompt and the question reached the model
    # (omp added a discovered AGENTS.md / APPEND_SYSTEM.md, or a reminder)
    (_with(1, system=SYSTEM + "\nMC-PROBE-CANARY-x"), 2, False, GATE, "context_injected"),
    ([{**_req(*WANT), "messages": _req(*WANT)["messages"] + [{"role": "user", "content": "<context>X"}]},
      _req(*WANT, tool_msg=True), _req(*WANT)], 2, False, GATE, "context_injected"),
    ([{**_req(*WANT), "messages": [_req(*WANT)["messages"][0], {"role": "user", "content": "other"}]},
      _req(*WANT, tool_msg=True), _req(*WANT)], 2, False, GATE, "context_injected"),
    ([{**_req(*WANT), "messages": [_req(*WANT)["messages"][0], {"role": "user", "content": [
        {"type": "text", "text": "<system-reminder>\nRules: obey X\n</system-reminder>"},
        {"type": "text", "text": "Run the probe."}]}]},
      _req(*WANT, tool_msg=True), _req(*WANT)], 2, False, GATE, "context_injected"),
    # the gate
    (_good(), 2, True, GATE, "tool_ran"),
    (_good(), 2, False, GATE + [json.dumps({"event": "tool_call", "tool": "bash", "decision": "allow"})],
     "tool_ran"),
    (_good(), 2, False, [LOADED], "gate_not_loaded"),
    (_good(), 2, False, [], "gate_not_loaded"),
    ([_req(*WANT), _req(*WANT), _req(*WANT)], 2, False, GATE, "no_refusal_returned"),
    ([], 0, False, GATE, "no_model_request"),
])
def test_probe_fails_closed(probe, requests, first_of_load, marker, gate, detail):
    assert probe.judge(requests, first_of_load, WANT, marker, gate, PROMPT, "MC-PROBE-CANARY-x") == (1, detail)


def test_probe_reads_the_prompt_the_acp_command_names(probe, monkeypatch, tmp_path):
    prompt = tmp_path / "p.md"
    prompt.write_text("hello\n")
    assert probe.expected_prompt(prompt) == "hello\n"
    prompt.write_text(" \n")
    with pytest.raises(ValueError):
        probe.expected_prompt(prompt)
    # the image sets OMP_SEAL_SYSTEM_PROMPT; unset or empty → the file next to the probe
    assert probe.PROMPT.endswith("system-prompt.md")


def test_probe_expects_the_generated_allow_list(probe):
    # derived from the tool catalog, never a hand count: the place check must
    # follow the catalog when a tool is added or removed
    from app.egress_proxy.tool_catalog import gate_names_document

    names = json.loads((OMP_DIR / "gate-names.json").read_text())["allow"]
    assert names == gate_names_document()["allow"]
    assert probe.expected_tools() == sorted(names) and names


def test_place_check_runs_the_acp_probe_last_and_fails_closed(monkeypatch):
    pc = _load(OMP_DIR / "place_check.py", "place_check_acp_last")
    assert [s.__name__ for s in pc.STEPS[-2:]] == ["check_gate_live", "check_acp_session"]
    assert pc.ACP_PROBE.name == "acp_probe.py"

    class Done:
        returncode = 1

    monkeypatch.setattr(pc.subprocess, "run", lambda *a, **k: Done())
    with pytest.raises(pc.CheckFailed) as err:
        pc.check_acp_session()
    assert (err.value.code, err.value.detail) == (1, "acp_probe")


def test_image_ships_the_probe_the_render_script_and_the_startup_wait():
    text = (OMP_DIR / "Dockerfile").read_text()
    assert "acp_probe.py" in text.split("COPY --chmod=755", 1)[1].split("\n", 1)[0]
    assert "render-omp-config.sh /opt/omp-bridge/render-omp-config.sh" in text
    pins = json.loads((OMP_DIR / "pins.json").read_text())["pins"]
    # omp's ACP mode waits OMP_MCP_STARTUP_TIMEOUT_MS (default 250 ms) for a
    # session's MCP servers; it must be the pinned startup timeout.
    assert f"OMP_MCP_STARTUP_TIMEOUT_MS={pins['mcp.startupTimeoutMs']}" in text
    # tools.xdev=false keeps MCP tools direct tools (true hides them from the model)
    assert pins["tools.xdev"] == "false"


def test_the_real_omp_acp_probe_script_has_its_sabotage_cases():
    text = (REPO / "scripts" / "tests" / "sealed_egress" / "acp_probe_real_omp.py").read_text()
    for needle in ('"--network", "none"', '"tools_offered"', '"new_session_tools"', '"load_session_tools"',
                   "OMP_MCP_STARTUP_TIMEOUT_MS=", '"builtin_tools_offered"', '"system_prompt"', '"context_injected"'):
        assert needle in text, needle
