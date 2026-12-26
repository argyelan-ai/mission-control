"""Disk limits of the places (ADR-121 §7), in one spot for the install
(§8) now and the disk guard (P7) later.

- no place starts and no install runs below ``HOST_FREE_MIN_BYTES`` free on
  the host (the disk under ``~/.mc``) or ``DOCKER_FREE_MIN_BYTES`` free in
  Docker (what a place's root file system sees);
- one place's writable layer (its programs) may not grow past
  ``LAYER_MAX_BYTES``.

:func:`problem` reads all three through the caller's Docker runner and
answers the first that is off, or ``None``. A value that cannot be read is a
problem too (``disk_unknown``): a check that cannot see is no check.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Awaitable, Callable

HOST_FREE_MIN_BYTES = 30 * 10**9
DOCKER_FREE_MIN_BYTES = 10 * 10**9
LAYER_MAX_BYTES = 5 * 10**9

HOST_LOW = "host_disk_low"
DOCKER_LOW = "docker_disk_low"
LAYER_OVER = "layer_over_limit"
UNKNOWN = "disk_unknown"


def host_free(path: Path) -> int:
    """Free bytes where ``path`` is, or will be: a folder that is not there
    yet (the first place of an installation) counts as its nearest parent."""
    there = next(p for p in (path, *path.parents) if p.exists())
    return shutil.disk_usage(there).free


def start_problem(host_path: Path, docker_path: Path = Path("/"), *,
                  free: Callable[[Path], int] = host_free) -> str | None:
    """The disk limit that keeps a place from starting, or None.

    ``host_path``: the host folder under ``~/.mc``. ``docker_path``: MC's own
    ``/``: MC's backend and worker run in containers of the same Docker, so
    their own ``/`` shows Docker's free space. A value that cannot be read is
    ``disk_unknown``. Blocking and quick: call it through ``asyncio.to_thread``.
    """
    try:
        if free(host_path) < HOST_FREE_MIN_BYTES:
            return HOST_LOW
        if free(docker_path) < DOCKER_FREE_MIN_BYTES:
            return DOCKER_LOW
    except OSError:
        return UNKNOWN
    return None


def _int(text: str) -> int | None:
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    return int(lines[-1]) if lines and lines[-1].isdigit() else None


async def problem(docker: Callable[[list[str]], Awaitable], container: str, host_path: Path,
                  *, free: Callable[[Path], int] = host_free) -> str | None:
    """The first limit that is passed for ``container``, or None."""
    try:
        if free(host_path) < HOST_FREE_MIN_BYTES:
            return HOST_LOW
    except OSError:
        return UNKNOWN
    ran = await docker(["exec", "-u", "0", container, "df", "-B1", "--output=avail", "/"])
    avail = _int(ran.stdout) if ran.returncode == 0 else None
    if avail is None:
        return UNKNOWN
    if avail < DOCKER_FREE_MIN_BYTES:
        return DOCKER_LOW
    ran = await docker(["container", "inspect", "--size", "-f", "{{.SizeRw}}", container])
    layer = _int(ran.stdout) if ran.returncode == 0 else None
    if layer is None:
        return UNKNOWN
    if layer > LAYER_MAX_BYTES:
        return LAYER_OVER
    return None
