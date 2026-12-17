"""The sealed place's chat in MC's chat record (ADR-110 7a).

A sealed place (ADR-110 PR 5, ADR-114) runs its chat daemon in
``mc-sealed-<slug>`` with no network and **no bind mount**: omp writes the
chat's session files into the place's own named volume. MC's chat readers
(history, live tailer, preview, rollover, the record import) read an omp
agent's sessions from a host folder. This module copies the place's session
tree into such a folder, through the one channel MC already uses to talk to
the place — ``docker exec`` into the container, the same way
``acp_chat_transport.DockerCtlTransport`` sends the operator's messages:

    MC (backend) --docker exec--> mc-sealed-<slug>: read the session tree
                 <-- JSON on stdout (only what changed since the last copy)

Nothing about the seal changes: no network, no mount, no socket, no guard
route. The place never initiates anything; MC reads, the place's files are
untrusted data — every name and every byte is checked here again before it
touches the host (the script in the container only saves work):

- only regular files named ``*.jsonl`` / ``*.json``, at most ``MAX_DEPTH``
  folders deep, every path part from a fixed character set — no ``..``, no
  absolute path, no link (none is ever created on the host either, and a
  host folder that is a link stops the copy);
- at most ``MAX_FILE_BYTES`` per file and ``MAX_SYNC_BYTES`` per round (the
  rest follows in the next round);
- a file is appended only when the host's last bytes still match the
  place's (a rewritten file is copied whole).

The copy lands in ``~/.mc/sealed-chats/<slug>/omp-sessions`` —
``omp_chat.resolve_transcript_dir`` answers that folder for a sealed place,
so every reader works unchanged and the transcript adapter neutralises the
text of a sealed place as before (lock 5, ADR-110 §7).

When: a background loop (``mirror_loop``, lifespan) copies every sealed place
every ``COLD_INTERVAL_S``, and every ``HOT_INTERVAL_S`` while its chat is
open in MC (the live tailer runs for it) or MC talked to its daemon in the
last ``HOT_FOR_S`` (``touch``). The chat routes call ``refresh`` before they
read, so a chat opened for the first time is never empty for a round.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: The place's omp sessions folder (the image's ``OMP_HOME`` + profile; the
#: same folder a fleet omp agent bind-mounts as ``omp-sessions``).
PLACE_SESSIONS_DIR = "/home/agent/.omp/profiles/mc-agent/agent/sessions"
#: Host folder of all copies, below ``~/.mc`` (mounted into the backend).
MIRROR_DIRNAME = "sealed-chats"
SESSIONS_DIRNAME = "omp-sessions"

MAX_DEPTH = 6
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_SYNC_BYTES = 16 * 1024 * 1024
MAX_FILES = 20_000
#: The bytes before an append offset both sides compare.
TAIL_BYTES = 256
SUFFIXES = (".jsonl", ".json")
#: One path part: what omp and the chat daemon write (cwd folders like
#: ``--work--``, ``.mc``, ``chats``, uuids, ``<ts>_<uuid>.jsonl``).
PART_RE = re.compile(r"\A[A-Za-z0-9_@+=,.-]{1,200}\Z")

HOT_INTERVAL_S = 1.0
COLD_INTERVAL_S = 30.0
HOT_FOR_S = 180.0
EXEC_TIMEOUT_S = 20.0

#: The read side, run in the place as its agent user with ``python3 -I -S``
#: (stdlib only, no site, no current folder on the path). Reads the host's
#: manifest from stdin, prints one JSON document.
PLACE_SCRIPT = r'''
import base64, hashlib, json, os, re, stat, sys
req = json.loads(sys.stdin.read() or "{}")
root = req["root"]; have = req.get("have") or {}
max_depth = int(req["max_depth"]); max_file = int(req["max_file"]); budget = int(req["max_bytes"])
tail_n = int(req["tail"]); max_files = int(req["max_files"])
part = re.compile(req["part_re"]); suffixes = tuple(req["suffixes"])
files, present, truncated, used = [], [], False, 0
def walk(d, rel, depth):
    global truncated, used
    try:
        entries = sorted(os.scandir(d), key=lambda e: e.name)
    except OSError:
        return
    for e in entries:
        if not part.match(e.name) or e.name in (".", ".."):
            continue
        r = rel + "/" + e.name if rel else e.name
        try:
            st = e.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode):
            if depth < max_depth:
                walk(e.path, r, depth + 1)
            continue
        if not stat.S_ISREG(st.st_mode) or not e.name.endswith(suffixes) or st.st_size > max_file:
            continue
        if len(present) >= max_files:
            truncated = True
            return
        present.append(r)
        h = have.get(r)
        if h and h[0] == st.st_size and h[1] == st.st_mtime_ns:
            continue
        try:
            fd = os.open(e.path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            continue
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                continue
            size = min(fst.st_size, max_file)
            off = 0
            if h and r.endswith(".jsonl") and h[0] < size and h[0] > 0:
                start = max(0, h[0] - tail_n)
                os.lseek(fd, start, 0)
                if hashlib.sha256(os.read(fd, h[0] - start)).hexdigest() == h[2]:
                    off = h[0]
            if used + (size - off) > budget and files:
                truncated = True
                continue
            os.lseek(fd, off, 0)
            chunks, left = [], size - off
            while left > 0:
                b = os.read(fd, min(left, 1 << 20))
                if not b:
                    break
                chunks.append(b); left -= len(b)
            data = b"".join(chunks)
            used += len(data)
            files.append({"p": r, "off": off, "mtime_ns": fst.st_mtime_ns,
                          "data": base64.b64encode(data).decode("ascii")})
        finally:
            os.close(fd)
walk(root, "", 0)
sys.stdout.write(json.dumps({"files": files, "present": present, "truncated": truncated}))
'''


class MirrorError(Exception):
    """The copy could not be read (no container, docker error, bad answer)."""


Runner = Callable[[list[str], bytes], "subprocess.CompletedProcess[bytes]"]


def _default_runner(argv: list[str], stdin: bytes) -> "subprocess.CompletedProcess[bytes]":
    return subprocess.run(argv, input=stdin, capture_output=True, timeout=EXEC_TIMEOUT_S)


def mirror_root(slug: str) -> Path:
    """``~/.mc/sealed-chats/<slug>/omp-sessions`` on the host (the same
    absolute path inside the backend)."""
    from app.services import omp_chat  # its ``_host_home``: one place to point at the host

    if not slug or not PART_RE.match(slug) or slug in (".", ".."):
        raise ValueError("bad slug")
    return omp_chat._host_home() / ".mc" / MIRROR_DIRNAME / slug / SESSIONS_DIRNAME


def container_name(slug: str) -> str:
    return f"mc-sealed-{slug}"


def safe_rel(raw: Any) -> PurePosixPath | None:
    """``raw`` as a relative path the host may write, or ``None``."""
    if not isinstance(raw, str) or not raw or "\\" in raw or "\x00" in raw:
        return None
    rel = PurePosixPath(raw)
    if rel.is_absolute():
        return None
    parts = rel.parts
    if not parts or len(parts) > MAX_DEPTH + 1:
        return None
    if any(p in (".", "..") or not PART_RE.match(p) for p in parts):
        return None
    if not parts[-1].endswith(SUFFIXES):
        return None
    return rel


def _tail_hash(path: Path, size: int) -> str:
    start = max(0, size - TAIL_BYTES)
    with open(path, "rb") as fh:
        fh.seek(start)
        return hashlib.sha256(fh.read(size - start)).hexdigest()


def _no_link_below(root: Path, rel: PurePosixPath) -> bool:
    """True when no existing folder from ``root`` down to ``rel``'s parent
    is a link (the copy never makes one; a link there was put by someone
    else and is never written through)."""
    cur = root
    for part in rel.parts[:-1]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return True
        if not stat.S_ISDIR(st.st_mode):
            return False
    return True


def manifest(root: Path) -> dict[str, list]:
    """What the host copy holds: ``rel -> [size, mtime_ns, tail sha256]``."""
    out: dict[str, list] = {}
    if not root.is_dir() or root.is_symlink():
        return out
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            path = Path(dirpath) / name
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            rel = path.relative_to(root).as_posix()
            if safe_rel(rel) is None:
                continue
            try:
                out[rel] = [st.st_size, st.st_mtime_ns, _tail_hash(path, st.st_size)]
            except OSError:
                continue
    return out


@dataclass
class SyncResult:
    written: int = 0
    appended: int = 0
    removed: int = 0
    refused: int = 0
    bytes: int = 0
    truncated: bool = False
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def apply(root: Path, answer: Any) -> SyncResult:
    """Writes the place's answer into ``root``. Every name and size is
    checked here; anything off is refused and counted, never written."""
    res = SyncResult()
    if not isinstance(answer, dict) or not isinstance(answer.get("files"), list) \
            or not isinstance(answer.get("present"), list):
        raise MirrorError("bad_answer")
    if root.exists() and (root.is_symlink() or not root.is_dir()):
        raise MirrorError("mirror_root_not_a_folder")
    root.mkdir(parents=True, exist_ok=True)
    res.truncated = bool(answer.get("truncated"))
    present: set[str] = set()
    for raw in answer["present"][:MAX_FILES]:
        rel = safe_rel(raw)
        if rel is not None:
            present.add(rel.as_posix())
    total = 0
    for entry in answer["files"]:
        if not isinstance(entry, dict):
            res.refused += 1
            continue
        rel = safe_rel(entry.get("p"))
        off, mtime_ns, data_b64 = entry.get("off"), entry.get("mtime_ns"), entry.get("data")
        if (rel is None or not isinstance(off, int) or isinstance(off, bool) or off < 0
                or not isinstance(mtime_ns, int) or isinstance(mtime_ns, bool) or mtime_ns < 0
                or not isinstance(data_b64, str)):
            res.refused += 1
            continue
        try:
            data = base64.b64decode(data_b64, validate=True)
        except ValueError:
            res.refused += 1
            continue
        total += len(data)
        if off + len(data) > MAX_FILE_BYTES or total > MAX_SYNC_BYTES + MAX_FILE_BYTES:
            res.refused += 1
            continue
        if not _no_link_below(root, rel):
            res.refused += 1
            continue
        target = root / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if off == 0:
                tmp = target.parent / f".{target.name}.part"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o640)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, target)
                res.written += 1
            else:
                fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
                with os.fdopen(fd, "ab") as fh:
                    if os.fstat(fh.fileno()).st_size != off:
                        # The host copy moved under us: drop it, the next
                        # round copies the file whole.
                        fh.close()
                        target.unlink(missing_ok=True)
                        res.refused += 1
                        continue
                    fh.write(data)
                res.appended += 1
            os.utime(target, ns=(mtime_ns, mtime_ns), follow_symlinks=False)
            res.bytes += len(data)
        except OSError as exc:
            res.errors.append(f"{rel}: {exc.__class__.__name__}")
    # What the place no longer has goes here too (previews are volatile).
    if not res.truncated:
        for rel in list(manifest(root)):
            if rel not in present:
                try:
                    (root / rel).unlink()
                    res.removed += 1
                except OSError:
                    pass
    return res


def place_argv(slug: str) -> list[str]:
    return ["docker", "exec", "-i", "-u", "agent", container_name(slug),
            "python3", "-I", "-S", "-c", PLACE_SCRIPT]


def request_for(root: Path) -> bytes:
    return json.dumps({
        "root": PLACE_SESSIONS_DIR, "have": manifest(root), "max_depth": MAX_DEPTH,
        "max_file": MAX_FILE_BYTES, "max_bytes": MAX_SYNC_BYTES, "tail": TAIL_BYTES,
        "max_files": MAX_FILES, "part_re": PART_RE.pattern, "suffixes": list(SUFFIXES),
    }).encode("utf-8")


def sync(slug: str, *, run: Runner | None = None, root: Path | None = None) -> SyncResult:
    """One copy round for the place ``slug`` (blocking)."""
    root = root or mirror_root(slug)
    try:
        proc = (run or _default_runner)(place_argv(slug), request_for(root))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MirrorError(f"exec: {exc.__class__.__name__}") from exc
    if proc.returncode != 0:
        raise MirrorError(f"exec rc={proc.returncode}")
    try:
        answer = json.loads(proc.stdout.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise MirrorError("bad_answer") from exc
    return apply(root, answer)


def drop(slug: str) -> bool:
    """Removes the host copy of ``slug`` (remove / unseal). True when gone."""
    try:
        base = mirror_root(slug).parent
    except ValueError:
        return False
    if base.is_symlink():
        base.unlink()
        return True
    shutil.rmtree(base, ignore_errors=True)
    return not base.exists()


# ── when ────────────────────────────────────────────────────────────────────

_touched: dict[str, float] = {}
_last_sync: dict[str, float] = {}
_locks: dict[str, asyncio.Lock] = {}


def touch(slug: str) -> None:
    """MC talked to the place's daemon: copy often for a while."""
    _touched[slug] = time.monotonic()


