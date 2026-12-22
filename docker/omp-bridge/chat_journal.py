#!/usr/bin/env python3
"""
chat_journal.py — the append-only record of what happened in one native
session (ADR-117 §6). Format and reading rules: docs/specs/chat-journal.md;
that text is the contract, this is its one writer.

    <session folder>/.mc/journal/<native session id>.jsonl      the journal
    <session folder>/.mc/journal/<native session id>.open.json  what is not
        finished yet (growing text, a running tool's output); exists only
        while a turn is open and is replaced, never appended

What this module guarantees, whatever is written:

* ``n`` starts at 1 and rises by one per line, across restarts: it is read
  back from the file, and handed out only to a line that is on disk.
* A line is there completely or not at all: one ``write`` per line; a short
  or failed one is cut off again, and a rest a crash left is cut off when the
  file is opened next.
* A failed write never raises. Events wait in memory (bounded), ``status()``
  says so, and what had to be dropped is named by a ``gap`` line.

Standard library only, Python 3.9+ (the host bridge imports it too).
"""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

import acp_chat_events

logger = logging.getLogger("chat_journal")

FORMAT = 1
DIRNAME = "journal"
#: The one switch of the journal (and of everything that comes with it: the
#: message id extension, the session lock, resuming without a replay).
SWITCH_ENV = "OMP_ACP_CHAT_JOURNAL"
#: The longest line, in bytes. A longer event loses its largest texts first
#: and says so (``cut``).
MAX_LINE_BYTES = 1024 * 1024
#: Who may read: everybody on the machine, like the transcript beside it. On
#: Linux the reader is another user (the backend's), and the folder above is
#: what keeps strangers out.
FILE_MODE = 0o644
#: Events that wait for a disk that takes writes again.
MAX_WAITING = 2000
_SESSION_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")


