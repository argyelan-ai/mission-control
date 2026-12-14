"""ADR-114 S1r — the sealed omp pins and their read-back.

``docker/mc-sealed/omp/harness_check.py`` sets every pin of ``pins.json``
with ``omp config set`` and reads each back with ``omp config get``. Here a
stand-in ``omp`` keeps its config in a file; the real binary was measured by
hand (S1r: guard down → about 32 s to an error with the pins, more than
150 s without).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OMP_DIR = REPO / "docker" / "mc-sealed" / "omp"
CHECK = OMP_DIR / "harness_check.py"

FAKE_OMP = r'''#!/usr/bin/env python3
import json, os, sys
store = os.environ["FAKE_OMP_STORE"]
mode = os.environ.get("FAKE_OMP_MODE", "ok")
cfg = json.load(open(store)) if os.path.exists(store) else {}
_, verb, key, *rest = sys.argv[1:] + [""] * 3
if sys.argv[1] != "config":
    sys.exit(2)
if verb == "set":
    if mode != "ignore_set":
        cfg[key] = rest[0]
    json.dump(cfg, open(store, "w"))
    print(f"Set {key}")
elif verb == "get":
    print(cfg.get(key, "default"))
'''


def _run(tmp_path, mode="ok", pins=None):
    fake = tmp_path / "omp"
    fake.write_text(FAKE_OMP)
    fake.chmod(0o755)
    env = {**os.environ, "MC_OMP_BINARY": str(fake), "FAKE_OMP_STORE": str(tmp_path / "cfg.json"),
           "FAKE_OMP_MODE": mode}
    if pins is not None:
        pins_file = tmp_path / "pins.json"
        pins_file.write_text(json.dumps(pins))
        env["MC_OMP_PINS_FILE"] = str(pins_file)
    p = subprocess.run([sys.executable, str(CHECK)], capture_output=True, text=True, env=env, timeout=60)
    return p.returncode, json.loads(p.stdout.strip().splitlines()[-1]), tmp_path / "cfg.json"


def test_pins_are_the_reviewed_ones():
    doc = json.loads((OMP_DIR / "pins.json").read_text())
    assert doc["omp_version"] == "18.14.2"
    assert doc["pins"] == {
        "tools.xdev": "false",  # S1: MCP calls must not travel as xd:// file I/O
        "mcp.startupTimeoutMs": "15000",  # S1: 250 ms default is too short for mc-mcp
        "retry.enabled": "false",  # S1r: guard down must not hang the place for minutes
    }


def test_every_pin_is_set_and_read_back(tmp_path):
    rc, out, store = _run(tmp_path)
    assert rc == 0 and out["omp_harness_check"] == "ok"
    assert json.loads(store.read_text()) == json.loads((OMP_DIR / "pins.json").read_text())["pins"]


def test_a_pin_that_does_not_hold_fails_the_check(tmp_path):
    rc, out, _ = _run(tmp_path, mode="ignore_set")
    assert rc == 1
    assert out["detail"] == "readback_mismatch"
    assert set(out["keys"]) == {"tools.xdev", "mcp.startupTimeoutMs", "retry.enabled"}


def test_unusable_pins_fail_closed(tmp_path):
    rc, out, _ = _run(tmp_path, pins={"pins": {}})
    assert rc == 2 and out["detail"] == "pins_unusable"


def test_missing_omp_fails_closed(tmp_path):
    env = {**os.environ, "MC_OMP_BINARY": str(tmp_path / "no-such-omp")}
    p = subprocess.run([sys.executable, str(CHECK)], capture_output=True, text=True, env=env, timeout=60)
    assert p.returncode == 2
    assert json.loads(p.stdout)["detail"] == "omp_unusable"

