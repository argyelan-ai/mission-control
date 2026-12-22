#!/usr/bin/env python3
"""
acp_chat_delivery.py — what became of each message that carries an id
(ADR-117 §5.2).

WHY: a sender that got no answer sends the same message again. Without an id
the agent then does the work twice. A plain list of "ids already seen" is
wrong the other way round: the daemon's queue lives in memory, so after a
restart a held message is gone while its id is known — the retry would be
refused for ever and the message swallowed.

So the daemon keeps a delivery STATE per id, durably:

    queued ──► handed_over ──► ended(reason)
       └─────► lost(reason)

* ``queued``: accepted, waits in memory.
* ``handed_over``: written BEFORE the text goes to the agent. omp does not
  confirm a message over ACP (measured, 18.14.2), so this record is the only
  proof there is.
* ``ended``: the turn is over; ``reason`` says how (`answered`, `cancelled`,
  `withdrawn`, or an error code of the chat cards).
* ``lost``: it never reached the agent.

The same id again (:func:`may_deliver_again`): a message that is on its way
or done is answered with its state and NOT delivered; a ``lost`` one, or one
whose turn broke off, is delivered as the next ``attempt``. Nothing is ever
delivered again on its own — only when the sender sends the id again.

A file of its own (`acp-chat-deliveries.json`, next to the pointer), not a
field of the pointer `acp-chat.json`: the pointer's mtime and its session id
decide which conversation a restart resumes (`ChatSession._read_persisted`),
and it must not be rewritten while the daemon is between two sessions.

Standard library only, Python 3.9+ (the host bridge imports it too).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Optional

import acp_chat_events

logger = logging.getLogger("acp_chat_delivery")

FILENAME = "acp-chat-deliveries.json"
_VERSION = 1

QUEUED = "queued"
HANDED_OVER = "handed_over"
ENDED = "ended"
LOST = "lost"
_OPEN = (QUEUED, HANDED_OVER)
_STATES = (QUEUED, HANDED_OVER, ENDED, LOST)

#: Reasons of ``ended`` after which the message is DONE: the agent answered,
#: the operator stopped it, or took it back before it ran — or the turn ran
#: to its end without a text (`empty_turn`: an agent that only used tools
#: ends so, and its work must not be done twice). A repeat of the id is then
#: a late duplicate, never a wish to run it again. Every other reason is an
#: error code: the turn broke off, a retry is a new attempt.
ANSWERED = "answered"
CANCELLED = "cancelled"
WITHDRAWN = "withdrawn"
EMPTY_TURN = "empty_turn"
_DONE_REASONS = (ANSWERED, CANCELLED, WITHDRAWN, EMPTY_TURN)
#: The daemon stopped between handing over and the end of the turn: nobody
#: knows how far the agent got.
INTERRUPTED = "interrupted"
#: The daemon stopped while the message waited in its memory.
RESTARTED = "restarted"

#: How many messages are remembered. Only finished ones are forgotten, oldest
#: first; one that is still on its way never is.
KEEP = 500

MESSAGE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_REASON_RE = re.compile(r"[a-z_]{1,40}")
_DIGEST_RE = re.compile(r"[0-9a-f]{16}")


class NotRecorded(Exception):
    """The state could not be written, so the message must not go out: after
    a restart nobody would know that it did."""


def message_id_of(value: Any) -> Optional[str]:
    """``value`` when it has the shape of a message id, else None."""
    return value if isinstance(value, str) and MESSAGE_ID_RE.fullmatch(value) else None


def digest_of(text: str) -> str:
    """What tells a repeat from another message under a reused id — a digest,
    so this file holds no message text."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def may_deliver_again(row: dict) -> bool:
    """Is a repeat of this id a new attempt (True) or a duplicate (False)?"""
    if row["state"] == LOST:
        return True
    return row["state"] == ENDED and row.get("reason") not in _DONE_REASONS


def public(row: dict) -> dict:
    """The part of a row a sender gets as its answer."""
    return {k: row[k] for k in ("state", "attempt", "reason") if row.get(k) is not None}


