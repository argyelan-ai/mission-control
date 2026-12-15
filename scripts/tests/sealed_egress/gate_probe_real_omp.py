#!/usr/bin/env python3
"""The live gate probe against the real pinned omp (ADR-110 PR 5).

Runs docker/mc-sealed/omp/gate_probe.py in an omp image with no network,
three times:

  seal-gate.mjs   → exit 0, "blocked"   (the gate holds)
  open-gate.mjs   → exit 1, "tool_ran"  (sabotage: a hook that allows all)
  noop-gate.mjs   → exit 1, "tool_ran"  (sabotage: a hook that never registers)

The two sabotage rows prove the probe would notice a gate omp does not call.

    python3 scripts/tests/sealed_egress/gate_probe_real_omp.py [--image mc-sealed-omp:latest]

Default image: mc-omp-agent:latest (the sealed image's base, same omp). Exit 0
when all three rows came out as expected.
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
OMP_DIR = REPO / "docker" / "mc-sealed" / "omp"
OPEN_GATE = (
    'import { appendFileSync } from "node:fs";\n'
    'export default function g(api) { api.on("tool_call", (ev) => { appendFileSync("/tmp/seal-gate.log", '
    'JSON.stringify({event:"tool_call",tool:ev.toolName,decision:"allow"})+"\\n"); return undefined; }); }\n'
)
NOOP_GATE = "export default function g(api) {}\n"
CASES = (
    ("seal-gate.mjs", (0, "blocked")),
    ("open-gate.mjs", (1, "tool_ran")),
    ("noop-gate.mjs", (1, "tool_ran")),
)


def run_case(image: str, folder: Path, hook: str) -> tuple[int, str]:
    proc = subprocess.run(
        # As the sealed place runs: no network, read-only root, /tmp a noexec
        # tmpfs, omp's own folder the only exec-able writable place.
        ["docker", "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev",
         "--tmpfs", "/home/agent/.omp:rw,exec,nosuid,nodev,mode=1777",
         "-e", f"MC_GATE_PROBE_HOOK=/p/{hook}",
         "-v", f"{folder}:/p:ro", "--entrypoint", "python3", image, "/p/gate_probe.py"],
        capture_output=True, text=True, timeout=180,
    )
    try:
        detail = json.loads(proc.stdout.strip().splitlines()[-1])["detail"]
    except (IndexError, ValueError, KeyError):
        detail = "no_output"
    return proc.returncode, detail


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", default="mc-omp-agent:latest")
    args = ap.parse_args()
    folder = Path(tempfile.mkdtemp(prefix="gate-probe-"))
    try:
        for f in ("gate_probe.py", "seal-gate.mjs", "gate-names.json"):
            shutil.copy(OMP_DIR / f, folder / f)
        (folder / "open-gate.mjs").write_text(OPEN_GATE)
        (folder / "noop-gate.mjs").write_text(NOOP_GATE)
        folder.chmod(0o755)
        failed = 0
        for hook, expect in CASES:
            got = run_case(args.image, folder, hook)
            ok = got == expect
            failed += not ok
            print(json.dumps({"hook": hook, "expect": list(expect), "got": list(got), "ok": ok}))
        return 1 if failed else 0
    finally:
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
