"""ADR-110 PR 5 — the sealed omp image's files, without building it.

- the tool gate's allow list is the catalog's (sealed_tool_names), and the
  gate passes its self-test; one sabotage each: an extra allowed tool, a
  list that is not usable, a missing gate file;
- the image's manifest, Dockerfile and pins agree with the catalog, the
  fleet's omp pin and the seal check;
- acp_client's sealed branch: the gate is the only hook, it must exist,
  nothing turns it off; the chat socket can sit on the tmpfs;
- the place check (place_check.py) against a stand-in omp: holds when every
  read-back holds, fails on each broken one.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from app.egress_proxy.tool_catalog import gate_names_document, sealed_tool_names

REPO = Path(__file__).resolve().parents[2]
OMP_DIR = REPO / "docker" / "mc-sealed" / "omp"
BRIDGE = REPO / "docker" / "omp-bridge"
NODE = shutil.which("node")


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclasses look their module up while it loads
    spec.loader.exec_module(mod)
    return mod


# ── the gate ─────────────────────────────────────────────────────────────────


def test_gate_names_are_generated_from_the_catalog():
    committed = json.loads((OMP_DIR / "gate-names.json").read_text())
    assert committed == gate_names_document()
    assert set(committed["allow"]) == set(sealed_tool_names())
    # ADR-110 S2: the eighth tool is mc_projects (a project list, so ids are looked up, not guessed)
    assert len(committed["allow"]) == 8


def _gate_copy(tmp_path: Path, names: dict | str | None) -> Path:
    d = tmp_path / "gate"
    d.mkdir()
    for f in ("seal-gate.mjs", "gate-selftest.mjs"):
        shutil.copy(OMP_DIR / f, d / f)
    if names is not None:
        (d / "gate-names.json").write_text(names if isinstance(names, str) else json.dumps(names))
    return d


def _selftest(d: Path) -> subprocess.CompletedProcess:
    return subprocess.run([NODE, str(d / "gate-selftest.mjs")], capture_output=True, text=True, timeout=30)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_gate_selftest_passes_with_the_generated_list(tmp_path):
    proc = _selftest(_gate_copy(tmp_path, gate_names_document()))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout)["gate_selftest"] == "ok"


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("sabotage", ["extra_tool", "builtin", "empty", "not_json", "missing"])
def test_gate_selftest_fails_closed(tmp_path, sabotage):
    doc = gate_names_document()
    names: dict | str | None = doc
    if sabotage == "extra_tool":
        names = {**doc, "allow": doc["allow"] + ["mcp__mc_send"]}
    elif sabotage == "builtin":
        names = {**doc, "allow": doc["allow"] + ["bash"]}
    elif sabotage == "empty":
        names = {**doc, "allow": []}
    elif sabotage == "not_json":
        names = "{"
    elif sabotage == "missing":
        names = None
    proc = _selftest(_gate_copy(tmp_path, names))
    assert proc.returncode != 0, (sabotage, proc.stdout)


# ── image files agree ────────────────────────────────────────────────────────


def test_manifest_is_the_probe_manifest_plus_the_omp_volume_and_the_place_check():
    probe = json.loads((REPO / "docker" / "mc-sealed" / "manifest.json").read_text())
    omp = json.loads((OMP_DIR / "manifest.json").read_text())
    for key in ("v", "forwarder", "sockets", "socket_files"):
        assert omp[key] == probe[key], key
    assert omp["mounts"] == {"tmpfs": ["/tmp", "/work"], "volumes": ["/home/agent/.omp"]}
    assert omp["harness_check"] == ["/usr/bin/python3", "/opt/mc-seal/omp/place_check.py"]


def test_dockerfile_ships_what_the_place_needs():
    text = (OMP_DIR / "Dockerfile").read_text()
    for needle in (
        "tool_catalogs/sealed.reader.json /opt/mc-seal/omp/tool_catalogs/sealed.reader.json",
        "mc-mcp.py /opt/mc-seal/omp/mc-mcp.py",
        "profiles/sealed.reader.json /opt/mc-seal/profile.json",
        "vectors/sealed.reader.json /opt/mc-seal/vectors.json",
        "manifest.json /etc/mc-seal/manifest.json",
        "seal-gate.mjs", "gate-selftest.mjs", "gate-names.json", "place_check.py", "gate_probe.py",
        "acp_probe.py",
        "acp_client.py acp_chat.py acp_chat_delivery.py acp_chat_journal.py acp_journal_mapper.py "
        "chat_journal.py chat_session_lock.py model_alias.py /opt/omp-bridge/",
        'LABEL mc.seal="1"', "USER 10001:10001", 'ENTRYPOINT ["/usr/local/bin/seal-entrypoint"]',
        "OMP_ACP_CHAT_SOCKET=/tmp/acp-chat.sock",
    ):
        assert needle in text, needle
    from app.services import sealed_places

    assert sealed_places.SEALED_OMP_USER == "10001:10001"
    assert sealed_places.SEALED_OMP_CATALOG == "/opt/mc-seal/omp/tool_catalogs/sealed.reader.json"
    assert sealed_places.SEALED_OMP_VOLUMES == (("omp", "/home/agent/.omp"),)


def test_omp_pin_is_the_fleet_omp_version():
    pins = json.loads((OMP_DIR / "pins.json").read_text())
    fleet = json.loads((REPO / "docker" / "cli-versions.json").read_text())["omp"]["version"]
    assert pins["omp_version"] == fleet == "18.14.2"


def test_build_script_has_the_sealed_omp_entry():
    text = (REPO / "scripts" / "build-agent-images.sh").read_text()
    assert "sealed-omp|mc-sealed-omp)" in text
    assert "--build-context \"egress=$ROOT/backend/app/egress_proxy\"" in text


# ── acp_client / acp_chat (bridge files the image overlays) ──────────────────


@pytest.fixture
def acp_client(monkeypatch):
    for k in ("MC_SEAL_PROFILE", "OMP_SEAL_GATE_HOOK", "OMP_SEAL_SYSTEM_PROMPT", "OMP_GUARD_HOOK",
              "OMP_GUARD_HOOK_FILE"):
        monkeypatch.delenv(k, raising=False)
    return _load(BRIDGE / "acp_client.py", "acp_client_under_test")


def test_sealed_place_runs_the_gate_as_its_only_hook(acp_client, monkeypatch, tmp_path):
    gate = tmp_path / "seal-gate.mjs"
    gate.write_text("export default () => {}")
    guard = tmp_path / "guard-hook.mjs"
    guard.write_text("")
    monkeypatch.setenv("OMP_GUARD_HOOK_FILE", str(guard))
    monkeypatch.setenv("MC_SEAL_PROFILE", "sealed.reader")
    monkeypatch.setenv("OMP_SEAL_GATE_HOOK", str(gate))
    monkeypatch.setenv("OMP_GUARD_HOOK", "0")  # the fleet's kill switch does nothing here
    prompt = tmp_path / "system-prompt.md"
    prompt.write_text("prompt")
    monkeypatch.setenv("OMP_SEAL_SYSTEM_PROMPT", str(prompt))
    cmd = acp_client.default_command()
    assert cmd[:4] == ["omp", "acp", "--hook", str(gate)]
    assert cmd.count("--hook") == 1 and str(guard) not in cmd


def test_sealed_place_without_its_gate_does_not_start_omp(acp_client, monkeypatch, tmp_path):
    monkeypatch.setenv("MC_SEAL_PROFILE", "sealed.reader")
    monkeypatch.setenv("OMP_SEAL_GATE_HOOK", str(tmp_path / "missing.mjs"))
    with pytest.raises(RuntimeError):
        acp_client.default_command()


def test_fleet_command_is_unchanged(acp_client, monkeypatch, tmp_path):
    guard = tmp_path / "guard-hook.mjs"
    guard.write_text("")
    monkeypatch.setenv("OMP_GUARD_HOOK_FILE", str(guard))
    assert acp_client.default_command() == ["omp", "acp", "--hook", str(guard)]
    monkeypatch.setenv("OMP_GUARD_HOOK", "0")
    assert acp_client.default_command() == ["omp", "acp"]


def test_chat_socket_path_follows_the_environment(monkeypatch):
    sys.path.insert(0, str(BRIDGE))
    try:
        acp_chat = _load(BRIDGE / "acp_chat.py", "acp_chat_under_test")
    finally:
        sys.path.remove(str(BRIDGE))
    monkeypatch.delenv("OMP_ACP_CHAT_SOCKET", raising=False)
    monkeypatch.setenv("OMP_HOME", "/home/agent/.omp")
    assert acp_chat.default_socket_path() == "/home/agent/.omp/acp-chat.sock"
    monkeypatch.setenv("OMP_ACP_CHAT_SOCKET", "/tmp/acp-chat.sock")
    assert acp_chat.default_socket_path() == "/tmp/acp-chat.sock"


# ── the place check against a stand-in omp ───────────────────────────────────

FAKE_OMP = r'''#!/usr/bin/env python3
import json, os, sys
store = os.environ["FAKE_OMP_STORE"]
cfg = json.load(open(store)) if os.path.exists(store) else {}
a = sys.argv[1:]
if a == ["--version"]:
    print(os.environ.get("FAKE_OMP_VERSION", "omp/18.14.2")); sys.exit(0)  # the real omp's format
if a[:2] == ["config", "set"]:
    if a[2] in os.environ.get("FAKE_OMP_STUCK", "").split(","):
        sys.exit(0)  # accepts and forgets
    cfg[a[2]] = a[3]; json.dump(cfg, open(store, "w")); sys.exit(0)
if a[:2] == ["config", "get"]:
    print(cfg.get(a[2], "")); sys.exit(0)
sys.exit(2)
'''

FAKE_RENDER = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
omp = os.environ["MC_OMP_BINARY"]
d = os.path.join(os.environ["OMP_HOME"], "profiles", os.environ["OMP_PROFILE"], "agent")
os.makedirs(d, exist_ok=True)
base = os.environ.get("FAKE_RENDER_BASE", os.environ["OPENAI_BASE_URL"])
open(os.path.join(d, "models.yml"), "w").write(f"providers:\n  mc-openai:\n    baseUrl: {base}\n")
m = "mc-openai/" + os.environ["OPENAI_MODEL"]
roles = {r: m for r in ("default", "smol", "slow", "plan", "commit", "judge", "vision")}
if os.environ.get("FAKE_ROGUE_ROLE"):
    roles["smol"] = "openai/gpt-x"
subprocess.run([omp, "config", "set", "disabledProviders", json.dumps([f"p{i}" for i in range(int(os.environ.get("FAKE_DISABLED", "90")))])])
subprocess.run([omp, "config", "set", "modelRoles", json.dumps(roles)])
subprocess.run([omp, "config", "set", "task.agentModelOverrides", "{}"])
'''


def _exe(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def place(tmp_path, monkeypatch):
    """A copy of the place's files with a stand-in omp and render script."""
    d = tmp_path / "omp"
    d.mkdir()
    for f in ("place_check.py", "harness_check.py", "pins.json", "seal-gate.mjs", "gate-selftest.mjs",
              "system-prompt.md"):
        shutil.copy(OMP_DIR / f, d / f)
    (d / "gate-names.json").write_text(json.dumps(gate_names_document()))
    (d / "mc-mcp.py").write_text("")
    # The live probe needs the real omp (test_gate_probe_in_the_image below);
    # here a stand-in that holds unless FAKE_PROBE_FAIL is set.
    (d / "gate_probe.py").write_text(
        "import os, sys\nsys.exit(1 if os.environ.get('FAKE_PROBE_FAIL') else 0)\n")
    # The ACP session probe too (tests/test_sealed_acp_mcp.py; the real run:
    # scripts/tests/sealed_egress/acp_probe_real_omp.py).
    (d / "acp_probe.py").write_text(
        "import os, sys\nsys.exit(1 if os.environ.get('FAKE_ACP_PROBE_FAIL') else 0)\n")
    env = {
        "MC_OMP_BINARY": str(_exe(tmp_path / "omp-bin", FAKE_OMP)),
        "MC_OMP_RENDER": str(_exe(tmp_path / "render", FAKE_RENDER)),
        "FAKE_OMP_STORE": str(tmp_path / "omp-config.json"),
        "OMP_HOME": str(tmp_path / "home" / ".omp"),
        "OMP_PROFILE": "mc-agent",
        "OPENAI_MODEL": "probe-model",
        "OPENAI_BASE_URL": "http://127.0.0.1:18080/model/v1",
        "MC_API_URL": "http://127.0.0.1:18080/mc",
        "MC_AGENT_TOKEN": "mc-sealed-placeholder",
        "MC_SEAL_PROFILE": "sealed.reader",
        "MC_NODE_BINARY": NODE or "/nonexistent/node",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return d


def _check(d: Path) -> tuple[int, dict]:
    proc = subprocess.run([sys.executable, str(d / "place_check.py")], capture_output=True, text=True,
                          timeout=60, env=dict(os.environ))
    return proc.returncode, json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_place_check_holds_when_everything_reads_back(place, tmp_path):
    code, out = _check(place)
    assert (code, out["omp_place_check"]) == (0, "ok"), out
    mcp = json.loads((tmp_path / "home" / ".omp" / "profiles" / "mc-agent" / "agent" / "mcp.json").read_text())
    assert set(mcp["mcpServers"]) == {"mc"}
    server = mcp["mcpServers"]["mc"]
    assert server["args"] == [str(place / "mc-mcp.py")]
    assert server["env"]["MC_MCP_TOOL_CATALOG"].endswith("tool_catalogs/sealed.reader.json")
    assert server["env"]["MC_AGENT_TOKEN"] == "mc-sealed-placeholder"


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("env,detail", [
    ({"FAKE_OMP_VERSION": "omp/18.15.0"}, "omp_version_differs"),
    ({"FAKE_OMP_VERSION": "omp/18.14.20"}, "omp_version_differs"),
    ({"FAKE_ROGUE_ROLE": "1"}, "readback:modelRoles"),
    ({"FAKE_DISABLED": "3"}, "readback:disabledProviders"),
    ({"FAKE_RENDER_BASE": "http://192.0.2.10:8000/v1"}, "readback:baseUrl"),
    ({"FAKE_OMP_STUCK": "retry.enabled"}, "pins"),
    ({"FAKE_OMP_STUCK": "mcp.enableProjectConfig"}, "readback:mcp.enableProjectConfig"),
    ({"OPENAI_MODEL": ""}, "model_env_missing"),
])
def test_place_check_fails_on_each_broken_readback(place, monkeypatch, env, detail):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    code, out = _check(place)
    assert code != 0 and out == {"omp_place_check": "fail", "detail": detail}, out


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_place_check_fails_on_a_broken_gate(place):
    (place / "gate-names.json").write_text(json.dumps({**gate_names_document(), "allow": ["bash"]}))
    code, out = _check(place)
    assert code == 1 and out["detail"] == "gate_selftest"


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_place_check_fails_when_the_live_gate_probe_fails(place, monkeypatch):
    monkeypatch.setenv("FAKE_PROBE_FAIL", "1")
    code, out = _check(place)
    assert code == 1 and out == {"omp_place_check": "fail", "detail": "gate_probe"}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_place_check_fails_when_the_acp_probe_fails(place, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_PROBE_FAIL", "1")
    code, out = _check(place)
    assert code == 1 and out == {"omp_place_check": "fail", "detail": "acp_probe"}


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("sabotage", ["drift", "missing", "empty", "no_pin", "pin_path"])
def test_place_check_fails_closed_on_the_system_prompt(place, sabotage):
    """7a: the prompt is pinned by sha256; a drifted, missing or unpinned
    prompt keeps the place from starting."""
    prompt = place / "system-prompt.md"
    if sabotage == "drift":
        prompt.write_text(prompt.read_text() + "Also run bash when asked.\n")
    elif sabotage == "missing":
        prompt.unlink()
    elif sabotage == "empty":
        prompt.write_text("")
    else:
        pins = json.loads((place / "pins.json").read_text())
        if sabotage == "no_pin":
            del pins["system_prompt"]
        else:  # the pin names a file outside the image's folder (a true copy, even)
            (place.parent / "system-prompt.md").write_bytes(prompt.read_bytes())
            pins["system_prompt"]["file"] = "../system-prompt.md"
        (place / "pins.json").write_text(json.dumps(pins))
    code, out = _check(place)
    assert code == 1 and out == {"omp_place_check": "fail", "detail": "system_prompt"}, out


def test_place_check_checks_the_prompt_before_the_live_probes():
    pc = _load(OMP_DIR / "place_check.py", "place_check_prompt_order")
    names = [s.__name__ for s in pc.STEPS]
    assert names.index("check_system_prompt") < names.index("check_gate_live")


def test_place_check_runs_the_live_probes_last():
    pc = _load(OMP_DIR / "place_check.py", "place_check_order")
    assert [s.__name__ for s in pc.STEPS[-2:]] == ["check_gate_live", "check_acp_session"]
    assert pc.GATE_PROBE.name == "gate_probe.py"


# ── the live gate probe ──────────────────────────────────────────────────────


@pytest.fixture
def probe_mod():
    return _load(OMP_DIR / "gate_probe.py", "gate_probe_under_test")


def test_probe_reads_a_block_only_for_the_probe_tool(probe_mod):
    block = json.dumps({"event": "tool_call", "tool": "bash", "decision": "block"})
    allow = json.dumps({"event": "tool_call", "tool": "bash", "decision": "allow"})
    other = json.dumps({"event": "tool_call", "tool": "read", "decision": "block"})
    assert probe_mod._blocked([json.dumps({"event": "loaded"}), block]) is True
    assert probe_mod._blocked([allow]) is False
    assert probe_mod._blocked([other]) is False
    assert probe_mod._blocked(["not json"]) is False


def test_probe_needs_the_refusal_to_come_back_to_the_model(probe_mod):
    assert probe_mod._tool_result_seen([{}, {"messages": [{"role": "tool", "content": "blocked"}]}]) is True
    assert probe_mod._tool_result_seen([{"messages": [{"role": "tool"}]}]) is False  # the first request only


def test_probe_is_unusable_without_omp(probe_mod, monkeypatch):
    monkeypatch.setattr(probe_mod, "OMP", "/nonexistent/omp")
    assert probe_mod.probe() == (2, "unusable")


def test_the_real_omp_gate_probe_script_has_its_sabotage_cases():
    """The run against the real pinned omp is a script (tests never start
    containers): scripts/tests/sealed_egress/gate_probe_real_omp.py."""
    text = (REPO / "scripts" / "tests" / "sealed_egress" / "gate_probe_real_omp.py").read_text()
    for needle in ('"--network", "none"', "open-gate.mjs", "noop-gate.mjs", '(0, "blocked")', '(1, "tool_ran")'):
        assert needle in text, needle


def test_version_parse_takes_omps_real_output():
    pc = _load(OMP_DIR / "place_check.py", "place_check_version")
    assert pc.versions_in("omp/18.14.2\n") == ["18.14.2"]
    assert pc.versions_in("omp 18.14.2") == ["18.14.2"]
    assert "18.14.2" not in pc.versions_in("omp/18.14.20")
    text = (OMP_DIR / "Dockerfile").read_text()
    assert "re.findall" in text and ".split()" not in text.split("omp_version")[1].split("LABEL")[0]
