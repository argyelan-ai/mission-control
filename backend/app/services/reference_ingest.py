"""Storage core for reference files (ADR-053) — shared by every ingest path.

The HTTP upload (routers/references.py), the Slack file ingest
(services/slack_file_ingest.py) and the chat attachment endpoint
(routers/agent_chat.py) accept the same kind of file and must apply the same
rules: size cap, path-traversal guard, sha16-prefixed filename, atomic write,
row + file-index upsert. This module is that ONE implementation; the callers
keep only what is genuinely theirs (HTTP status codes vs. Slack replies).

Two hurdles can be adjusted per caller, because they are policy and not
security: the MIME allowlist (``allowed_mimes``) and the cap of 20
files per target (``max_files``). The default is the strict one - a caller
that passes nothing gets the behaviour of the References upload and Slack
ingest unchanged. The chat turns both off (operator decision 19.08.2026:
"all file types, all agents"); that is not dangerous, because
``fs_service.read_stream`` always serves active content as a download,
never inline (the reason the allowlist exists at all
- review finding M1).

Ownership: exactly one of task/project/agent. Task/project references reach
the agent via the dispatch directive; agent-bound references (a file dropped
top-level in the team chat) reach him as a thread message carrying the
absolute path — same 1:1 ~/.mc mount either way.
"""
from __future__ import annotations

import hashlib
import logging
import os

from sqlalchemy import text
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.reference_file import ReferenceFile
from app.services.fs_roots import mc_home

logger = logging.getLogger("mc.reference_ingest")

# NO text/html and NO image/svg+xml: the browsable Files root serves
# content inline with the extension MIME - active content would be stored XSS
# in the app origin (review finding M1).
ALLOWED_MIMES = {
    "image/png", "image/jpeg", "image/webp", "image/gif",
    "application/pdf", "text/plain", "text/markdown", "text/csv",
    "application/json", "application/zip",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",   # xlsx
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",  # docx
}
MAX_BYTES = 25 * 1024 * 1024  # 25 MB
MAX_FILES_PER_ENTITY = 20

# Extensions for which the UI shows a real preview instead of a card.
IMAGE_EXTENSIONS = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".heif", ".bmp", ".avif"}
)


class ReferenceIngestError(Exception):
    """One human-readable reason why a file was not taken. The message is
    written for the operator (HTTP detail / Slack reply), not for the log."""


class ReferenceOwnerGoneError(ReferenceIngestError):
    """The place the file was to be filed by is gone (ADR-121): its chat was
    purged while the file came in. Nothing was written."""


async def hold_place(session: AsyncSession, place_id) -> bool:
    """The place's row, held until the commit so that it is not deleted
    meanwhile (``FOR KEY SHARE``: what a foreign key to it takes, so its
    delete waits, ``PlaceManager.delete``). Taken before any file lock or
    file row lock: the delete takes them in that order too. ``False``: it is
    gone."""
    from app.models.chat_place import ChatPlace

    query = select(ChatPlace.id).where(ChatPlace.id == place_id)
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        query = query.with_for_update(read=True, key_share=True)
    return (await session.exec(query)).first() is not None


class ReferenceTooLargeError(ReferenceIngestError):
    """The file exceeds ``max_bytes``.

    Own class, because this is the only reason the caller has to treat
    differently (HTTP 413 instead of 422). Previously the router decided this by
    searching the message text - rewording it would have flipped
    the status silently."""


def is_image_reference(filename: str) -> bool:
    """Whether the UI should try an image preview. Extension, not MIME: the
    browser supplies the MIME, the extension is in the name - and that is also
    what the frontend goes by when reading back from the transcript
    (frontend-v2/src/components/chat/attachments.ts)."""
    return os.path.splitext(filename or "")[1].lower() in IMAGE_EXTENSIONS


def references_root() -> str:
    return str(mc_home() / "references")


def serialize_reference(ref: ReferenceFile) -> dict:
    return {
        **ref.model_dump(),
        # Absolute path, as agents (same ~/.mc mount) can read it.
        "abs_path": os.path.join(references_root(), ref.rel_path),
    }


async def lock_file(session: AsyncSession, rel_path: str) -> None:
    """Whoever writes or removes a file of the store holds this until its
    commit. The name on disk is made from the content, so two uploads can
    share one file: without the lock one could be removed at the moment the
    other counts on it."""
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:path, 0))"),
                              {"path": f"reference:{rel_path}"})


async def count_references(
    session: AsyncSession,
    *,
    task_id=None,
    project_id=None,
    agent_id=None,
    place_id=None,
) -> int:
    if task_id is not None:
        cond = ReferenceFile.task_id == task_id
    elif project_id is not None:
        cond = ReferenceFile.project_id == project_id
    elif place_id is not None:
        cond = ReferenceFile.place_id == place_id
    else:
        cond = ReferenceFile.agent_id == agent_id
    return len((await session.exec(select(ReferenceFile).where(cond))).all())


#: What a file system takes as one name is 255 bytes. In front of it stands
#: the checksum, behind it ``.part`` while it is written.
MAX_NAME_BYTES = 200


def _that_fits(name: str) -> str:
    """A longer name is cut before its ending: the beginning is what a person
    knows it by, the ending says what it is. In between a few signs made of
    the whole name: two that differ only behind the cut stay two."""
    whole = name.encode("utf-8", "replace")
    if len(whole) <= MAX_NAME_BYTES:
        return name
    stem, ext = os.path.splitext(name)
    if len(ext.encode("utf-8", "replace")) > 20:
        stem, ext = name, ""
    ext = f"~{hashlib.sha256(whole).hexdigest()[:8]}{ext}"
    room = MAX_NAME_BYTES - len(ext.encode("utf-8", "replace"))
    return (stem.encode("utf-8", "replace")[:room].decode("utf-8", "ignore").strip() or "file") + ext