def _lock(slug: str) -> asyncio.Lock:
    lock = _locks.get(slug)
    if lock is None:
        lock = _locks[slug] = asyncio.Lock()
    return lock


def is_sealed_place(agent: Any) -> bool:
    return bool(getattr(agent, "sealed", False) is True and getattr(agent, "slug", None))


async def refresh(agent: Any, *, max_age: float = HOT_INTERVAL_S) -> SyncResult | None:
    """Copies ``agent``'s chat now unless a copy is younger than
    ``max_age``. ``None`` for anything that is not a sealed place, or when
    the place cannot be read (logged, never raised: a stopped place keeps
    its last copy)."""
    if not is_sealed_place(agent):
        return None
    slug = agent.slug
    touch(slug)
    async with _lock(slug):
        if time.monotonic() - _last_sync.get(slug, 0.0) < max_age:
            return None
        try:
            result = await asyncio.to_thread(sync, slug)
        except (MirrorError, ValueError) as exc:
            logger.debug("sealed chat copy of %s skipped: %s", slug, exc)
            return None
        finally:
            _last_sync[slug] = time.monotonic()
    if result.refused or result.errors:
        logger.warning("sealed chat copy of %s: %s", slug, result.as_dict())
    return result


def _watched_agent_ids() -> set[str]:
    try:
        from app.services.transcript_chat import tailer_manager
    except Exception:  # noqa: BLE001
        return set()
    return {str(k) for k, n in getattr(tailer_manager, "_refcounts", {}).items() if n > 0}


