"""The Files and Computer menu of a chat with a computer of its own (ADR-121).

A chat's place has folders of its own below ``<place_root>/<id>/``; ``files``
is the one the operator sees in **Files** (``/workspace/files`` in the place)
and it outlives the place. Everything here reads that folder without following
a link at any part, and every refusal carries a code of
``docs/specs/chat-commands.md``.
"""
from __future__ import annotations

import asyncio
import mimetypes
import os
import stat
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote

import anyio
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role, require_role
from app.database import get_session, release_session
from app.routers.chat_commands import _CodedRoute, _no
from app.services import chat_record, places
from app.services.open_below import open_below

router = APIRouter(
    prefix="/api/v1/chat-record/chats/{chat_id}", tags=["chat-record"], route_class=_CodedRoute
)


#: What a browser may show by itself; everything else is only a download.
_SHOWN = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
#: Most files one listing answers with.
MAX_FILES = 500
#: Most folder entries one walk looks at.
MAX_SCAN = 5_000
#: Deepest folder level the walk enters below the files folder.
MAX_DEPTH = 12
_CHUNK = 64 * 1024

_ROOT_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _files_root(place_id: uuid.UUID) -> Path:
    return places.place_root() / str(place_id) / "files"


async def _seeing(
    chat_id: uuid.UUID,
    request: Request,
    current_user=Depends(require_role(Role.VIEWER)),
    session: AsyncSession = Depends(get_session),
) -> uuid.UUID:
    """Read access: any viewer who may see the chat, archived or not, and only
    while it has a computer. The request's connection goes back to the pool before the disk
    is read."""
    place_id = await _chat_place(session, current_user, chat_id, archived=True)
    await release_session(session, route=request.url.path)
    return place_id


async def _switching(
    chat_id: uuid.UUID,
    request: Request,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
) -> uuid.UUID:
    """Turning off and the GitHub switch: admins, on a chat they may see. The
    connection goes back to the pool before the manager is asked (a wait for
    the place's lock or Docker holds none)."""
    place_id = await _chat_place(session, current_user, chat_id)
    await release_session(session, route=request.url.path)
    return place_id


async def _chat_place(
    session: AsyncSession, user: Any, chat_id: uuid.UUID, *, archived: bool = False
) -> uuid.UUID:
    if not chat_record.enabled():
        raise _no("chat_record_disabled")
    chat = await chat_record.get_chat(session, user, chat_id)
    if chat is None:
        raise _no("chat_gone")
    if chat.archived_at is not None and not archived:
        raise _no("chat_archived")
    if chat.place_id is None:
        raise _no("no_computer")
    return chat.place_id


def _answer(outcome: Any, *, on: bool | None = None) -> dict[str, Any]:
    status, reason = outcome.status, outcome.reason
    if status in ("done", "ready", "disabled"):
        return {} if on is None else {"on": on}
    if status == "gone":
        raise _no("chat_gone")
    if status == "waiting":
        raise _no("place_waiting", **({"working": outcome.working} if outcome.working is not None else {}))
    if status == "deferred":
        raise _no("place_deferred")
    if status == "failed":
        raise _no("place_failed", **({"why": reason} if reason else {}))
    if status == "refused":
        if reason == "locked":
            raise _no("agent_busy")
        if reason == "busy":
            raise _no("turn_running")
        if reason == "installing":
            raise _no("install_running")
        raise _no("place_deferred")
    raise _no("place_deferred")


@router.post("/computer/off")
async def turn_off_computer(place_id: uuid.UUID = Depends(_switching)) -> dict[str, Any]:
    """**Turn off now**: stop this chat's computer at once; its files and chat
    stay. Skipped: the watching check and an install; never a running turn
    (409 ``turn_running``)."""
    outcome = await places.manager().turn_off(place_id, operator=True, wait=False)
    return _answer(outcome)


class GithubBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    on: StrictBool


@router.post("/computer/github")
async def set_github_access(
    body: GithubBody, place_id: uuid.UUID = Depends(_switching)
) -> dict[str, Any]:
    """The chat's GitHub access switch; changing it renews the place at once.
    The same value changes nothing. 409 ``turn_running``, ``install_running``,
    ``place_deferred``."""
    outcome = await places.manager().set_github(place_id, body.on, wait=False)
    return _answer(outcome, on=body.on)


def _usable_name(name: str) -> bool:
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return not any(ord(char) < 32 or ord(char) == 127 for char in name)


