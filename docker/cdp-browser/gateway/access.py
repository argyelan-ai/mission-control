"""Who may use the agent browser: proof instead of a name (ADR-088 addendum).

Two credentials, both sent as request headers, never in an address:

  X-MC-Browser-Admin   MC itself. Needed for `/mc/*`, and it may use the
                       browser without belonging to anyone (live view).
  X-MC-Browser-Token   one client. MC registers every client under an opaque
                       id (`PUT /mc/clients/<id>`). Today a client is an agent
                       and carries that agent's slug as a label; a chat with a
                       place of its own is registered the same way without one.

The gateway holds only SHA-256 digests, of MC's key as well as of every token.
Chromium runs in this container under the same user and can open local files,
so nothing that opens a door may lie around here in clear.

`CDP_GATEWAY_AUTH` decides what a missing or unknown proof means:

  off      nothing: a path prefix or header is taken at its word (default)
  report   the request passes, and is logged once per sender
  enforce  401
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("cdp_gateway")

OFF, REPORT, ENFORCE = "off", "report", "enforce"
MODES = (OFF, REPORT, ENFORCE)

ADMIN_HEADER = "X-MC-Browser-Admin"
TOKEN_HEADER = "X-MC-Browser-Token"
DIGEST_HEADER = "X-MC-Browser-Token-Digest"

_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
# `<kind>:<uuid>`, e.g. `agent:...` today, `chat:...` later. The gateway gives
# the kind no meaning.
_CLIENT_ID_RE = re.compile(r"^[a-z]{1,20}:[0-9a-f-]{36}$")
# A caller chooses the name it claims; the report must not grow with it.
_MAX_SEEN = 500


def digest_of(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


@dataclass
class Client:
    id: str
    digest: str
    agent: Optional[str] = None

    @property
    def owner_key(self) -> str:
        """Who its tabs belong to: the agent it stands for, else itself. A
        slug holds no "/", so the two cannot collide."""
        return self.agent or f"c/{self.id}"


class Access:
    def __init__(self, mode: str = OFF, admin_digest: str = "", *, now_fn=time.time):
        """Raises ValueError for a setting that would silently mean less
        protection than its author wanted."""
        if mode not in MODES:
            raise ValueError(f"CDP_GATEWAY_AUTH must be one of {', '.join(MODES)}, not {mode!r}")
        if admin_digest and not _DIGEST_RE.match(admin_digest):
            raise ValueError("CDP_GATEWAY_ADMIN_DIGEST must be a SHA-256 in lower-case hex")
        if mode != OFF and not admin_digest:
            raise ValueError(f"CDP_GATEWAY_AUTH={mode} needs CDP_GATEWAY_ADMIN_DIGEST")
        self.mode = mode
        self._admin_digest = admin_digest
        self._now = now_fn
        self.clients: dict[str, Client] = {}
        self._by_digest: dict[str, Client] = {}
        self._seen: dict[tuple[str, str, str], dict] = {}

    @classmethod
    def from_env(cls, env=os.environ) -> "Access":
        return cls(
            (env.get("CDP_GATEWAY_AUTH") or OFF).strip().lower(),
            (env.get("CDP_GATEWAY_ADMIN_DIGEST") or "").strip().lower(),
        )

    # ── proof ──────────────────────────────────────────────────────────────

    @property
    def configured(self) -> bool:
        return bool(self._admin_digest)

    def is_admin(self, headers) -> bool:
        key = headers.get(ADMIN_HEADER)
        return bool(key and self._admin_digest) and hmac.compare_digest(digest_of(key), self._admin_digest)

    def client_for(self, headers) -> Optional[Client]:
        token = headers.get(TOKEN_HEADER)
        # A lookup by digest: timing says nothing about the token itself.
        return self._by_digest.get(digest_of(token)) if token else None

    # ── register (MC only) ─────────────────────────────────────────────────

    def register(self, client_id: str, digest: str, agent: Optional[str]) -> str:
        """"created", "exists" or "replaced" (new token or label). ValueError
        for a malformed id or digest, or a token another client has."""
        if not _CLIENT_ID_RE.match(client_id):
            raise ValueError("client id must be <kind>:<uuid>")
        if not _DIGEST_RE.match(digest or ""):
            raise ValueError(f"{DIGEST_HEADER} must be a SHA-256 in lower-case hex")
        holder = self._by_digest.get(digest)
        if holder is not None and holder.id != client_id:
            raise ValueError("token already registered for another client")
        client, previous = Client(client_id, digest, agent), self.clients.get(client_id)
        if previous == client:
            return "exists"
        if previous is not None:
            self._by_digest.pop(previous.digest, None)
        self.clients[client_id] = self._by_digest[digest] = client
        return "created" if previous is None else "replaced"

    def unregister(self, client_id: str) -> Optional[Client]:
        client = self.clients.pop(client_id, None)
        if client is not None:
            self._by_digest.pop(client.digest, None)
        return client

    # ── report ─────────────────────────────────────────────────────────────

    def note(self, area: str, peer: str, claim: str) -> None:
        """One request without proof. `area` and `claim` are made from parsed,
        validated parts, never from the raw request: an address or header can
        hold a credential."""
        key = (area, peer, claim)
        if key not in self._seen and len(self._seen) >= _MAX_SEEN:
            key = (area, "many", "many")
        now = self._now()
        entry = self._seen.get(key)
        if entry is None:
            self._seen[key] = {"area": key[0], "peer": key[1], "claim": key[2],
                               "count": 1, "firstSeen": now, "lastSeen": now}
            logger.warning("cdp_gateway: access without proof (%s): area=%s peer=%s claims=%s", self.mode, *key)
        else:
            entry["count"] += 1
            entry["lastSeen"] = now

    def as_json(self) -> dict:
        """`GET /mc/access`: what still has to move before `enforce`."""
        rows = sorted(self._seen.values(), key=lambda e: e["lastSeen"], reverse=True)
        return {"mode": self.mode, "now": self._now(), "withoutProof": rows}