def enabled(env: Optional[Any] = None) -> bool:
    """Off unless the switch says on. An unknown value is off."""
    value = (os.environ if env is None else env).get(SWITCH_ENV, "")
    return str(value).strip().lower() in ("1", "on", "true", "yes")


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def _ms_of(value: Any) -> int:
    try:
        return round(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


def journal_dir(session_folder: Path) -> Path:
    """``<session folder>/.mc/journal``, made. A link in its place is refused:
    the folder is the agent's own mount."""
    target = acp_chat_events.mc_sink_dir(Path(session_folder)) / DIRNAME
    target.mkdir(exist_ok=True)
    if target.is_symlink() or not target.is_dir():
        raise OSError("not a real folder: journal")
    return target


def read_lines(path: Path) -> Iterator[dict]:
    """The complete lines of a journal, in order. What follows the last line
    break is no line yet; a complete line that is no JSON object is a damaged
    file and raises ValueError."""
    fh = acp_chat_events.open_regular(Path(path))
    if fh is None:
        return
    with fh:
        for number, raw in enumerate(fh.buffer, 1):
            if not raw.endswith(b"\n"):
                return
            line = json.loads(raw)
            if not isinstance(line, dict):
                raise ValueError(f"line {number} is no object")
            yield line


class OpenWork:
    """What a journal says is not finished: the open turns with their steps,
    the requests without an answer, the messages without a turn."""

    def __init__(self) -> None:
        self.turns: dict[str, dict] = {}
        self.tools: dict[str, dict] = {}
        self.requests: dict[str, dict] = {}
        self.messages: dict[str, dict] = {}
        #: Every helper with the newest word about it: ``step``, ``status``, and
        #: whether a line of its own (``told``) said it.
        self.helpers: dict[str, dict] = {}
        #: Keys of the entries of the open turns, so a text that made it into
        #: the journal is not written a second time from the open state.
        self.keys: set[str] = set()
        #: The last turn that ended: its context reading goes on being true.
        self.last_end: dict = {}

    def add(self, line: dict) -> None:
        kind, turn = line.get("type"), line.get("turn")
        if kind == "turn_started":
            self.turns[turn] = line
            self.messages.pop(line.get("message"), None)
        elif kind == "turn_ended":
            self.turns.pop(turn, None)
            self.last_end = line
            self.tools = {k: v for k, v in self.tools.items() if v.get("turn") != turn}
            if not self.turns:
                self.keys.clear()
        elif kind == "entry":
            self.keys.add(line["key"])
            if line.get("kind") == "tool" and turn in self.turns:
                self.tools[line["key"]] = line
            for row in (line.get("data") or {}).get("helpers") or []:
                known = self.helpers.setdefault(row["id"], {"step": line["key"], "told": False})
                known["status"] = row["status"]
        elif kind == "helper":
            self.helpers.setdefault(line["id"], {"step": line.get("step")}).update(
                status=line["status"], told=True)
        elif kind == "request_opened":
            self.requests[line["key"]] = line
        elif kind == "request_closed":
            self.requests.pop(line["key"], None)
        elif kind == "message":
            if line.get("status") == "accepted":
                self.messages[line["id"]] = line
            else:
                self.messages.pop(line["id"], None)

    def __bool__(self) -> bool:
        return bool(self.turns or self.requests or self.messages)


class ChatJournal:
    """One session's journal file. Thread-safe; never raises after
    ``__init__`` (which does not touch the disk either)."""

    def __init__(self, folder: Path, session_id: str, *,
                 clock: Callable[[], int] = now_ms):
        if not _SESSION_RE.fullmatch(session_id or "") or session_id.startswith("."):
            raise ValueError("no usable session id for a journal")
        self.session_id = session_id
        self.path = Path(folder) / f"{session_id}.jsonl"
        self.open_path = Path(folder) / f"{session_id}.open.json"
        # There while lines wait for the disk. An empty file: it can be made
        # when no byte can be written any more.
        self.missing_path = Path(folder) / f"{session_id}.missing"
        self._clock = clock
        self._lock = threading.RLock()
        self.n = 0
        self._size: Optional[int] = None  # None: not read yet
        self._last_ms = 0
        self._places: set[int] = set()
        self._began: dict[str, str] = {}  # place -> the real time, where they differ
        self._waiting: "deque[tuple[dict, bool]]" = deque()
        self._dropped = 0
        self._missing_since: Optional[str] = None  # a last process lost lines
        self._marked = False  # the marker is of this process, for lines it still has
        self._problem: Optional[dict] = None
        self._closed = False
        self.left_open = OpenWork()

    # -- opening ---------------------------------------------------------

    def load(self) -> None:
        """Read back where the journal stands. Called by the first write;
        earlier by whoever wants ``left_open``."""
        with self._lock:
            try:
                if self._size is None:
                    self._load()
            except (OSError, ValueError) as exc:
                self._failed("unreadable", exc)

    def _load(self) -> None:
        fresh = not self.path.exists()
        fd = self._open(os.O_RDWR | os.O_CREAT)
        try:
            if fresh:
                os.fchmod(fd, FILE_MODE)  # whatever the umask is
            size = os.fstat(fd).st_size
            good, work, n, last = 0, OpenWork(), 0, 0
            with os.fdopen(os.dup(fd), "rb") as fh:
                for raw in fh:
                    if not raw.endswith(b"\n"):
                        break
                    good += len(raw)
                    try:
                        line = json.loads(raw)
                        number = int(line["n"])
                        work.add(line)
                    except (ValueError, KeyError, TypeError, AttributeError):
                        # Not ours to repair; the hole in n shows it to readers.
                        logger.error("journal %s: a damaged line after n=%d", self.path.name, n)
                        continue
                    n = max(n, number)
                    if line.get("ts"):
                        self._places.add(_ms_of(line["ts"]))
                    last = max(last, _ms_of(line.get("at")), _ms_of(line.get("ts")))
            if good < size:
                os.ftruncate(fd, good)
                logger.warning("journal %s: cut off %d bytes of an unfinished line",
                               self.path.name, size - good)
        finally:
            os.close(fd)
        # Never a number twice, also when the file lost lines since.
        self.n, self._size, self.left_open = max(self.n, n), good, work
        self._last_ms = max(self._last_ms, last)
        if not self._marked and self.missing_path.exists():
            # The last process ended while lines of it were waiting.
            self._missing_since = iso(self.missing_path.stat().st_mtime_ns // 1_000_000)

    def _open(self, flags: int) -> int:
        fd = os.open(str(self.path), flags | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0), FILE_MODE)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise OSError("the journal is no regular file")
        return fd

    # -- time ------------------------------------------------------------

    def tick(self) -> int:
        """The place (ms) of something that begins now: the time, but never
        the same or an earlier one twice in this chat, also not after a
        restart or when the clock was set back. The order by place is the
        order in which things began."""
        with self._lock:
            now = self._clock()
            self._last_ms = max(now, self._last_ms + 1)
            return self._taken(self._last_ms, now)

    def place(self, began: int, after: int) -> int:
        """The place of something that began at ``began`` and is only heard of
        now, behind place ``after``. While the places run ahead of the clock
        (it was wrong once) it is simply the next one."""
        with self._lock:
            now = self._clock()
            if self._last_ms > now or began > now:
                return self.tick()
            place = max(began, after + 1)
            while place in self._places:
                place += 1
            self._last_ms = max(self._last_ms, place)
            return self._taken(place, began)

    def _taken(self, place: int, began: int) -> int:
        self._places.add(place)
        if abs(place - began) > 1000:
            self._began[iso(place)] = iso(began)
        return place

    def start_after(self, place: int) -> None:
        """Every place from here on is behind ``place`` (the last one of the
        chat's journal before this one)."""
        with self._lock:
            self._last_ms = max(self._last_ms, place)

    @property
    def last_place(self) -> int:
        return self._last_ms

    # -- writing ---------------------------------------------------------

    def write(self, event: dict, *, sync: bool = False) -> bool:
        """One event as the next line. True when it is on disk; False when it
        waits (or was dropped because too much waits already)."""
        with self._lock:
            if self._closed:
                return False
            event = {"at": iso(self._clock()), **event}
            if event.get("ts") in self._began:
                event["began"] = self._began[event["ts"]]
            self._waiting.append((event, sync))
            while len(self._waiting) > MAX_WAITING:
                self._waiting.popleft()
                self._dropped += 1
            return self._flush()

    def retry(self) -> bool:
        """Try again to write what waits."""
        with self._lock:
            return self._closed or not (
                self._waiting or self._dropped or self._missing_since) or self._flush()

    def _flush(self) -> bool:
        try:
            if self._size is None:
                self._load()
            if self._size != self._size_now():
                # Somebody else changed the file. Go on behind what is there.
                logger.error("journal %s was changed by somebody else", self.path.name)
                self._load()
                self._append({"at": iso(self._clock()), "type": "gap",
                              "reason": "changed_outside"}, True)
            if self._missing_since:
                self._append({"at": iso(self._clock()), "type": "gap", "reason": "not_written",
                              "lost": None, "since": self._missing_since}, True)
                self._missing_since = None
                self._mark(False)
            if self._dropped:
                self._append({"at": iso(self._clock()), "type": "gap",
                              "reason": "not_written", "lost": self._dropped}, True)
                self._dropped = 0
            while self._waiting:
                self._append(*self._waiting[0])
                self._waiting.popleft()
        except (OSError, ValueError, TypeError) as exc:
            self._failed("not_written", exc)
            return False
        if self._problem is not None:
            logger.info("journal %s takes writes again", self.path.name)
            self._problem = None
            self._mark(False)
        return True

    def _size_now(self) -> int:
        """-1 when the file is gone (then it is not the size we wrote)."""
        try:
            return os.lstat(self.path).st_size
        except FileNotFoundError:
            return -1

    def _append(self, event: dict, sync: bool) -> None:
        data = encode({"n": self.n + 1, **event})
        # Opened per line: a file moved away is never written on, unseen by
        # every reader.
        fd = self._open(os.O_WRONLY | os.O_APPEND)
        try:
            size = os.fstat(fd).st_size
            try:
                done = os.write(fd, data)
                if done != len(data):
                    raise OSError(f"only {done} of {len(data)} bytes were written")
                if sync:
                    os.fsync(fd)
            except OSError:
                os.ftruncate(fd, size)
                raise
        finally:
            os.close(fd)
        self.n += 1
        self._size += len(data)

    def _failed(self, code: str, exc: BaseException) -> None:
        # Lines that wait outweigh every other problem.
        if self._problem is None or code == "not_written" != self._problem["code"]:
            logger.error("journal %s: %s: %s", self.path.name, code, exc)
            self._problem = {"code": code, "since": iso(self._clock())}
        if code == "not_written":
            self._mark(True)
        self._problem["detail"] = f"{type(exc).__name__}: {exc}"[:300]

    def _mark(self, missing: bool) -> None:
        try:
            if missing:
                # Its age is the beginning of the hole: one that is there
                # stays as it is, also that of an earlier process.
                if not self._marked:
                    os.close(os.open(self.missing_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE))
                    self._marked = True
            else:
                self.missing_path.unlink(missing_ok=True)
                self._marked = False
        except FileExistsError:
            pass
        except OSError as exc:
            logger.error("journal %s: %s", self.path.name, exc)

    # -- the open state ----------------------------------------------------

    def write_open(self, state: Optional[dict]) -> None:
        """Replace the file of what is not finished; None removes it."""
        with self._lock:
            if self._closed:
                return
            tmp = self.open_path.with_name(self.open_path.name + ".tmp")
            try:
                if state is None:
                    if self.open_path.exists():
                        os.unlink(self.open_path)
                    return
                data = json.dumps({"format": FORMAT, "session": self.session_id, "n": self.n,
                                   "at": iso(self._clock()), **state},
                                  ensure_ascii=False).encode("utf-8", "replace")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
                try:
                    os.fchmod(fd, FILE_MODE)
                    if os.write(fd, data) != len(data):
                        raise OSError("the open state was only written in part")
                finally:
                    os.close(fd)
                os.replace(tmp, self.open_path)
            except (OSError, ValueError) as exc:
                self._failed("open_state_not_written", exc)

    def read_open(self) -> dict:
        fh = acp_chat_events.open_regular(self.open_path)
        if fh is None:
            return {}
        try:
            with fh:
                state = json.load(fh)
        except (OSError, ValueError):
            return {}
        return state if isinstance(state, dict) else {}

    # -- state -------------------------------------------------------------

    def status(self) -> dict:
        with self._lock:
            problem = dict(self._problem) if self._problem else None
            return {"ok": problem is None, "session": self.session_id, "n": self.n,
                    **({"problem": problem, "waiting": len(self._waiting),
                        "lost": self._dropped} if problem else {})}

    def close(self) -> None:
        """No line after this, from any thread: the file may be the next
        process's now. Lines that still wait are lost, and marked."""
        with self._lock:
            if not self._closed:
                self.retry()
            self._closed = True


def encode(line: dict) -> bytes:
    """A line as bytes, at most MAX_LINE_BYTES. What is too long is shortened,
    the largest text or list first, and ``cut`` names it. An event that still
    does not fit, or is no JSON at all, is replaced by what it is about
    (``replaced``): one bad event must not hold up all that follow."""
    head = {"n": line["n"], "at": line["at"], "type": line["type"]}
    try:
        data = _dump({**head, **line})
        if len(data) <= MAX_LINE_BYTES:
            return data
        line = json.loads(data)
        cut: list[str] = []
        while len(data) > MAX_LINE_BYTES:
            size, holder, key, path = max(_large(line, ""), key=lambda t: t[0])
            if size < 1024:
                raise ValueError("nothing left to shorten")
            holder[key] = holder[key][: len(holder[key]) // 2]
            if path not in cut:
                cut.append(path)
            line["cut"] = cut[:20]
            data = _dump(line)
        return data
    except (ValueError, TypeError, RecursionError, OverflowError) as exc:
        logger.error("an event of type %s was replaced: %s", line.get("type"), exc)
        about = {k: line.get(k) for k in ("turn", "key", "kind", "ts", "began", "status", "reason", "request",
                                          "trigger", "message", "id", "native_ref")
                 if k in line and isinstance(line[k], (str, int, type(None)))}
        inside = line.get("data") if isinstance(line.get("data"), dict) else {}
        small = {k: v[:500] if isinstance(v, str) else v for k, v in inside.items()
                 if isinstance(k, str) and isinstance(v, (str, int, float, bool, type(None)))}
        return _dump({**head, **{k: v[:500] if isinstance(v, str) else v for k, v in about.items()},
                      **({"data": dict(list(small.items())[:30])} if inside else {}),
                      "replaced": f"{type(exc).__name__}: {exc}"[:200]})


def _dump(line: dict) -> bytes:
    # A lone surrogate is legal in JSON and illegal in UTF-8.
    return (json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
        "utf-8", "replace")


def _large(node: Any, path: str) -> Iterator[tuple]:
    """(size, holder, key, path) of every text and every list in a line."""
    items = node.items() if isinstance(node, dict) else enumerate(node) \
        if isinstance(node, list) else ()
    for key, value in items:
        here = f"{path}.{key}" if path else str(key)
        if isinstance(value, str):
            yield len(value), node, key, here
        elif isinstance(value, list):
            yield sum(len(v) if isinstance(v, str) else 8 for v in value), node, key, here
            yield from _large(value, here)
        else:
            yield from _large(value, here)


def last_place_of(folder: Path, chat: Optional[str], *, but: str = "") -> int:
    """The last place in the newest journal of a chat (0: it has none), so
    its next journal can go on behind it."""
    newest = []
    for path in Path(folder).glob("*.jsonl"):
        try:
            first = next(read_lines(path), {})
            if path.stem != but and first.get("type") == "opened" and first.get("chat") == chat:
                newest.append((path.stat().st_mtime_ns, path))
        except (OSError, ValueError):
            continue
    if not newest:
        return 0
    last = 0
    for raw in max(newest)[1].read_bytes().split(b"\n"):
        try:
            line = json.loads(raw)
            last = max(last, _ms_of(line.get("ts")))
        except (ValueError, AttributeError):
            continue
    return last


def left_open_sessions(folder: Path) -> list[str]:
    """Sessions whose journal has work that never ended, by their open-state
    files, or lines that were never written, by their marker."""
    try:
        names = sorted(p.name for p in Path(folder).iterdir())
    except OSError:
        return []
    found = {n[: -len(end)] for n in names for end in (".open.json", ".missing") if n.endswith(end)}
    return sorted(s for s in found if _SESSION_RE.fullmatch(s) and not s.startswith("."))


def chat_of(path: Path) -> Optional[str]:
    """The chat a journal belongs to, by its first line."""
    try:
        return next(read_lines(path), {}).get("chat")
    except (OSError, ValueError):
        return None
