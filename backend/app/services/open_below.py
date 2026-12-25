"""Open a file below a folder MC chose, without following a link on the way.

The folders below an agent's sessions tree are written by its container
(ADR-121 §7). A link at any part of a path — the file itself, or a folder on
the way, maybe swapped in after a lookup — is refused instead of followed.
"""
from __future__ import annotations

import errno
import io
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)


def open_below(root: Path, path: Path) -> BinaryIO:
    """Open ``path`` for reading below ``root``, part by part relative to the
    folder opened before it, ``O_NOFOLLOW`` at every part. Anything that is
    not a regular file is refused (``O_NONBLOCK``, so a pipe never hangs).
    Raises ``OSError``; a link, a non-regular file or a missing name is
    ``FileNotFoundError``, so a caller treats it like a missing file."""
    try:
        parts = path.relative_to(root).parts
    except ValueError as exc:
        raise FileNotFoundError(errno.ENOENT, "not below the root", str(path)) from exc
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise FileNotFoundError(errno.ENOENT, "not a file below the root", str(path))
    dir_fd = -1
    try:
        dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
        for part in parts[:-1]:
            try:
                nxt = os.open(part, _DIR, dir_fd=dir_fd)
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    raise FileNotFoundError(errno.ENOENT, "no such file", str(path)) from exc
                raise
            os.close(dir_fd)
            dir_fd = nxt
        try:
            fd = os.open(parts[-1], _FILE, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise FileNotFoundError(errno.ENOENT, "no such file", str(path)) from exc
            raise
    finally:
        if dir_fd != -1:
            os.close(dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise FileNotFoundError(errno.ENOENT, "no regular file", str(path))
        os.set_blocking(fd, True)
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def linked_below(root: Path, path: Path) -> bool:
    """True when ``path`` or a folder between ``root`` and it is a link."""
    try:
        rel = path.relative_to(root)
    except ValueError:
        return True
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


@dataclass
class _Opened:
    path: Path
    st: os.stat_result
    fh: Any

    def close(self) -> None:
        try:
            self.fh.close()
        except OSError:
            pass


def open_pinned(
    root: Path, path: Path, identity: tuple[int, int] | None = None, *, binary: bool = False
) -> _Opened | None:
    """Open ``path`` (inside ``root``) read-only, or ``None`` — the caller
    then skips the file, never falls back to a plain ``open()``.

    Spec A S3, two locks:

    * **No symlink anywhere below ``root``.** :func:`open_below` walks the
      path one part at a time with ``O_NOFOLLOW`` relative to the folder
      opened before it (``dir_fd``). ``O_NOFOLLOW`` alone guards only the
      LAST part — an agent's sandbox could swap ``.mc/`` or its cwd folder
      for a symlink after the path was checked, and a plain open would go
      through it. A path that is not lexically inside ``root`` is refused.
    * **The file is the one discovery saw.** With ``identity`` (the
      ``(st_dev, st_ino)`` of discovery's ``lstat``, :class:`TaskFile`) the
      opened file's ``fstat`` must match it. It is never compared with a
      fresh ``lstat``: that would run after a swap too and agree with it.

    ``O_NONBLOCK`` on the last open: a FIFO swapped in can never hang the
    worker thread (it is then refused as "not a regular file")."""
    try:
        fh = open_below(root, path)
    except OSError:
        return None
    try:
        st = os.fstat(fh.fileno())
        if identity is not None and (st.st_dev, st.st_ino) != identity:
            fh.close()
            return None
        out = fh if binary else io.TextIOWrapper(fh, encoding="utf-8", errors="replace")
    except OSError:
        try:
            fh.close()
        except OSError:
            pass
        return None
    return _Opened(path=path, st=st, fh=out)