def due(agent: Any, now: float, watched: set[str]) -> bool:
    slug = agent.slug
    hot = str(agent.id) in watched or now - _touched.get(slug, -1e9) < HOT_FOR_S
    interval = HOT_INTERVAL_S if hot else COLD_INTERVAL_S
    return now - _last_sync.get(slug, -1e9) >= interval


async def mirror_loop() -> None:  # pragma: no cover - lifespan
    """Lifespan task: copies every provisioned sealed place, often while its
    chat is in use, rarely otherwise."""
    from sqlmodel import select
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.database import engine
    from app.models.agent import Agent

    rows: list[Any] = []
    rows_at = -1e9
    while True:
        try:
            now = time.monotonic()
            if now - rows_at > COLD_INTERVAL_S:
                async with AsyncSession(engine, expire_on_commit=False) as session:
                    rows = list((await session.exec(
                        select(Agent).where(Agent.sealed == True)  # noqa: E712
                        .where(Agent.provision_status == "provisioned")
                        .where(Agent.archived_at.is_(None))  # type: ignore[union-attr]
                    )).all())
                rows_at = now
            watched = _watched_agent_ids()
            for agent in rows:
                if is_sealed_place(agent) and due(agent, time.monotonic(), watched):
                    await refresh(agent, max_age=0.0)
        except asyncio.CancelledError:
            raise
        except Exception:  # never take the backend down
            logger.exception("sealed chat copy loop failed")
        await asyncio.sleep(HOT_INTERVAL_S)
