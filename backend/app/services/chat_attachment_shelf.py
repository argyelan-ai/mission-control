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
import json
import os
import shutil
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
    name = name.strip().lstrip(".").strip() or "file"
    return name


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


def line(shelf: Shelf, ref: ReferenceFile) -> str:
    """The line of one file. The same file gives the same bytes every time."""
    mime = ref.mime or "application/octet-stream"
    return f"{OPENING}{seen_path(shelf, ref)} | name {quoted(ref.original_name)} | {mime} | {_size(ref.size)} | {_SAYS}]"


def is_line(text: str) -> bool:
    """A line MC adds for a file, the old one or this one."""
    text = text.strip()
    return text.endswith("]") and (text.startswith(OPENING) or text.startswith("[Anhang: "))


# -- the copies --------------------------------------------------------------


class Missing(Exception):
    """The stored file is gone or cannot be read."""


def _source(ref: ReferenceFile) -> str:
    root = os.path.realpath(references_root())
    path = os.path.realpath(os.path.join(root, ref.rel_path))
    if not path.startswith(root + os.sep) or not os.path.isfile(path) or not os.access(path, os.R_OK):
        raise Missing(str(ref.id))
    return path


def _put(shelf: Shelf, ref: ReferenceFile) -> None:
    source = _source(ref)
    folder = shelf.host / str(ref.id)
    target = folder / disk_name(ref.original_name)
    try:
        if target.is_file() and not target.is_symlink() and target.stat().st_size == os.path.getsize(source):
            return  # a repeat of the same message: it is there
        folder.mkdir(parents=True, exist_ok=True)
        part = folder / f".{uuid.uuid4().hex}.part"
        try:
            shutil.copyfile(source, part)  # a copy, never a link: what the agent changes is its own
            os.chmod(part, 0o644)
            os.replace(part, target)
        finally:
            part.unlink(missing_ok=True)
    except OSError as exc:
        raise Missing(str(ref.id)) from exc


async def put(shelf: Shelf, refs: Iterable[ReferenceFile]) -> None:
    """Every file where the agent reads it, before the message leaves.
    :class:`Missing` when one of them cannot be put there."""
    refs = list(refs)
    await asyncio.to_thread(lambda: [_put(shelf, ref) for ref in refs])


def take_away(agent: Any, file_ids: Iterable[uuid.UUID]) -> None:
    """The copies of these files go. Never raises: a copy that stays harms
    nobody but the disk."""
    shelf = shelf_of(agent)
    if shelf is None:
        return
    for file_id in file_ids:
        folder = shelf.host / str(file_id)
        if folder.is_dir() and not folder.is_symlink():
            shutil.rmtree(folder, ignore_errors=True)
