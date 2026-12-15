#!/usr/bin/env python3
"""Pin omp's sealed settings and read every one back (ADR-114 §8 a 8).

A sealed omp image names this script as its manifest's ``harness_check``:
the seal check runs it after the network checks and before the harness, and
any exit other than 0 keeps the harness from starting (exit code 17 of the
seal check). The pins are data (``pins.json`` next to this file):

- ``tools.xdev=false`` and ``mcp.startupTimeoutMs=15000`` (S1, ADR-114 §9);
- ``retry.enabled=false`` (S1r): with the guard down, omp 18.14.2 otherwise
  repeats the whole turn up to ``retry.maxRetries`` (10) times with growing
  waits, and the place shows nothing for minutes. Without the session retry
  a closed connection surfaces as an error after omp's own transport
  retries (6 HTTP attempts, one provider retry; no setting for those in
  18.14.2), measured about 32 s instead of more than 150 s.

Prints one JSON line; exit 0 = every pin read back, 1 = a pin did not hold,
2 = the pins file or the omp binary is unusable. Never prints a value that
is not a pin.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

PINS_FILE = Path(os.environ.get("MC_OMP_PINS_FILE", Path(__file__).resolve().parent / "pins.json"))
OMP = os.environ.get("MC_OMP_BINARY", "omp")
TIMEOUT_S = 20


def _omp(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([OMP, "config", *args], capture_output=True, text=True,
                          timeout=TIMEOUT_S, stdin=subprocess.DEVNULL)


def load_pins(path: Path = PINS_FILE) -> dict[str, str]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    pins = doc["pins"]
    if not isinstance(pins, dict) or not pins:
        raise ValueError("pins must be a non-empty object")
    for key, value in pins.items():
        if not isinstance(key, str) or not isinstance(value, str) or not key or " " in key:
            raise ValueError("pins are string settings")
    return pins


def main() -> int:
    try:
        pins = load_pins()
    except (OSError, ValueError, KeyError, TypeError):
        print(json.dumps({"omp_harness_check": "fail", "detail": "pins_unusable"}))
        return 2
    mismatched = []
    try:
        for key, value in pins.items():
            _omp("set", key, value)
        for key, value in pins.items():
            got = _omp("get", key)
            if got.returncode != 0 or got.stdout.strip() != value:
                mismatched.append(key)
    except (OSError, subprocess.TimeoutExpired):
        print(json.dumps({"omp_harness_check": "fail", "detail": "omp_unusable"}))
        return 2
    if mismatched:
        print(json.dumps({"omp_harness_check": "fail", "detail": "readback_mismatch", "keys": mismatched}))
        return 1
    print(json.dumps({"omp_harness_check": "ok", "pins": sorted(pins)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
