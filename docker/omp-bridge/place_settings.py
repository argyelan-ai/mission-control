#!/usr/bin/env python3
"""place-settings — what a chat's place runs with, asked at every start
(ADR-121 §4, P6 step 4).

A place is started from off with ``docker start``, which keeps the
environment of the container as it was made. The chat's model and its
runtime's window change without a renewal (which would take the installed
programs), so the entrypoint asks MC at each start, through the guard with
the place's token (``GET …/agent/me/place/settings``), and the container's
environment is only the fallback.

The answer is data: a fixed list of names, each value checked (a model name
of safe characters, whole numbers in a range, one of two input lists), never sourced or evaluated.
One ``NAME=value`` line per value on stdout, which the entrypoint reads the
same way. MC does not answer in ``TIMEOUT_S`` (one deadline for the whole
question), or its answer is broken in any way: the values of the last start
(``--last``), else nothing (the environment stays). Never fails the start:
exit 0 always, what happened goes to stderr as one JSON line. Standard
library only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import urllib.request
from pathlib import Path

PATH = "/api/v1/chat-record/agent/me/place/settings"
TIMEOUT_S = 5.0
MAX_BODY = 4096
#: The one grammar of a model name, as ``chat_switch.MODEL_PATTERN`` has it
#: (a test compares both): what a switch takes, the place takes.
MODEL_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/@+\[\]-]{0,199}$"
_MODEL = re.compile(MODEL_PATTERN)
#: answer field -> (variable, smallest, largest); ``model`` is the name.
NUMBERS = {
    "contextWindow": ("OMP_CONTEXT_WINDOW", 1024, 10_000_000),
    "maxTokens": ("OMP_MAX_TOKENS", 1, 10_000_000),
    "thinkingBudget": ("OMP_THINKING_BUDGET", 0, 10_000_000),
}
#: What the model takes, in the two forms MC says it (``build_runtime_env``).
INPUTS = ("text", "text,image")


def checked(doc: object) -> dict[str, str]:
    """The values of an answer that pass; nothing else. A number that is
    ``null`` is not set for this runtime: an empty value, which the
    entrypoint unsets. A field that is missing or does not pass is left out
    (the environment's value stays)."""
    if not isinstance(doc, dict):
        return {}
    out: dict[str, str] = {}
    model = doc.get("model")
    if isinstance(model, str) and _MODEL.fullmatch(model):
        out["OPENAI_MODEL"] = model
    for field, (name, low, high) in NUMBERS.items():
        value = doc.get(field, False)
        if value is None:
            out[name] = ""
        elif isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
            out[name] = str(value)
    if doc.get("modelInput") in INPUTS:
        out["OMP_MODEL_INPUT"] = doc["modelInput"]
    return out


def ask(base: str, token: str, timeout: float = TIMEOUT_S) -> dict[str, str] | None:
    """MC's answer, checked; ``None`` when there is none in ``timeout``
    seconds, for the whole question: a socket's timeout counts per read,
    and an answer that trickles would hold the start for minutes."""
    found: list[dict[str, str] | None] = []
    asking = threading.Thread(target=lambda: found.append(_ask(base, token, timeout)), daemon=True)
    asking.start()
    asking.join(timeout)
    return found[0] if found else None


def _ask(base: str, token: str, timeout: float) -> dict[str, str] | None:
    request = urllib.request.Request(base.rstrip("/") + PATH, headers={"Authorization": f"Bearer {token}"})
    # The forwarder is on loopback: never through a proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as answer:
            if answer.status != 200:
                return None
            body = answer.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            return None
        return checked(json.loads(body))
    except Exception:  # noqa: BLE001 — any failure (http.client's own too): the last start's values
        return None


def _note(**what: object) -> None:
    print(json.dumps({"place_settings": what}), file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--last", type=Path, required=True, help="the values of the last start")
    parser.add_argument("--timeout", type=float, default=TIMEOUT_S)
    args = parser.parse_args(argv)
    found = ask(os.environ.get("MC_API_URL", ""), os.environ.get("MC_AGENT_TOKEN", ""), args.timeout)
    if found:
        try:
            args.last.parent.mkdir(parents=True, exist_ok=True)
            tmp = args.last.with_name(args.last.name + ".part")
            tmp.write_text(json.dumps(found))
            os.replace(tmp, args.last)
        except OSError:
            pass
        _note(source="mc", names=sorted(found))
    else:
        try:
            last = json.loads(args.last.read_text())
        except (OSError, ValueError):
            last = None
        # Back to the answer's shape, so that it is checked the same way.
        found = checked({"model": last.get("OPENAI_MODEL"), "modelInput": last.get("OMP_MODEL_INPUT"),
                         **{f: _int(last[n]) for f, (n, _l, _h) in NUMBERS.items() if n in last}}
                        ) if isinstance(last, dict) else {}
        _note(source="last" if found else "environment", reason="mc_did_not_answer")
    for name, value in sorted(found.items()):
        print(f"{name}={value}")
    return 0


def _int(value: object) -> int | bool | None:
    """A stored value back to the answer's shape: ``""`` was ``null``;
    anything else that is no number does not pass."""
    if value == "":
        return None
    return int(value) if isinstance(value, str) and value.isascii() and value.isdigit() else False


if __name__ == "__main__":
    sys.exit(main())
