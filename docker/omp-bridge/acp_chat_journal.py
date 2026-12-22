#!/usr/bin/env python3
"""
acp_chat_journal.py — the journal as the chat daemon uses it: which file
belongs to the open session, what a restart left unfinished, the clock ticks.

``ChatSession`` calls it at the places where it writes today's transcript;
the rules of the mapping are in ``acp_journal_mapper``, the file in
``chat_journal``, the format in docs/specs/chat-journal.md. Off by default
(``chat_journal.SWITCH_ENV``): then no object of this module exists.

Also here: the raw recording of the wire for a test chat (:func:`wire_tap`),
which is a switch of its own.

Standard library only, Python 3.9+.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

import acp_chat_events
import acp_journal_mapper
import chat_journal
import chat_session_lock

logger = logging.getLogger("acp_chat_journal")

TICK_S = 1.0
#: While a turn is open the journal says so at least this often; a reader
#: that sees neither this nor anything else knows that nobody works any more.
ALIVE_S = 30.0
#: One id per daemon process: tells two starts apart.
BOOT = uuid.uuid4().hex[:12]

#: The recording switch: this file in the chat's own state folder (the
#: session folder for the agent's chat, ``.mc/chats/<id>/`` for a further
#: one). Read when the chat's process starts.
RECORD_FLAG = "record-wire"
RECORD_DIRNAME = "wire"
MAX_RECORD_BYTES = 64 * 1024 * 1024
#: All recordings of a session folder together; the oldest go first.
MAX_RECORDS_BYTES = 256 * 1024 * 1024


class SessionJournal:
    """The journal of one chat, across the sessions it goes through. Every
    method may raise; the daemon catches (``ChatSession._journal_do``)."""

    def __init__(self, session_folder: Path, *, chat: Optional[str], harness: str,
                 media: Callable[[str, bytes], bool],
                 lock: chat_session_lock.SessionLock,
                 harness_alive: Callable[[], bool] = lambda: True):
        self._folder = Path(session_folder)
        self._chat = chat
        self._harness = harness
        self._media = media
        self._session_lock = lock
        self._harness_alive = harness_alive
        self._lock = threading.RLock()
        self._journal: Optional[chat_journal.ChatJournal] = None
        self.map: Optional[acp_journal_mapper.JournalMapper] = None
        #: Journals of sessions that were left while lines of them waited for
        #: the disk: they go on trying.
        self._leaving: list[chat_journal.ChatJournal] = []
        self._stop = threading.Event()
        self._ticker: Optional[threading.Thread] = None
        self._alive_at = 0.0

    def _mapper(self, session: str) -> acp_journal_mapper.JournalMapper:
        journal = chat_journal.ChatJournal(chat_journal.journal_dir(self._folder), session)
        return acp_journal_mapper.JournalMapper(journal, media=self._media, chat=self._chat)

    # -- what the last process left ------------------------------------------

    def close_left_open(self) -> None:
        """Close what an earlier process left open, in the journal it belongs
        to — whatever becomes of its session. The agent's own chat does it
        for every chat: a further chat opens only with its next message, and
        its cut-off turn must not stay open until then."""
        folder = chat_journal.journal_dir(self._folder)
        for session in chat_journal.left_open_sessions(folder):
            mapper = self._mapper(session)
            # The open state may be gone while its journal lacks the end.
            chat = mapper.journal.read_open().get("chat") or chat_journal.chat_of(mapper.journal.path)
            if self._chat is not None and chat != self._chat:
                continue
            if not self._session_lock.free(session):
                logger.warning("journal of %s: open work of a live process — left alone", session)
                continue
            mapper.restore()
            mapper.interrupt("next_start")
            mapper.journal.close()  # writes the gap, also when nothing was open

    # -- the session -----------------------------------------------------------

    def open(self, session: str, *, via: str, copy: Optional[Path],
             previous: Optional[str] = None, agent: Optional[dict] = None,
             native_ids: bool = False) -> None:
        """``session`` is the open one now. ``copy``: today's transcript of
        it; its size here is where the old record ends and this one begins."""
        with self._lock:
            moved: dict[str, dict] = {}
            current = self.map
            if current is None or current.journal.session_id != session:
                if current is not None:
                    previous = previous or current.journal.session_id
                    moved = dict(current.accepted)
                    for message in moved:
                        current.message_dropped(message, "moved")
                    current.interrupt("adapter", "session_replaced")
                    current.closed(via, next=session)
                    if current.journal.retry():
                        current.journal.close()
                    else:
                        self._leaving.append(current.journal)
                for left in [j for j in self._leaving if j.session_id == session]:
                    left.close()
                    self._leaving.remove(left)
                folder = chat_journal.journal_dir(self._folder)
                # The chat goes on in another file: its places go on too.
                place = current.journal.last_place if current is not None \
                    else chat_journal.last_place_of(folder, self._chat, but=session)
                self.map = self._mapper(session)
                self.map.restore()
                self.map.journal.start_after(place)
                self.map.interrupt("next_start")
            else:
                # A new process: the old one's own work went with it, and all
                # readings are said again.
                current.interrupt_own("process_exit")
                current.helpers_gone("interrupted")
                current.forget_state()
            self.map.opened(
                chat=self._chat, via=via, previous=previous, boot=BOOT,
                harness={"id": self._harness, **{k: (agent or {}).get(k) for k in ("name", "version")
                                                 if (agent or {}).get(k)}},
                copy={"file": copy.name, "bytes": self._size(copy)} if copy else None)
            if not native_ids:
                self.map.native_ids_missing("not_loaded")
            for message, facts in moved.items():
                self.map.message_accepted(message, facts.pop("text"), **facts)
            if self._ticker is None:
                self._ticker = threading.Thread(target=self._tick, name="chat-journal", daemon=True)
                self._ticker.start()

    @staticmethod
    def _size(path: Optional[Path]) -> Optional[int]:
        try:
            return path.stat().st_size if path is not None else None
        except OSError:
            return None

    def do(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """One call of the mapper, under the lock."""
        with self._lock:
            if self.map is None:
                return None
            return getattr(self.map, method)(*args, **kwargs)

    def turn_ended(self, reason: str, *, copy: Optional[Path] = None, **facts: Any) -> None:
        self.do("turn_ended", reason, copy_bytes=self._size(copy), **facts)

    def wait_for_reports(self, seconds: float) -> bool:
        """Give the extension's report of the last message the moment it
        needs; False when none came. Never waits for one that is known to be
        missing."""
        with self._lock:
            if self.map is None or not self.map.missing_reports():
                return True
            if self.map.known_state("native_ids") == "missing":
                return False
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            time.sleep(0.01)
            if not self.do("missing_reports"):
                return True
        return False

    def wait_for_own_end(self, seconds: float) -> None:
        """Give the last message of a turn the harness began itself the moment
        it needs, after a Stop."""
        deadline = time.monotonic() + seconds
        while self.do("own_ends") is False and self._harness_alive() and time.monotonic() < deadline:
            time.sleep(0.01)

    def _tick(self) -> None:
        while not self._stop.wait(TICK_S):
            try:
                with self._lock:
                    for left in [j for j in self._leaving if j.retry()]:
                        left.close()
                        self._leaving.remove(left)
                    if self.map is None:
                        continue
                    if self.map.prompt is None and not self._harness_alive():
                        # A turn of ours says it itself.
                        self.map.interrupt_own("process_exit")
                        self.map.helpers_gone("interrupted")
                    self.map.settle_own()
                    self.map.flush_loose(2000)
                    self.map.journal.retry()
                    self.map.write_open()
                    if time.monotonic() - self._alive_at >= ALIVE_S:
                        self._alive_at = time.monotonic()
                        self.map.alive()
            except Exception:  # noqa: BLE001 — the ticker outlives every surprise
                logger.exception("journal tick failed")

    def status(self) -> dict:
        with self._lock:
            if self.map is None:
                return {"ok": True, "session": None}
            return {**self.map.journal.status(),
                    "nativeIds": self.map.known_state("native_ids")}

    def close(self) -> None:
        """The chat ends here. An open turn stays open in the file: nobody
        saw its end, and the next start says so."""
        self._stop.set()
        with self._lock:
            if self.map is not None:
                if not self.map.busy():
                    self.map.closed("shutdown")
                self.map.write_open()
                self.map.journal.close()
            for left in self._leaving:
                left.close()
            self._leaving.clear()


# ---------------------------------------------------------------------------
# the raw wire
# ---------------------------------------------------------------------------


def wire_tap(state_folder: Path, session_folder: Path) -> Optional[Callable[[str, Any], None]]:
    """A writer for everything that travels between daemon and harness, when
    this chat's recording is switched on (and the journal, which the caller
    checks); else None. One file per process, in the bench's format
    (``{"t", "dir", "msg"}``), readable by the agent's user only. It holds
    whole messages: for a test chat, not for daily use."""
    try:
        if not (Path(state_folder) / RECORD_FLAG).is_file():
            return None
        folder = acp_chat_events.mc_sink_dir(Path(session_folder)) / RECORD_DIRNAME
        folder.mkdir(exist_ok=True)
        old = sorted(folder.glob("*.ndjson"), key=lambda p: p.name)
        while old and sum(p.stat().st_size for p in old) > MAX_RECORDS_BYTES - MAX_RECORD_BYTES:
            old.pop(0).unlink()
        path = folder / f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:8]}.ndjson"
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        logger.warning("wire recording not started: %s", exc)
        return None
    logger.warning("recording the wire of this chat to %s", path)
    fh, lock, began = os.fdopen(fd, "w", encoding="utf-8"), threading.Lock(), time.monotonic()
    size = [0]

    def tap(direction: str, message: Any) -> None:
        line = json.dumps({"t": round(time.monotonic() - began, 3), "dir": direction,
                           "msg": message}, ensure_ascii=False) + "\n"
        with lock:
            size[0] += len(line.encode("utf-8", "replace"))
            if size[0] > MAX_RECORD_BYTES:
                return
            try:
                fh.write(line)
                fh.flush()
            except (OSError, ValueError) as exc:
                logger.warning("wire recording stopped: %s", exc)
                size[0] = MAX_RECORD_BYTES + 1

    return tap
