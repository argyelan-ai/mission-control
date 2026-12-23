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
import threading
import time
import uuid
from collections import OrderedDict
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

#: The digest of a message nobody has seen: taken back before it arrived.
NO_DIGEST = "0" * 16
#: How much text of messages that were taken back stays in memory, so that
#: whoever asks again gets it again. Always whole texts, oldest go first.
KEEP_TEXT_CHARS = 2_000_000

MESSAGE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_REASON_RE = re.compile(r"[a-z_]{1,40}")
_AT_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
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


class _TakenBack:
    """The texts of messages that were taken back, for this process. The
    files hold none; MC keeps its own."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._texts: "OrderedDict[tuple[str, str], str]" = OrderedDict()

    def keep(self, folder: Path, message_id: Optional[str], text: Optional[str]) -> None:
        if message_id is None or text is None:
            return
        with self._lock:
            self._texts[(str(folder), message_id)] = text
            while self._texts and sum(map(len, self._texts.values())) > KEEP_TEXT_CHARS:
                self._texts.popitem(last=False)

    def text(self, folder: Path, message_id: str) -> Optional[str]:
        with self._lock:
            return self._texts.get((str(folder), message_id))


taken_back = _TakenBack()


class DeliveryLedger:
    """The delivery states of one chat. Not locked: its session calls it
    under its own lock."""

    def __init__(self, path: Path):
        self._path = Path(path)
        #: id -> row, in the order the messages were accepted. None = not
        #: read yet: the first message reads the file, when the session that
        #: wrote it before is closed for sure.
        self._loaded: Optional[dict[str, dict]] = None
        self._unreadable = False
        #: The newest time of a message that was forgotten.
        self._forgotten: Optional[str] = None

    @property
    def complete(self) -> bool:
        """True while an id that is not here and was sent after
        :attr:`forgotten_until` was certainly never accepted."""
        return self._rows is not None and not self._unreadable

    @property
    def forgotten_until(self) -> Optional[str]:
        """Of messages up to then some are not here any more. None: nothing
        was forgotten."""
        return self._forgotten if self._rows is not None else None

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
            # What it said is forgotten, for the daemons after this one too.
            self._unreadable, self._forgotten = True, _now_iso()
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
        said = data.get("forgottenUntil") if isinstance(data, dict) else None
        if isinstance(said, str) and _AT_RE.fullmatch(said):
            self._forgotten = said
        elif len(found) >= KEEP:
            # From before this was noted: at the latest with the last change.
            self._forgotten = max(map(_when, found.values()))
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

    def withdraw(self, message_id: str, digest: str, attempt: int = 1) -> dict:
        """Taken back: this id never runs again. Raises NotRecorded, and then
        it is not taken back. Only for a message that waits or was lost."""
        known = self._rows.get(message_id)
        return self._put({"id": message_id, "state": ENDED, "reason": WITHDRAWN, "digest": digest,
                          "attempt": max(attempt, known["attempt"] if known else 1)})

    def _put(self, row: dict) -> dict:
        """Store one row, on disk first: raises NotRecorded and changes
        nothing when the file cannot be written."""
        rows = {k: v for k, v in self._rows.items() if k != row["id"]}
        # Never before what stands here already: a clock that was set back
        # would make a message look older than it is, and "forgotten until"
        # with it.
        row = {**row, "at": max([_now_iso(), self._forgotten or "", *map(_when, self._rows.values())])}
        rows[row["id"]] = row
        excess, forgotten = len(rows) - KEEP, self._forgotten
        if excess > 0:
            for old in [k for k, v in rows.items() if v["state"] not in _OPEN][:excess]:
                if old != row["id"]:
                    forgotten = max(forgotten or "", _when(rows.pop(old)))
        self._write(rows, forgotten)
        self._loaded, self._forgotten = rows, forgotten
        return row

    def _write(self, rows: dict[str, dict], forgotten: Optional[str]) -> None:
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"version": _VERSION, **({"forgottenUntil": forgotten} if forgotten else {}),
                           "messages": list(rows.values())}, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        except OSError as exc:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise NotRecorded(f"delivery state not written: {exc}") from exc


def _write_all(fd: int, data: bytes) -> None:
    if os.write(fd, data) != len(data):
        raise OSError("written only in part")


class EarlyMessages:
    """Messages a daemon took before its session was open, on disk until they
    are on record elsewhere. The delivery states cannot hold them: the last
    process may still write that file.

    One file per daemon. Whoever opens the session takes the files of all
    others over (by rename, so one of them gets it) and says that their
    messages were not sent. A daemon whose file was taken over must not run
    them any more (:meth:`taken_over`). Not locked: its session calls it
    under its own lock.

    A message that was taken back stays here without its text
    (``withdrawn``), until the delivery states have it; one that a Stop
    ended (``stopped``) stays with it."""

    PREFIX = "acp-chat-early."

    def __init__(self, folder: Path):
        self._folder = Path(folder)
        self._path = self._new_path()
        self._claimed: list[Path] = []
        self.rows: list[dict] = []
        #: One of them has gone on: the others wait behind it.
        self.begun = False

    def _new_path(self) -> Path:
        return self._folder / f"{self.PREFIX}{uuid.uuid4().hex}.json"

    def get(self, message_id: Optional[str]) -> Optional[dict]:
        return next((r for r in self.rows if message_id is not None and r["id"] == message_id), None)

    def add(self, message_id: Optional[str], text: str, attempt: int = 1) -> None:
        """Raises NotRecorded, and then the message is not kept."""
        rows = [*(r for r in self.rows if message_id is None or r["id"] != message_id),
                {"id": message_id, "text": text, "attempt": attempt}]
        try:
            self._write(rows)
        except OSError as exc:
            raise NotRecorded(f"message not kept: {exc}") from exc
        self.rows = rows

    def waiting(self) -> list[dict]:
        return [r for r in self.rows if not (r.get("withdrawn") or r.get("stopped"))]

    def done(self) -> None:
        """The first one that waits is on record elsewhere, or taken back
        without an id."""
        first = next(iter(self.waiting()), None)
        self.begun = True
        self._keep([r for r in self.rows if r is not first])

    def clear(self) -> None:
        self._keep([])

    def withdraw(self, message_id: str) -> None:
        """Raises NotRecorded, and then the message still waits. An id that is
        not here is remembered: it was taken back before it arrived."""
        rows = [self._back(r) if r["id"] == message_id else r for r in self.rows]
        if self.get(message_id) is None:
            rows.append({"id": message_id, "digest": NO_DIGEST, "attempt": 1, "withdrawn": True})
        try:
            self._write(rows)
        except OSError as exc:
            raise NotRecorded(f"not taken back: {exc}") from exc
        self.rows = rows

    def stop(self, message_id: str) -> None:
        """A Stop has ended the waiting: it is lost, and can be sent again.
        Raises NotRecorded, and then it still waits."""
        rows = [{**r, "stopped": True} if r["id"] == message_id else r for r in self.rows]
        try:
            self._write(rows)
        except OSError as exc:
            raise NotRecorded(f"not noted: {exc}") from exc
        self.rows = rows

    def forget_text(self, text: str) -> None:
        """A message without an id was taken back."""
        first = next((r for r in self.rows if r["id"] is None and r.get("text") == text), None)
        self._keep([r for r in self.rows if r is not first])

    def forget(self, message_id: str) -> None:
        self._keep([r for r in self.rows if r["id"] != message_id])

    @staticmethod
    def _back(row: dict) -> dict:
        return row if row.get("withdrawn") else {
            "id": row["id"], "digest": digest_of(row["text"]), "attempt": row["attempt"], "withdrawn": True}

    def _keep(self, rows: list[dict]) -> None:
        self.rows = rows
        try:
            self._write(rows)
        except OSError as exc:
            logger.warning("a message that ran or was taken back may be reported as lost: %s", exc)

    def find_left(self, message_id: str) -> Optional[dict]:
        """The row of a message another daemon left behind. Only looks."""
        return next((r for p in self._others() for r in self._rows_of(p) if r["id"] == message_id), None)

    def withdraw_left(self, message_id: str, digest: str, attempt: int) -> None:
        """Leave word for the next start that a message was taken back; it
        must not be reported as lost. Raises NotRecorded."""
        try:
            for path in self._others():
                rows = self._rows_of(path)
                if any(r["id"] == message_id for r in rows):
                    self._write([self._back(r) if r["id"] == message_id else r for r in rows], path)
                    return
            self._write([{"id": message_id, "digest": digest, "attempt": attempt, "withdrawn": True}],
                        self._new_path())
        except OSError as exc:
            raise NotRecorded(f"not taken back: {exc}") from exc

    def taken_over(self) -> bool:
        """True (once) when another daemon has reported these messages."""
        if not self.rows or self._path.exists():
            return False
        self.rows = []
        return True

    def left_by_others(self) -> list[dict]:
        """What daemons before this one took and never ran, oldest first,
        and what was taken back since."""
        found: list[dict] = []
        for path in self._others():
            mine = self._new_path()
            try:
                os.rename(path, mine)
            except OSError:
                continue  # somebody else took it
            self._claimed.append(mine)
            found += self._rows_of(mine)
        return found

    def _others(self) -> list[Path]:
        try:
            return sorted((p for p in self._folder.glob(f"{self.PREFIX}*.json") if p != self._path),
                          key=lambda p: p.stat().st_mtime_ns)
        except OSError:
            return []

    @staticmethod
    def _rows_of(path: Path) -> list[dict]:
        fh = acp_chat_events.open_regular(path)
        try:
            with fh:
                rows = json.load(fh)["messages"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            logger.error("messages of an earlier start are unreadable: %s", path)
            return []
        found = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            message_id, attempt = message_id_of(row.get("id")), row.get("attempt")
            head = {"id": message_id, "attempt": attempt if isinstance(attempt, int) else 1}
            if row.get("withdrawn") is True:
                if message_id is not None and _DIGEST_RE.fullmatch(str(row.get("digest"))):
                    found.append({**head, "digest": row["digest"], "withdrawn": True})
            elif isinstance(row.get("text"), str):
                found.append({**head, "text": row["text"], **({"stopped": True} if row.get("stopped") is True and message_id else {})})
        return found

    def reported(self) -> None:
        """What :meth:`left_by_others` returned has been said. Not before: a
        stop in between says it once more, which is better than never."""
        for path in self._claimed:
            path.unlink(missing_ok=True)
        self._claimed = []

    def _write(self, rows: list[dict], path: Optional[Path] = None) -> None:
        path = path or self._path
        if not rows:
            path.unlink(missing_ok=True)
            return
        tmp = path.with_suffix(".tmp")
        self._folder.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                _write_all(fd, json.dumps({"version": _VERSION, "messages": rows}).encode())
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, path)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise


def _when(row: dict) -> str:
    """The row's last change; without a readable one it can be of just now."""
    at = str(row.get("at"))
    return at if _AT_RE.fullmatch(at) else _now_iso()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
