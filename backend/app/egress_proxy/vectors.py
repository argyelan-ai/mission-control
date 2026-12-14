"""The shared allow/refuse matrix (``vectors/<profile>.json``).

One file per profile, reused by the policy core tests (ADR-114 PR B), the
socket proxy tests over real Unix sockets (PR C) and the seal check inside a
sealed container (PR D). A case is::

    {"name": "...",
     "request": {"method": "GET", "target": "/mc/health",
                 "headers": [["host", "127.0.0.1:18080"]],
                 "body": "<utf-8 text>" | "body_json": <object>
                 | "body_b64": "<base64>" | "body_generate": {"byte": "a", "length": N}},
     "expect": {"decision": "allow" | "refuse" | "local", "status": 200, "reason": "ok",
                "upstream": ..., "rule": ..., "path": <upstream path>, "query": <re-encoded>}}

The file's ``binding`` has no ``profile_hash``: ``load_vectors()`` fills in
the hash of the profile on disk, so the vectors follow a reviewed profile
change without a second edit.
"""
from __future__ import annotations

import base64
import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.egress_proxy.policy import Request
from app.egress_proxy.profile import load_profile
from app.egress_proxy.strict_json import loads_strict

VECTORS_DIR = Path(__file__).resolve().parent / "vectors"


@dataclass(frozen=True)
class VectorSet:
    profile: str
    binding: dict[str, Any]
    env: dict[str, str]
    cases: list[dict[str, Any]]


def load_vectors(profile_id: str) -> VectorSet:
    doc = loads_strict((VECTORS_DIR / f"{profile_id}.json").read_bytes())
    if doc["profile"] != profile_id:
        raise ValueError("vector file names another profile")
    binding = copy.deepcopy(doc["binding"])
    binding["profile_hash"] = load_profile(profile_id).hash
    names = [c["name"] for c in doc["cases"]]
    if len(names) != len(set(names)):
        raise ValueError("vector names must be unique")
    return VectorSet(profile=profile_id, binding=binding, env=dict(doc["env"]), cases=doc["cases"])


def case_body(case: dict[str, Any]) -> bytes:
    req = case["request"]
    if "body_json" in req:
        return json.dumps(req["body_json"]).encode("utf-8")
    if "body_b64" in req:
        return base64.b64decode(req["body_b64"])
    if "body_generate" in req:
        gen = req["body_generate"]
        return gen["byte"].encode("ascii") * gen["length"]
    return req.get("body", "").encode("utf-8")


def case_request(case: dict[str, Any]) -> Request:
    req = case["request"]
    return Request(
        method=req["method"],
        target=req["target"],
        headers=[(n, v) for n, v in req.get("headers", [])],
        body=case_body(case),
    )
