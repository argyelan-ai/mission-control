#!/usr/bin/env python3
"""
chat_session_lock.py — one native session, one harness process (ADR-117 §6.5).

WHY: omp neither locks a session nor warns. Measured on 18.14.2: the same
session open in two processes, both write on, and after the next load the
message of the second one is gone.

Lock files per session (``<session folder>/.mc/locks/<session id>.<number>.json``);
the one with the highest number names the process that has the session open. It counts for exactly as long as
that process lives; nobody has to remove it. Whether it lives:

* same container (or host): the process table — id AND start time, so a
  number that was given out again is not taken for the old process;
* another container on the same folder: its process table cannot be read, so
  the holder's daemon touches the file every ``BEAT_S`` seconds; when nothing
  changed for ``STALE_S`` of watching, it is gone. Watched, not calculated: a
  file from a clock that was ahead would look fresh for ever.

Why no ``flock``: measured on a folder shared from macOS into containers, the
same process got the lock a second time through another handle. And a handle
omp inherits is passed on to every shell command it starts, so a server left
running by the agent would hold the session for ever.

Standard library only, Python 3.9+.
"""
from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import acp_chat_events

logger = logging.getLogger("chat_session_lock")

DIRNAME = "locks"
BEAT_S = 2.0
STALE_S = 10.0
#: How long a process whose daemon is gone may take to end by itself. omp
#: ends when its input closes; with a sub-agent at work it took 0.4 s.
LEAVE_S = 5.0
_POLL_S = 0.05
_SESSION_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")


class SessionHeld(Exception):
    """Another live process has this session open: it is not opened here."""


def _here() -> str:
    """This process table: the host name, and in a container also the table's
    own number, because a host name can be set to the same for two of them."""
    try:
        return f"{os.uname().nodename} {os.readlink('/proc/self/ns/pid')}"
    except OSError:
        return os.uname().nodename


def start_of(pid: int) -> Optional[str]:
    """When process ``pid`` started, or None when there is none (a process
    that has ended but was not collected yet does nothing any more: None)."""
    if os.path.isdir("/proc/self"):
        try:
            with open(f"/proc/{pid}/stat", "rb") as fh:
                fields = fh.read().rpartition(b")")[2].split()
        except OSError:
            return None
        return None if fields[0] in (b"Z", b"X") else fields[19].decode()
    out = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)],
                         capture_output=True, text=True, check=False).stdout.strip()
    state, _, started = out.partition(" ")
    return None if not state or state.startswith("Z") else started.strip()


