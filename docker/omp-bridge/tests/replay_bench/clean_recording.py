#!/usr/bin/env python3
"""Make a recording of the daemon (`.mc/wire/*.ndjson`) fit for the repo.

    python3 tests/replay_bench/clean_recording.py OUT.ndjson IN.ndjson [IN2.ndjson ...]

Several inputs = the same chat across daemon processes. Ids become
`<uuid-1>`, folders `<cwd>` / `<home>`, addresses `<host>`; what a
harness says about its installation (commands, models, login) is left out,
the bench does not read it. Read the result line by line all the same.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_DROP = {"availableCommands": [], "configOptions": [], "authMethods": []}
_FOLDERS = ((re.compile(r"/workspace(/[A-Za-z0-9_.-]+)?"), "<cwd>"),
            (re.compile(r"/(tmp/rig/)?home(/agent)?"), "<home>"),
            (re.compile(r"https?://[^\s\"']+|\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?"), "<host>"))


def clean(value: Any, ids: dict[str, str]) -> Any:
    if isinstance(value, dict):
        return {k: _DROP[k] if k in _DROP else clean(v, ids) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v, ids) for v in value]
    if isinstance(value, str):
        value = _UUID.sub(lambda m: ids.setdefault(m.group(0), f"<uuid-{len(ids) + 1}>"), value)
        for pattern, name in _FOLDERS:
            value = pattern.sub(name, value)
    return value


def main(argv: list[str]) -> int:
    out, *sources = argv
    ids: dict[str, str] = {}
    with open(out, "w", encoding="utf-8") as fh:
        for source in sources:
            for raw in Path(source).read_text(encoding="utf-8").splitlines():
                fh.write(json.dumps(clean(json.loads(raw), ids), ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
