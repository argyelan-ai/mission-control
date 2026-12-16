#!/usr/bin/env python3
"""The harness check of the sealed omp place (ADR-110 PR 5; ADR-114 §8 a 8).

The image's manifest names this script as its ``harness_check``: the seal
check runs it after the network checks and before the harness; any exit
other than 0 keeps the harness from starting (seal check exit 17). In order:

1. **omp version** — ``omp --version`` names ``pins.json``'s ``omp_version``
   (the pins and the read-backs were measured on that version only);
2. **model settings from the rendered environment** — no bootstrap:
   ``render-omp-config.sh --no-bootstrap`` writes models.yml from
   ``OPENAI_MODEL`` / ``OPENAI_BASE_URL`` / ``OMP_*`` that the compose file
   carries (the base URL is the loopback forwarder);
3. **one MCP server** — the profile's ``mcp.json`` lists only ``mc``
   (``mc-mcp.py`` next to this file, with the catalog beside it) and
   project MCP configs are off;
4. **pins** — ``harness_check.py`` (``tools.xdev``, ``mcp.startupTimeoutMs``,
   ``retry.enabled``), each set and read back;
5. **provider lock read-back** — every model role names the bound model,
   omp's built-in providers are disabled, no per-subagent model override,
   models.yml points at the forwarder;
6. **the tool gate's self-test** (``gate-selftest.mjs``) through the real
   handler;
6a. **the system prompt** (ADR-110 7a) — the file the sealed ACP command
   passes to omp (``OMP_SEAL_SYSTEM_PROMPT``, ``system-prompt.md`` next to
   this file) is non-empty and its sha256 is ``pins.json``'s
   ``system_prompt.sha256``: a drifted, missing or unpinned prompt keeps the
   place from starting;
7. **the live gate probe** (``gate_probe.py``): the real omp, a loopback
   stand-in model that asks for omp's built-in ``bash`` — the gate must block
   it, or the place does not start. The self-test proves the decision; this
   proves omp calls the gate at all;
8. **the ACP session probe** (``acp_probe.py``): the real ``omp acp`` opened
   the way the chat daemon opens it (``acp_client``, sealed branch,
   ``session/new`` then ``session/load`` in a new process) against the
   stand-in model — the model must be offered exactly the catalog's MC tools
   (``gate-names.json``) and no built-in tool, the system message must be the
   place's prompt, and a ``bash`` call must not run. Step 3 only proves
   the file; omp's ACP mode does not read it (S2, 2026-12-15), so this is the
   check that the real chat has its tools.

Prints one JSON line with fixed words (no value that is not a setting name);
exit 0 = all held, 1 = something did not hold, 2 = unusable (no omp, no
pins, no model in the environment).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PINS_FILE = Path(os.environ.get("MC_OMP_PINS_FILE", HERE / "pins.json"))
OMP = os.environ.get("MC_OMP_BINARY", "omp")
RENDER = os.environ.get("MC_OMP_RENDER", "/opt/omp-bridge/render-omp-config.sh")
NODE = os.environ.get("MC_NODE_BINARY", "node")
MC_MCP = HERE / "mc-mcp.py"
CATALOG = HERE / "tool_catalogs"
GATE_SELFTEST = HERE / "gate-selftest.mjs"
GATE_PROBE = HERE / "gate_probe.py"
ACP_PROBE = HERE / "acp_probe.py"
#: The place's own system prompt (ADR-110 7a): the same path acp_client's
#: sealed branch passes to `omp acp --system-prompt=` (OMP_SEAL_SYSTEM_PROMPT,
#: set by the image), else pins.json's `system_prompt.file` next to this file.
SYSTEM_PROMPT_ENV = "OMP_SEAL_SYSTEM_PROMPT"
#: The probe runs omp once against a loopback stand-in (about 2 s).
PROBE_TIMEOUT_S = 40
#: Two omp ACP processes, two prompts, mc-mcp started twice (about 5 s).
ACP_PROBE_TIMEOUT_S = 90
HARNESS_CHECK = HERE / "harness_check.py"
TIMEOUT_S = 30
#: omp's built-in providers render-omp-config.sh disables (its list has more
#: than 80 entries for omp 18.14.2); fewer means the list did not land.
MIN_DISABLED_PROVIDERS = 80
PROVIDER = "mc-openai"


class CheckFailed(Exception):
    def __init__(self, code: int, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S,
                          stdin=subprocess.DEVNULL)


def _get(key: str) -> str:
    proc = _run([OMP, "config", "get", key])
    if proc.returncode != 0:
        raise CheckFailed(1, f"readback_failed:{key}")
    return proc.stdout.strip()


def agent_dir() -> Path:
    home = os.environ.get("OMP_HOME") or str(Path.home() / ".omp")
    profile = os.environ.get("OMP_PROFILE") or "mc-agent"
    return Path(home) / "profiles" / profile / "agent"


def mcp_config() -> dict:
    """The one MCP server of a sealed place. Its environment repeats only
    what the container already carries (placeholder token, loopback URL)."""
    env = {k: os.environ[k] for k in ("MC_API_URL", "MC_AGENT_TOKEN", "MC_SEAL_PROFILE")
           if k in os.environ}
    env["MC_MCP_TOOL_CATALOG"] = str(CATALOG / f"{os.environ.get('MC_SEAL_PROFILE', '')}.json")
    return {"mcpServers": {"mc": {"command": "python3", "args": [str(MC_MCP)], "env": env}}}


def versions_in(text: str) -> list[str]:
    """Every ``x.y.z`` in ``omp --version``'s output (it prints
    ``omp/18.14.2``: a whitespace split would never find the pin)."""
    return re.findall(r"(?<![0-9.])[0-9]+\.[0-9]+\.[0-9]+(?![0-9.])", text)


def check_version() -> None:
    try:
        pin = json.loads(PINS_FILE.read_text(encoding="utf-8"))["omp_version"]
    except (OSError, ValueError, KeyError, TypeError):
        raise CheckFailed(2, "pins_unusable") from None
    proc = _run([OMP, "--version"])
    if proc.returncode != 0 or pin not in versions_in(proc.stdout + proc.stderr):
        raise CheckFailed(1, "omp_version_differs")


def render_model_settings() -> None:
    for name in ("OPENAI_MODEL", "OPENAI_BASE_URL"):
        if not os.environ.get(name):
            raise CheckFailed(2, "model_env_missing")
    if _run([RENDER, "--no-bootstrap"]).returncode != 0:
        raise CheckFailed(1, "render_failed")


def write_mcp_config() -> None:
    if _run([OMP, "config", "set", "mcp.enableProjectConfig", "false"]).returncode != 0:
        raise CheckFailed(1, "mcp_project_config")
    target = agent_dir() / "mcp.json"
    old = os.umask(0o077)
    try:
        target.write_text(json.dumps(mcp_config()), encoding="utf-8")
    finally:
        os.umask(old)


def check_pins() -> None:
    proc = _run([sys.executable, str(HARNESS_CHECK)])
    if proc.returncode != 0:
        raise CheckFailed(1, "pins")


def check_provider_lock() -> None:
    model = os.environ["OPENAI_MODEL"]
    want = f"{PROVIDER}/{model}"
    if _get("mcp.enableProjectConfig") != "false":
        raise CheckFailed(1, "readback:mcp.enableProjectConfig")
    if json.loads(_get("task.agentModelOverrides") or "null") != {}:
        raise CheckFailed(1, "readback:task.agentModelOverrides")
    disabled = json.loads(_get("disabledProviders") or "null")
    if not isinstance(disabled, list) or len(disabled) < MIN_DISABLED_PROVIDERS or PROVIDER in disabled:
        raise CheckFailed(1, "readback:disabledProviders")
    roles = json.loads(_get("modelRoles") or "null")
    if not isinstance(roles, dict) or not roles or set(roles.values()) != {want}:
        raise CheckFailed(1, "readback:modelRoles")
    try:
        models = (agent_dir() / "models.yml").read_text(encoding="utf-8")
    except OSError:
        raise CheckFailed(1, "readback:models.yml") from None
    if f"baseUrl: {os.environ['OPENAI_BASE_URL']}" not in models:
        raise CheckFailed(1, "readback:baseUrl")
    mcp = json.loads((agent_dir() / "mcp.json").read_text(encoding="utf-8"))
    if set(mcp.get("mcpServers", {})) != {"mc"}:
        raise CheckFailed(1, "readback:mcp.json")


def check_gate() -> None:
    if _run([NODE, str(GATE_SELFTEST)]).returncode != 0:
        raise CheckFailed(1, "gate_selftest")


def check_system_prompt() -> None:
    try:
        pin = json.loads(PINS_FILE.read_text(encoding="utf-8"))["system_prompt"]
        want, name = pin["sha256"], pin["file"]
        if not isinstance(name, str) or not name or "/" in name:
            raise ValueError("pinned prompt file is a plain name")
        data = Path(os.environ.get(SYSTEM_PROMPT_ENV) or HERE / name).read_bytes()
    except (OSError, ValueError, KeyError, TypeError):
        raise CheckFailed(1, "system_prompt") from None
    if (not isinstance(want, str) or not data.strip()
            or hashlib.sha256(data).hexdigest() != want):
        raise CheckFailed(1, "system_prompt")


def check_gate_live() -> None:
    try:
        proc = subprocess.run([sys.executable, str(GATE_PROBE)], capture_output=True, text=True,
                              timeout=PROBE_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise CheckFailed(1, "gate_probe") from None
    if proc.returncode != 0:
        raise CheckFailed(1, "gate_probe")


def check_acp_session() -> None:
    try:
        proc = subprocess.run([sys.executable, str(ACP_PROBE)], capture_output=True, text=True,
                              timeout=ACP_PROBE_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise CheckFailed(1, "acp_probe") from None
    if proc.returncode != 0:
        raise CheckFailed(1, "acp_probe")


STEPS = (check_version, render_model_settings, write_mcp_config, check_pins,
         check_provider_lock, check_gate, check_system_prompt, check_gate_live, check_acp_session)


def main() -> int:
    try:
        for step in STEPS:
            step()
    except CheckFailed as exc:
        print(json.dumps({"omp_place_check": "fail", "detail": exc.detail}))
        return exc.code
    except (OSError, ValueError, subprocess.TimeoutExpired):
        print(json.dumps({"omp_place_check": "fail", "detail": "unusable"}))
        return 2
    print(json.dumps({"omp_place_check": "ok", "steps": [s.__name__ for s in STEPS]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
