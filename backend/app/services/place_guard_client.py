"""The backend's side of the place guard's control socket (ADR-121 §4).

Two calls: ``send_places`` hands the guard the WHOLE desired list (it opens,
changes and closes listeners to match), ``guard_places`` asks which places
it serves — a restarted guard serves none, and the caller sends the list
again. The socket sits on the volume ``mc-place-control``, which only the
backend, the worker and the guard mount.

No caller yet (P5). Errors carry a fixed code only, never a token.
"""
from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

import httpx

CONTROL_SOCKET = "/run/mc-place-control/control.sock"
TIMEOUT_S = 10.0


class PlaceGuardError(Exception):
    """``code``: ``guard_unreachable``, ``guard_refused`` or ``guard_answer_invalid``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class PlaceEntry:
    id: str
    mc_token: str
    model_origin: str  # http://host[:port], from the runtime registry
    model_id: str
    model_key: str | None = None

    def __repr__(self) -> str:
        return f"PlaceEntry(id={self.id!r}, <redacted>)"


async def _call(method: str, path: str, body: bytes | None, socket_path: str) -> list[str]:
    try:
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=socket_path),
                                     timeout=TIMEOUT_S) as client:
            answer = await client.request(method, f"http://place-guard{path}", content=body,
                                          headers={"content-type": "application/json"} if body else None)
    except httpx.HTTPError:
        raise PlaceGuardError("guard_unreachable") from None
    if answer.status_code != 200:
        raise PlaceGuardError("guard_refused")
    try:
        places = answer.json()["places"]
    except (ValueError, KeyError, TypeError):
        raise PlaceGuardError("guard_answer_invalid") from None
    if not isinstance(places, list) or not all(isinstance(p, str) for p in places):
        raise PlaceGuardError("guard_answer_invalid")
    return places


async def send_places(entries: Sequence[PlaceEntry], *, socket_path: str = CONTROL_SOCKET) -> list[str]:
    """Replace the guard's list; returns the ids it now serves."""
    doc = {"places": [
        {"id": e.id, "mc_token": e.mc_token,
         "model": {"origin": e.model_origin, "id": e.model_id, "key": e.model_key}}
        for e in entries
    ]}
    return await _call("PUT", "/places", json.dumps(doc, separators=(",", ":")).encode(), socket_path)


async def guard_places(*, socket_path: str = CONTROL_SOCKET) -> list[str]:
    """The ids the guard serves now (empty after a guard restart)."""
    return await _call("GET", "/health", None, socket_path)