def _walk_files(root: Path) -> tuple[list[dict[str, Any]], bool]:
    """Every regular file below ``root`` (relative POSIX paths), newest first,
    and whether the walk stopped early. Every folder is opened relative to the
    one before it with ``O_NOFOLLOW``; links, pipes and devices are skipped."""
    try:
        root_fd = os.open(root, _ROOT_FLAGS)
    except OSError:
        return [], False
    found: list[tuple[str, int, int]] = []
    scanned = 0
    truncated = False

    def walk(dir_fd: int, prefix: tuple[str, ...], depth: int) -> None:
        nonlocal scanned, truncated
        try:
            with os.scandir(dir_fd) as it:  # never more names than may be looked at: a place can make millions
                names = sorted(entry.name for entry in islice(it, MAX_SCAN + 1 - scanned))
        except OSError:
            return
        for name in names:
            if truncated:
                return
            scanned += 1
            if scanned > MAX_SCAN:
                truncated = True
                return
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                if not _usable_name(name):
                    continue
                if depth >= MAX_DEPTH:
                    truncated = True
                    continue
                try:
                    child = os.open(name, _ROOT_FLAGS, dir_fd=dir_fd)
                except OSError:
                    continue
                try:
                    walk(child, (*prefix, name), depth + 1)
                finally:
                    os.close(child)
            elif stat.S_ISREG(st.st_mode):
                if not _usable_name(name):
                    continue
                found.append(("/".join((*prefix, name)), st.st_size, st.st_mtime_ns))

    try:
        walk(root_fd, (), 0)
    finally:
        os.close(root_fd)

    found.sort(key=lambda row: (-row[2], row[0]))
    if len(found) > MAX_FILES:
        truncated = True
        found = found[:MAX_FILES]
    files = [
        {
            "path": path,
            "size": size,
            "modified": datetime.fromtimestamp(mtime_ns / 1_000_000_000, timezone.utc).isoformat(),
        }
        for path, size, mtime_ns in found
    ]
    return files, truncated


@router.get("/computer/files")
async def get_computer_files(place_id: uuid.UUID = Depends(_seeing)) -> dict[str, Any]:
    """Every file of this chat's own files folder (``/workspace/files``),
    newest first: ``{"files": [{"path", "size", "modified"}], "truncated"}``.
    A missing folder is an empty list. Links are never followed."""
    root = _files_root(place_id)
    files, truncated = await asyncio.to_thread(_walk_files, root)
    return {"files": files, "truncated": truncated}


def _path_parts(raw: str) -> list[str]:
    if not raw or raw.startswith("/") or "\x00" in raw:
        raise _no("file_unknown")
    parts = raw.split("/")
    if any(part in ("", ".", "..") or not _usable_name(part) for part in parts):
        raise _no("file_unknown")
    return parts


def _disposition(kind: str, name: str) -> str:
    fallback = "".join(c if 0x20 <= ord(c) < 0x7F and c not in '"\\' else "_" for c in name) or "file"
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


async def _read_from(handle: BinaryIO, length: int) -> AsyncIterator[bytes]:
    try:
        fd = handle.fileno()
        offset = 0
        while offset < length:
            chunk = await anyio.to_thread.run_sync(os.pread, fd, min(_CHUNK, length - offset), offset)
            if not chunk:
                break
            offset += len(chunk)
            yield chunk
    finally:
        handle.close()


@router.get("/computer/files/{path:path}")
async def get_computer_file(path: str, place_id: uuid.UUID = Depends(_seeing)):
    """One file of this chat's own files folder, read from the opened
    descriptor without following a link. Images are inline; everything else
    (SVG and HTML above all) is a download. 404 ``file_unknown`` for every
    other name, link, folder, pipe or device."""
    parts = _path_parts(path)
    files = _files_root(place_id)
    try:  # from the place's own folder, which only MC writes: ``files`` itself is no link either
        handle = await asyncio.to_thread(open_below, files.parent, files.joinpath(*parts))
    except (OSError, ValueError):
        raise _no("file_unknown") from None
    try:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise _no("file_unknown")
        name = parts[-1]
        guessed = mimetypes.guess_type(name)[0] or ""
        shown = guessed in _SHOWN
        headers = {
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Content-Disposition": _disposition("inline" if shown else "attachment", name),
            "Content-Length": str(st.st_size),
        }
        return StreamingResponse(
            _read_from(handle, st.st_size),
            media_type=guessed if shown else "application/octet-stream",
            headers=headers,
        )
    except BaseException:
        handle.close()
        raise
