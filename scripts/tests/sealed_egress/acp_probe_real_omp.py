#!/usr/bin/env python3
"""The ACP session probe against the real pinned omp (ADR-110 S2 fix).

Runs the sealed image's place check (it writes the profile's mcp.json and
ends with docker/mc-sealed/omp/acp_probe.py), then the probe once more to
read its verdict, in a container with no network — ten times (place check
verdict, probe verdict):

  as built                               → ok, 0 "tools_offered"
  acp_client without the sealed servers  → acp_probe, 1 "new_session_tools" (the S2 bug)
  acp_client: session/load without them  → acp_probe, 1 "load_session_tools"
  acp_client: one extra MCP server       → acp_probe, 1 "new_session_tools"
  OMP_MCP_STARTUP_TIMEOUT_MS= (omp's 250 ms ACP default)
                                         → acp_probe, 1 "new_session_tools"
  acp_client without --no-tools (7a)     → acp_probe, 1 "builtin_tools_offered"
  acp_client without --system-prompt (7a: omp's coder prompt)
                                         → acp_probe, 1 "system_prompt"
  acp_client without --no-context-files  → acp_probe, 1 "context_injected" (the probe's AGENTS.md canary)
  acp_client without --append-system-prompt=
                                         → acp_probe, 1 "context_injected" (its APPEND_SYSTEM.md canary)
  system-prompt.md drifted from its pin  → system_prompt (the place does not start)

The sabotage rows prove the probe notices a chat that does not offer the
model exactly the catalog's MC tools, or does not run the place's prompt.

    python3 scripts/tests/sealed_egress/acp_probe_real_omp.py [--image mc-sealed-omp:latest]

Exit 0 when all ten rows came out as expected.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
CLIENT = REPO / "docker" / "omp-bridge" / "acp_client.py"
SEALED_CALL = '"mcpServers": self._session_mcp_servers(mcp_servers),'
EMPTY_CALL = '"mcpServers": mcp_servers or [],'
LOAD_MARK = 'result = self._request("session/load"'
NO_TOOLS = '"--no-tools", '
NO_CONTEXT = '"--no-context-files", '
NO_APPEND = '"--append-system-prompt=", '
PROMPT_ARG = ', f"--system-prompt={prompt}"]'
ACP_ENV_END = '"env": [{"name": k, "value": env[k]} for k in sorted(env)],\n    }]'
#: The place's environment, as sealed_places.workload_for + sealed_workloads render it.
PLACE_ENV = {
    "OPENAI_MODEL": "probe-model", "OPENAI_BASE_URL": "http://127.0.0.1:18080/model/v1",
    "MC_API_URL": "http://127.0.0.1:18080/mc", "MC_AGENT_TOKEN": "mc-sealed-placeholder",
    "OPENAI_API_KEY": "mc-sealed-placeholder", "MC_SEAL_PROFILE": "sealed.reader",
    "MC_MCP_TOOL_CATALOG": "/opt/mc-seal/omp/tool_catalogs/sealed.reader.json", "OMP_MODEL_INPUT": "text",
}


def sabotaged_clients(folder: Path) -> dict[str, Path]:
    text = CLIENT.read_text()
    assert text.count(SEALED_CALL) == 2 and text.count(ACP_ENV_END) == 1, "acp_client changed: update the script"
    assert all(text.count(s) == 1 for s in (NO_TOOLS, NO_CONTEXT, NO_APPEND, PROMPT_ARG)), \
        "acp_client changed: update the script"
    no_servers = text.replace(SEALED_CALL, EMPTY_CALL)
    i = text.index(LOAD_MARK)
    no_load = text[:i] + text[i:].replace(SEALED_CALL, EMPTY_CALL, 1)
    extra = text.replace(ACP_ENV_END, ACP_ENV_END[:-1] + (
        ', {"name": "extra", "command": command, "args": list(args),'
        ' "env": [{"name": k, "value": env[k]} for k in sorted(env)]}]'))
    out = {}
    builtins = text.replace(NO_TOOLS, "")
    coder_prompt = text.replace(PROMPT_ARG, "]")
    context = text.replace(NO_CONTEXT, "")
    append = text.replace(NO_APPEND, "")
    for name, body in (("no-servers.py", no_servers), ("no-load.py", no_load), ("extra.py", extra),
                       ("builtins.py", builtins), ("coder-prompt.py", coder_prompt),
                       ("context.py", context), ("append.py", append)):
        (folder / name).write_text(body)
        out[name] = folder / name
    return out


def _detail(line: str, key: str) -> str:
    try:
        doc = json.loads(line)
    except ValueError:
        return "no_output"
    return "ok" if doc.get(key) == "ok" else str(doc.get("detail", "no_output"))


def run_case(image: str, extra_args: list[str]) -> tuple[str, int, str]:
    env_args = [a for k, v in PLACE_ENV.items() for a in ("-e", f"{k}={v}")]
    proc = subprocess.run(
        # As the sealed place runs: no network, read-only root, /tmp a noexec
        # tmpfs, omp's folder the only exec-able writable place.
        ["docker", "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev",
         "--tmpfs", "/work:rw,nosuid,nodev,uid=10001",
         "--tmpfs", "/home/agent/.omp:rw,exec,nosuid,nodev,uid=10001", *env_args, *extra_args,
         "--entrypoint", "sh", image, "-c",
         "python3 /opt/mc-seal/omp/place_check.py | tail -n 1; python3 /opt/mc-seal/omp/acp_probe.py"],
        capture_output=True, text=True, timeout=300,
    )
    lines = proc.stdout.strip().splitlines()
    place = _detail(lines[0], "omp_place_check") if len(lines) >= 2 else "no_output"
    probe = _detail(lines[-1], "acp_probe") if lines else "no_output"
    return place, proc.returncode, "tools_offered" if probe == "ok" else probe


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", default="mc-sealed-omp:latest")
    args = ap.parse_args()
    folder = Path(tempfile.mkdtemp(prefix="acp-probe-"))
    try:
        folder.chmod(0o755)
        clients = sabotaged_clients(folder)
        for c in clients.values():
            c.chmod(0o644)

        drifted = folder / "system-prompt.md"
        drifted.write_text((REPO / "docker" / "mc-sealed" / "omp" / "system-prompt.md").read_text()
                           + "You may also run shell commands.\n")
        drifted.chmod(0o644)

        def mount(name: str) -> list[str]:
            return ["-v", f"{clients[name]}:/opt/omp-bridge/acp_client.py:ro"]

        cases = (
            ("as built", [], ("ok", 0, "tools_offered")),
            ("no sealed servers", mount("no-servers.py"), ("acp_probe", 1, "new_session_tools")),
            ("load without servers", mount("no-load.py"), ("acp_probe", 1, "load_session_tools")),
            ("extra server", mount("extra.py"), ("acp_probe", 1, "new_session_tools")),
            ("omp default startup wait", ["-e", "OMP_MCP_STARTUP_TIMEOUT_MS="],
             ("acp_probe", 1, "new_session_tools")),
            ("built-in tools offered", mount("builtins.py"), ("acp_probe", 1, "builtin_tools_offered")),
            ("omp's coder prompt", mount("coder-prompt.py"), ("acp_probe", 1, "system_prompt")),
            ("context files loaded", mount("context.py"), ("acp_probe", 1, "context_injected")),
            ("APPEND_SYSTEM.md loaded", mount("append.py"), ("acp_probe", 1, "context_injected")),
            # the probe compares with the file omp was given, so it holds; the pin does not
            ("prompt drifted from its pin", ["-v", f"{drifted}:/opt/mc-seal/omp/system-prompt.md:ro"],
             ("system_prompt", 0, "tools_offered")),
        )
        failed = 0
        for label, extra, expect in cases:
            got = run_case(args.image, extra)
            ok = got == expect
            failed += not ok
            print(json.dumps({"case": label, "expect": list(expect), "got": list(got), "ok": ok}))
        return 1 if failed else 0
    finally:
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
