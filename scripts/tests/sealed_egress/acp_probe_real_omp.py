#!/usr/bin/env python3
"""The ACP session probe against the real pinned omp (ADR-110 S2 fix).

Runs the sealed image's place check (it writes the profile's mcp.json and
ends with docker/mc-sealed/omp/acp_probe.py), then the probe once more to
read its verdict, in a container with no network — five times:

  as built                               → 0 "tools_offered"
  acp_client without the sealed servers  → 1 "new_session_tools" (the S2 bug)
  acp_client: session/load without them  → 1 "load_session_tools"
  acp_client: one extra MCP server       → 1 "new_session_tools"
  OMP_MCP_STARTUP_TIMEOUT_MS= (omp's 250 ms ACP default)
                                         → 1 "new_session_tools"

The sabotage rows prove the probe notices a chat that does not offer the
model exactly the catalog's MC tools.

    python3 scripts/tests/sealed_egress/acp_probe_real_omp.py [--image mc-sealed-omp:latest]

Exit 0 when all five rows came out as expected.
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
    no_servers = text.replace(SEALED_CALL, EMPTY_CALL)
    i = text.index(LOAD_MARK)
    no_load = text[:i] + text[i:].replace(SEALED_CALL, EMPTY_CALL, 1)
    extra = text.replace(ACP_ENV_END, ACP_ENV_END[:-1] + (
        ', {"name": "extra", "command": command, "args": list(args),'
        ' "env": [{"name": k, "value": env[k]} for k in sorted(env)]}]'))
    out = {}
    for name, body in (("no-servers.py", no_servers), ("no-load.py", no_load), ("extra.py", extra)):
        (folder / name).write_text(body)
        out[name] = folder / name
    return out


def run_case(image: str, extra_args: list[str]) -> tuple[int, str]:
    env_args = [a for k, v in PLACE_ENV.items() for a in ("-e", f"{k}={v}")]
    proc = subprocess.run(
        # As the sealed place runs: no network, read-only root, /tmp a noexec
        # tmpfs, omp's folder the only exec-able writable place.
        ["docker", "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev",
         "--tmpfs", "/work:rw,nosuid,nodev,uid=10001",
         "--tmpfs", "/home/agent/.omp:rw,exec,nosuid,nodev,uid=10001", *env_args, *extra_args,
         "--entrypoint", "sh", image, "-c",
         "python3 /opt/mc-seal/omp/place_check.py >/dev/null; python3 /opt/mc-seal/omp/acp_probe.py"],
        capture_output=True, text=True, timeout=300,
    )
    try:
        detail = json.loads(proc.stdout.strip().splitlines()[-1])["detail"]
    except (IndexError, ValueError, KeyError):
        detail = "no_output"
    return proc.returncode, detail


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

        def mount(name: str) -> list[str]:
            return ["-v", f"{clients[name]}:/opt/omp-bridge/acp_client.py:ro"]

        cases = (
            ("as built", [], (0, "tools_offered")),
            ("no sealed servers", mount("no-servers.py"), (1, "new_session_tools")),
            ("load without servers", mount("no-load.py"), (1, "load_session_tools")),
            ("extra server", mount("extra.py"), (1, "new_session_tools")),
            ("omp default startup wait", ["-e", "OMP_MCP_STARTUP_TIMEOUT_MS="], (1, "new_session_tools")),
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