async def store_reference(
    session: AsyncSession,
    *,
    contents: bytes,
    filename: str,
    mime: str | None,
    board_id=None,
    task_id=None,
    project_id=None,
    agent_id=None,
    place_id=None,
    note: str | None = None,
    uploaded_by: str = "user",
    max_bytes: int = MAX_BYTES,
    allowed_mimes: frozenset[str] | set[str] | None = ALLOWED_MIMES,
    max_files: int | None = MAX_FILES_PER_ENTITY,
) -> ReferenceFile:
    """Validate + write one reference file, commit its row, index it.

    Raises ``ReferenceIngestError`` with an operator-readable reason — "too
    large" as the ``ReferenceTooLargeError`` subclass, so a caller can map it
    to its own status without searching the message; never leaves a
    file on disk without its row (the write happens last before the commit).
    Exactly one of task_id/project_id/agent_id/place_id must be set — the
    caller resolved ownership, this function only refuses nonsense. A place
    (ADR-121): the files of a chat with a place of its own.

    ``allowed_mimes=None`` turns off the type check, ``max_files=None``
    the cap per target. Both are a deliberate caller decision; the
    default stays strict.
    """
    owners = [x for x in (task_id, project_id, agent_id, place_id) if x is not None]
    if len(owners) != 1:
        raise ReferenceIngestError(
            "Exactly one of task/project/agent/place must be set."
        )

    if allowed_mimes is not None and mime not in allowed_mimes:
        raise ReferenceIngestError(
            f"File type {mime or 'unknown'} is not accepted. Allowed: "
            "PNG/JPEG/WebP/GIF, PDF, TXT/MD/CSV/JSON, ZIP, XLSX, DOCX."
        )
    if len(contents) > max_bytes:
        raise ReferenceTooLargeError(
            f"File is {len(contents) // (1024 * 1024)} MB - references are "
            f"limited to {max_bytes // (1024 * 1024)} MB."
        )

    if max_files is not None:
        count = await count_references(
            session, task_id=task_id, project_id=project_id, agent_id=agent_id, place_id=place_id
        )
        if count >= max_files:
            raise ReferenceIngestError(
                f"Limit reached: max {max_files} references per target."
            )

    if place_id is not None and not await hold_place(session, place_id):
        raise ReferenceOwnerGoneError("The chat of this place is gone.")

    # Traversal guard on the RAW name, before basename (memory.py pitfall 6).
    raw_name = filename or "file"
    if ".." in raw_name or "/" in raw_name or "\\" in raw_name:
        raise ReferenceIngestError(f"Invalid file name: {raw_name!r}")
    # NUL bytes kill any open() further down with a ValueError (-> 500
    # instead of a message) - catch them here, not there.
    safe_orig = os.path.basename(raw_name).replace("\x00", "") or "file"

    safe_orig = _that_fits(safe_orig)

    if task_id is not None:
        kind, entity_id = "task", task_id
    elif project_id is not None:
        kind, entity_id = "project", project_id
    elif place_id is not None:
        kind, entity_id = "place", place_id
    else:
        kind, entity_id = "agent", agent_id

    rel_dir = os.path.join(kind, str(entity_id))
    file_dir = os.path.join(references_root(), rel_dir)
    os.makedirs(file_dir, exist_ok=True)

    sha = hashlib.sha256(contents).hexdigest()[:16]
    fname = f"{sha}-{safe_orig}"
    target = os.path.join(file_dir, fname)
    real_dir = os.path.realpath(file_dir)
    real_target = os.path.realpath(target)
    if not real_target.startswith(real_dir + os.sep):
        raise ReferenceIngestError("Path leaves the references root.")

    # Write next to the target file first, then rename: an abort in the middle
    # of writing (full disk, restart) must never leave a half file under
    # the target name - an agent reading it sees no
    # error, but a wrong result. os.replace is atomic on the same
    # filesystem.
    await lock_file(session, os.path.join(rel_dir, fname))
    tmp = f"{target}.part"
    try:
        with open(tmp, "wb") as f:
            f.write(contents)
        os.replace(tmp, target)
    except BaseException:
        # Never leave the fragment behind; otherwise it counts against the disk and
        # looks like a real attachment in the Files browser.
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

    ref = ReferenceFile(
        board_id=board_id,
        task_id=task_id,
        project_id=project_id,
        agent_id=agent_id,
        place_id=place_id,
        rel_path=os.path.join(rel_dir, fname),
        original_name=safe_orig,
        mime=mime,
        size=len(contents),
        note=(note or "").strip() or None,
        uploaded_by=uploaded_by,
    )
    session.add(ref)
    await session.flush()
    await session.refresh(ref)
    await session.commit()

    # Best-effort: straight into the Files index (instead of waiting for the walker).
    try:
        from app.services.file_indexer import _upsert
        await _upsert(
            session, "references", ref.rel_path,
            name=fname, is_directory=False, size=ref.size, mime=ref.mime,
            mtime=os.path.getmtime(target), task_id=task_id,
        )
        await session.commit()
    except Exception:  # noqa: BLE001
        logger.debug("Reference index upsert skipped", exc_info=True)

    return ref