def is_frozen(pid: int) -> bool:
    """Stopped by a signal: until it is woken the process does nothing."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            return fh.read().rpartition(b")")[2].split()[0] == b"T"
    except OSError:
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                             capture_output=True, text=True, check=False).stdout.strip()
        return out.startswith("T")


def _alive(process: Any) -> bool:
    return isinstance(process, dict) and isinstance(process.get("pid"), int) \
        and process.get("start") is not None and start_of(process["pid"]) == process["start"]


class SessionLock:
    """The lock files of one session folder, for one daemon."""

    def __init__(self, session_folder: Path):
        self._folder = Path(session_folder)
        self._lock = threading.Lock()
        self._mine: dict[str, int] = {}  # session -> number of our file
        self._beat: Optional[threading.Thread] = None
        self._closed = threading.Event()

    def _dir(self, session: str) -> Path:
        if not _SESSION_RE.fullmatch(session) or session.startswith("."):
            raise ValueError("no usable session id for a lock")
        folder = acp_chat_events.mc_sink_dir(self._folder) / DIRNAME
        folder.mkdir(exist_ok=True)
        if folder.is_symlink():
            raise OSError("not a real folder: locks")
        return folder

    def _all(self, session: str) -> dict[int, Path]:
        """The session's lock files by number."""
        found = {}
        for path in self._dir(session).iterdir():
            name, _, number = path.name[: -len(".json")].rpartition(".")
            if path.name.endswith(".json") and name == session and number.isdigit():
                found[int(number)] = path
        return found

    def _put(self, session: str, number: int, content: dict) -> bool:
        """Make lock file `number`; False when it is there already. The name
        appears together with its content, or not at all."""
        folder = self._dir(session)
        draft = folder / f".{uuid.uuid4().hex}.tmp"
        draft.write_text(json.dumps(content), encoding="utf-8")
        try:
            os.link(draft, folder / f"{session}.{number}.json")
            return True
        except FileExistsError:
            return False
        finally:
            draft.unlink()

    # -- taking and giving back ---------------------------------------------

    def take(self, session: str, pid: int, frozen: Optional[int] = None) -> None:
        """Process ``pid`` (a child of this daemon) may open ``session``.
        Returns when every process that had it open is proven gone; raises
        SessionHeld when one is not. ``frozen``: the child that had it until
        now is stopped (:func:`is_frozen`) and waits for the outcome; should
        this daemon die meanwhile, the next holder ends it."""
        me = {**({"frozen": {"pid": frozen, "start": start_of(frozen)}} if frozen else {}),
              "host": _here(), "pid": pid, "start": start_of(pid),
              "daemon": {"pid": os.getpid(), "start": start_of(os.getpid())},
              "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        if me["start"] is None:
            raise SessionHeld(f"process {pid} is not running")
        while True:
            files = self._all(session)
            last = max(files, default=0)
            if last:
                holder = self._read(files[last])
                if all(holder.get(k) == me[k] for k in ("host", "pid", "start")):
                    return  # the same process again
                self._wait_gone(files[last], holder)
            # Whoever makes the next number is the next holder. A slow one
            # that made a number others have passed meanwhile takes it back.
            if not self._put(session, last + 1, me):
                continue
            files = self._all(session)
            if max(files, default=0) == last + 1:
                break
            (self._dir(session) / f"{session}.{last + 1}.json").unlink(missing_ok=True)
        self._tidy(files, last + 1)
        with self._lock:
            self._mine[session] = last + 1
            if self._beat is None:
                self._beat = threading.Thread(target=self._beats, name="session-lock", daemon=True)
                self._beat.start()

    @staticmethod
    def _tidy(files: dict[int, Path], number: int) -> None:
        for older in files:
            if older < number:
                files[older].unlink(missing_ok=True)

    def give_back(self, session: str) -> None:
        """The process has closed the session. The number stays used up: the
        next file says that the session is free."""
        with self._lock:
            number = self._mine.pop(session, None)
        try:
            if number is not None and self._put(session, number + 1, {"free": True}):
                self._tidy(self._all(session), number + 1)
        except OSError as exc:
            logger.warning("lock of %s not given back: %s", session, exc)

    def free(self, session: str) -> bool:
        """True when nobody has the session open (waits for a process that is
        on its way out)."""
        try:
            files = self._all(session)
            if files:
                self._wait_gone(files[max(files)], self._read(files[max(files)]))
        except (SessionHeld, OSError, ValueError):
            return False
        return True

    def close(self) -> None:
        """Give back what a process of ours held that is gone by now."""
        self._closed.set()
        with self._lock:
            mine = dict(self._mine)
        for session, number in mine.items():
            if not _alive(self._read(self._dir(session) / f"{session}.{number}.json")):
                self.give_back(session)

    # -- the holder -----------------------------------------------------------

    @staticmethod
    def _read(path: Path) -> dict:
        fh = acp_chat_events.open_regular(path)
        if fh is None:
            return {}
        try:
            with fh:
                found = json.load(fh)
        except (OSError, ValueError):
            return {}
        return found if isinstance(found, dict) else {}

    def _wait_gone(self, path: Path, holder: dict) -> None:
        frozen = holder.get("frozen")
        if holder.get("host") == _here() and _alive(frozen) and not _alive(holder.get("daemon")):
            os.kill(frozen["pid"], signal.SIGKILL)  # it can neither act nor end by itself
        if holder.get("free"):
            return
        if holder.get("host") == _here():
            self._wait_process(holder)
        else:  # also a file that does not say whose it is
            self._wait_silence(path)

    def _wait_process(self, holder: dict) -> None:
        if not _alive(holder):
            return
        if _alive(holder.get("daemon")):
            # Its daemon works with it. Our own one that forgot to give it
            # back is no better: the session is open there.
            raise SessionHeld(f"open in process {holder['pid']}")
        # Its daemon is gone: it ends by itself, or it is ended.
        for sig, wait in ((None, LEAVE_S), (signal.SIGTERM, 3.0), (signal.SIGKILL, 3.0)):
            if sig is not None:
                logger.warning("process %s outlived its daemon — sending %s", holder["pid"], sig.name)
                try:
                    os.kill(holder["pid"], sig)
                except OSError:
                    pass
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                if not _alive(holder):
                    return
                time.sleep(_POLL_S)
        raise SessionHeld(f"process {holder['pid']} does not end")

    def _wait_silence(self, path: Path) -> None:
        """Watch the file: three changes are a holder that lives."""
        seen, changes, since = None, -1, time.monotonic()
        while time.monotonic() - since < STALE_S:
            try:
                touched = path.stat().st_mtime_ns
            except FileNotFoundError:
                return
            if touched != seen:
                seen, changes, since = touched, changes + 1, time.monotonic()
                if changes >= 3:
                    raise SessionHeld("open in another container")
            time.sleep(BEAT_S / 8)

    def _beats(self) -> None:
        while not self._closed.wait(BEAT_S):
            with self._lock:
                mine = dict(self._mine)
            for session, number in mine.items():
                try:
                    path = self._dir(session) / f"{session}.{number}.json"
                    if _alive(self._read(path)):  # else it stays as it is and grows old
                        os.utime(path)
                except OSError as exc:
                    logger.warning("lock of %s not refreshed: %s", session, exc)
