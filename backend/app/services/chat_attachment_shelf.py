"""Where a chat's agent finds the files of a message (ADR-119).

Every file of a message is copied to one short, fixed place inside the
agent's working folder, ``attachments/<file id>/<name>``, and the message
says where it lies, what it is called, its type and size, and that it can be
read there. One way for every type of file.

This is the only module that knows how a place's working folder looks from
MC and from the agent (:func:`shelf_of`). When each chat gets a place of its
own, that function changes; nothing that calls it does.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import stat
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from app.models.reference_file import ReferenceFile
from app.services.acp_chat_transport import headless_chat_kind
from app.services.fs_roots import mc_home
from app.services.reference_ingest import references_root

#: The folder inside the working folder.
FOLDER = "attachments"
#: What the line of a file begins with. The old line (``[Anhang: <path>]``)
#: stays readable everywhere it was read.
OPENING = "[Attachment: "
_SAYS = "the file lies at this path and is readable"
#: In a container the working folder is mounted here (compose_renderer:
#: ``~/.mc/workspaces/<slug>:/workspace``), and the chat session's cwd is it
#: (omp-bridge ``acp_chat.default_cwd``).
_CONTAINER_CWD = PurePosixPath("/workspace")


@dataclass(frozen=True)
class Shelf:
    """The attachments folder of one place: where MC writes, and the same
    folder as the agent sees it."""

    host: Path
    seen: PurePosixPath


def shelf_of(agent: Any) -> Shelf | None:
    """The folder of this agent's place, or ``None`` when MC cannot put a
    file where the agent reads (a sealed place has no folder of the Mac)."""
    kind = headless_chat_kind(agent)
    place_id = getattr(agent, "place_id", None)
    if place_id is not None:
        # A chat's own place (ADR-121 §7): its working folder, mounted at
        # /workspace; written without following a link (:func:`_open_shelf`).
        if kind != "acp-docker":
            return None
        from app.services.places import place_root

        return Shelf(place_root() / str(place_id) / "work" / FOLDER, _CONTAINER_CWD / FOLDER)
    slug = getattr(agent, "slug", None)
    if kind is None or not slug or os.sep in slug or slug in (".", ".."):
        return None
    host = mc_home() / "workspaces" / slug / FOLDER
    if kind == "acp-docker":
        if getattr(agent, "sealed", False) is True:
            return None
        return Shelf(host, _CONTAINER_CWD / FOLDER)
    if kind == "acp-http":  # on the Mac itself: the same folder by the same path
        return Shelf(host, PurePosixPath(str(host)))
    return None


# -- names ------------------------------------------------------------------

#: Kept out of a name on disk: what ends a line, leaves a folder or reads as
#: the line's own marks.
_OUT = frozenset('/\\|[]"')


def _breaks(ch: str) -> bool:
    return unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") or len(f"a{ch}b".splitlines()) > 1


def disk_name(original: str) -> str:
    """The name of the copy: the original as far as it is harmless. Never a
    folder, never hidden, never empty, on one line."""
    name = "".join("_" if ch in _OUT or _breaks(ch) else ch for ch in unicodedata.normalize("NFC", original))
    while name != (kept := name.strip().lstrip(".")):  # ". ." and ".. .." too: never "." or ".."
        name = kept
    return name or "file"


def quoted(original: str) -> str:
    """The original name in double quotes, on one line whatever it holds."""
    out = json.dumps(original, ensure_ascii=False)[1:-1]
    return '"' + "".join(json.dumps(ch)[1:-1] if _breaks(ch) else ch for ch in out) + '"'


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} bytes"
    for unit, factor in (("KB", 1024), ("MB", 1024 ** 2), ("GB", 1024 ** 3)):
        if n < factor * 1024 or unit == "GB":
            return f"{n / factor:.1f} {unit} ({n} bytes)"
    return f"{n} bytes"  # pragma: no cover


# -- the line ----------------------------------------------------------------


def seen_path(shelf: Shelf, ref: ReferenceFile) -> PurePosixPath:
    return shelf.seen / str(ref.id) / disk_name(ref.original_name)


#: A type as RFC 6838 writes one, nothing behind it. The type comes from the
#: browser's upload header: anything else could end the line or forge one.
_TYPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}")


def kind(mime: str | None) -> str:
    return mime if isinstance(mime, str) and _TYPE.fullmatch(mime) else "application/octet-stream"


def line(shelf: Shelf, ref: ReferenceFile) -> str:
    """The line of one file. The same file gives the same bytes every time."""
    mime = kind(ref.mime)
    return f"{OPENING}{seen_path(shelf, ref)} | name {quoted(ref.original_name)} | {mime} | {_size(ref.size)} | {_SAYS}]"


def is_line(text: str) -> bool:
    """A line MC adds for a file, the old one or this one."""
    text = text.strip()
    return text.endswith("]") and (text.startswith(OPENING) or text.startswith("[Anhang: "))


# -- the copies --------------------------------------------------------------
#
# The working folder is the agent's: it can put a link where MC writes. So no
# folder below it is followed when it is a link, and every step goes from
# the folder opened before it (``dir_fd``), never by a path.


class Missing(Exception):
    """The stored file is gone or cannot be read."""


class NotDelivered(Exception):
    """The file is there, but its copy cannot be made (a full disk, something
    of the agent's at its name)."""


_NOFOLLOW_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _source(ref: ReferenceFile) -> str:
    root = os.path.realpath(references_root())
    path = os.path.realpath(os.path.join(root, ref.rel_path))
    if not path.startswith(root + os.sep) or not os.path.isfile(path) or not os.access(path, os.R_OK):
        raise Missing(str(ref.id))
    return path


def first_bytes(ref: ReferenceFile, count: int = 16) -> bytes:
    """The beginning of the file MC keeps, empty when it is not there (that
    is said when it is put on the shelf)."""
    try:
        with open(_source(ref), "rb") as stored:
            return stored.read(count)
    except (Missing, OSError):
        return b""


def _folder(parent: int, name: str, *, make: bool) -> int:
    """The folder ``name`` in ``parent``, never through a link."""
    if make:
        try:
            os.mkdir(name, 0o755, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(name, _NOFOLLOW_DIR, dir_fd=parent)
    if make:
        os.chmod(fd, 0o755)  # readable for the agent, whatever MC's umask is
    return fd


def _open_shelf(shelf: Shelf, *, make: bool) -> int:
    """The attachments folder itself. Its parent, the working folder, is
    the place's mount and is MC's to make."""
    if make:
        shelf.host.parent.mkdir(parents=True, exist_ok=True)
    top = os.open(shelf.host.parent, _NOFOLLOW_DIR)
    try:
        return _folder(top, shelf.host.name, make=make)
    finally:
        os.close(top)


def _put(shelf: Shelf, ref: ReferenceFile) -> bool:
    """``True`` when this call made the copy."""
    source = _source(ref)
    name = disk_name(ref.original_name)
    try:
        attachments = _open_shelf(shelf, make=True)
        try:
            folder = _folder(attachments, str(ref.id), make=True)
        finally:
            os.close(attachments)
        try:
            try:
                there = os.stat(name, dir_fd=folder, follow_symlinks=False)
            except FileNotFoundError:
                there = None
            if there is not None and stat.S_ISREG(there.st_mode):
                return False  # there already: what the agent changed in it is its own
            if there is not None:
                raise IsADirectoryError(name)  # something else of the agent's: never replaced
            part = f".{uuid.uuid4().hex}.part"
            out = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=folder)
            os.fchmod(out, 0o644)
            try:
                with open(source, "rb") as src, os.fdopen(out, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                os.replace(part, name, src_dir_fd=folder, dst_dir_fd=folder)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(part, dir_fd=folder)
        finally:
            os.close(folder)
        return True
    except OSError as exc:
        raise NotDelivered(str(ref.id)) from exc


async def put(shelf: Shelf, refs: Iterable[ReferenceFile]) -> list[uuid.UUID]:
    """Every file where the agent reads it, before the message leaves; the
    files whose copy this call made. :class:`Missing` or
    :class:`NotDelivered` when one cannot be put there: then the copies this
    call made are gone again, and only those."""
    refs = list(refs)

    def run() -> list[uuid.UUID]:
        made = []
        try:
            for ref in refs:
                if _put(shelf, ref):
                    made.append(ref.id)
        except (Missing, NotDelivered):
            _take(shelf, made)
            raise
        return made

    return await asyncio.to_thread(run)


def take_back(shelf: Shelf, file_ids: Iterable[uuid.UUID]) -> None:
    """The copies one call made, when its message is not kept after all."""
    _take(shelf, list(file_ids))


def _take(shelf: Shelf, file_ids: Iterable[uuid.UUID]) -> None:
    try:
        attachments = _open_shelf(shelf, make=False)
    except OSError:
        return  # no folder, or a link in its place: nothing of MC's there
    try:
        for file_id in file_ids:
            with contextlib.suppress(OSError):
                shutil.rmtree(str(file_id), dir_fd=attachments)  # never follows a link
    finally:
        os.close(attachments)


def _any_shelf(agent: Any) -> Shelf | None:
    """Where this agent's copies may lie, also when its place cannot take
    files any more (another harness now): only to take them away."""
    if getattr(agent, "place_id", None) is not None:
        return shelf_of(agent)
    slug = getattr(agent, "slug", None)
    if not slug or os.sep in slug or slug in (".", ".."):
        return None
    return shelf_of(agent) or Shelf(mc_home() / "workspaces" / slug / FOLDER, _CONTAINER_CWD / FOLDER)


def take_away(agent: Any, file_ids: Iterable[uuid.UUID]) -> None:
    """The copies of these files go. Never raises: a copy that stays harms
    nobody but the disk."""
    shelf = _any_shelf(agent)
    if shelf is not None:
        _take(shelf, list(file_ids))