def _clean(raw: Any) -> Optional[dict]:
    """A stored row in the shape this module writes, else None: the file sits
    on the agent's own mount."""
    if not isinstance(raw, dict) or message_id_of(raw.get("id")) is None \
            or raw.get("state") not in _STATES:
        return None
    attempt = raw.get("attempt")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        return None
    digest = raw.get("digest")
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        return None
    row = {"id": raw["id"], "state": raw["state"], "attempt": attempt, "digest": digest}
    reason = raw.get("reason")
    if isinstance(reason, str) and _REASON_RE.fullmatch(reason):
        row["reason"] = reason
    if isinstance(raw.get("at"), str):
        row["at"] = raw["at"][:32]
    return row


class DeliveryLedger:
    """The delivery states of one chat. Not locked: its session calls it
    under its own lock."""

    def __init__(self, path: Path):
        self._path = Path(path)
        #: id -> row, in the order the messages were accepted. None = not
        #: read yet: the first message reads the file, when the session that
        #: wrote it before is closed for sure.
        self._loaded: Optional[dict[str, dict]] = None

    @property
    def _rows(self) -> dict[str, dict]:
        if self._loaded is None:
            self._loaded = self._read()
        return self._loaded

    def _read(self) -> dict[str, dict]:
        """What a previous daemon left. Whatever it held in memory is gone
        (`lost`); what it had handed over broke off (`interrupted`)."""
        found: dict[str, dict] = {}
        fh = acp_chat_events.open_regular(self._path)
        if fh is None:
            return found
        try:
            with fh:
                data = json.load(fh)
        except (OSError, ValueError):
            logger.error("delivery states unreadable: %s — a repeated message of the "
                         "previous run would be delivered again", self._path)
            return found
        rows = data.get("messages") if isinstance(data, dict) else None
        for raw in rows if isinstance(rows, list) else []:
            row = _clean(raw)
            if row is None:
                continue
            if row["state"] == QUEUED:
                row.update(state=LOST, reason=RESTARTED)
            elif row["state"] == HANDED_OVER:
                row.update(state=ENDED, reason=INTERRUPTED)
            found[row["id"]] = row
        return found

    def get(self, message_id: str) -> Optional[dict]:
        return self._rows.get(message_id)

    def accept(self, message_id: str, text: str) -> dict:
        """A first message, or the next attempt of one that may go again."""
        known = self._rows.get(message_id)
        row = {"id": message_id, "state": QUEUED, "digest": digest_of(text),
               "attempt": known["attempt"] + 1 if known else 1}
        return self._put(row)

    def handed_over(self, message_id: str) -> None:
        """Right before the text goes to the agent."""
        row = self._rows[message_id]
        self._put({**row, "state": HANDED_OVER})

    def finish(self, message_id: str, reason: str) -> None:
        """The job is over. A message that was never handed over is `lost`,
        unless the operator took it back. Never raises: the end of a turn is
        a fact, and an unwritten one reads as `interrupted` after a restart —
        offered again, never swallowed."""
        row = self._rows.get(message_id)
        if row is None or row["state"] not in _OPEN:
            return
        if not _REASON_RE.fullmatch(reason):
            reason = "error"
        state = LOST if row["state"] == QUEUED and reason != WITHDRAWN else ENDED
        done = {**row, "state": state, "reason": reason}
        try:
            self._put(done)
        except NotRecorded:
            self._rows[message_id] = {**done, "at": _now_iso()}

    def _put(self, row: dict) -> dict:
        """Store one row, on disk first: raises NotRecorded and changes
        nothing when the file cannot be written."""
        rows = {k: v for k, v in self._rows.items() if k != row["id"]}
        row = {**row, "at": _now_iso()}
        rows[row["id"]] = row
        excess = len(rows) - KEEP
        if excess > 0:
            for old in [k for k, v in rows.items() if v["state"] not in _OPEN][:excess]:
                if old != row["id"]:
                    del rows[old]
        self._write(rows)
        self._loaded = rows
        return row

    def _write(self, rows: dict[str, dict]) -> None:
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"version": _VERSION, "messages": list(rows.values())}, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        except OSError as exc:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise NotRecorded(f"delivery state not written: {exc}") from exc


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
