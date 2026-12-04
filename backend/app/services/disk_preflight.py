"""Disk space preflight for build paths that run inside the backend process.

Why this exists (measured, 2026-09-16): the disk filled up. `docker system
df` showed 75.8 GB of build cache - Docker never cleans that up on its own.
`docker compose up --build` died in the middle of writing a layer with a raw
"no space left on device", after minutes of work, and the only clue
was the raw Docker error.

This module is the Python side of the same check that
``docker/shared/disk-preflight.sh`` does on the shell side. Both read
the same threshold from the same source (``build_min_free_gb`` /
``MC_BUILD_MIN_FREE_GB``) - two implementations that could drift apart
are exactly the bug class this project has had before;
hence the formula here, the formula there, but the same number and the same
direction (below == refuse).

Two rules:

* **Unreadable means unknown, not zero.** If the free space cannot be
  determined, the build continues (with a warning). A refusal based on
  an invented number would be worse than the problem it prevents.
* **An unknown value must not invent a number** - same rule as
  ``recipe_install._parse_free_gb``.
"""

from __future__ import annotations

import logging
import subprocess

from app.config import settings
from app.services import docker_gateway

logger = logging.getLogger("mc.disk_preflight")

# `df` must never hang the build. A hanging `df` (hanging NFS
# mount) would be worse than no preflight: the build could not have
# run anyway, but now the caller waits instead.
DF_TIMEOUT_S = 10.0


def parse_free_gb(df_output: str) -> float | None:
    """Free GB from ``df -Pk <path>``. None if unreadable.

    Takes the LAST line: ``df -Pk`` prints exactly one data line, but
    some filesystems append an extra line - and the last one is the
    one evaluated. ``parts[3]`` is `Avail` (POSIX column 4).
    """
    lines = [ln for ln in df_output.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    parts = lines[-1].split()
    if len(parts) < 4:
        return None
    try:
        return round(int(parts[3]) / (1024 * 1024), 1)
    except ValueError:
        return None


def free_gb(path: str = "/") -> float | None:
    """Free space in GB at ``path``, or None if unreadable.

    ``df -Pk`` is POSIX - ``df -h --output=avail`` is GNU-only and dies on
    BSD/macOS (same rationale as ``services/host_probe.py``).
    """
    try:
        proc = subprocess.run(
            ["df", "-Pk", path],
            capture_output=True,
            text=True,
            timeout=DF_TIMEOUT_S,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
        logger.warning("df -Pk %s could not be executed: %s", path, e)
        return None
    if proc.returncode != 0:
        logger.warning("df -Pk %s failed: %s", path, proc.stderr[:200])
        return None
    return parse_free_gb(proc.stdout)


def build_preflight_error(path: str = "/") -> str | None:
    """Message for the operator, or None if building is allowed.

    Same contract pattern as ``docker_agent_sync.compose_preflight_error``:
    a string means "do not build, show this", None means "go on".
    """
    minimum = settings.build_min_free_gb
    available = free_gb(path)

    if available is None:
        # Unknown is not zero - see module docstring.
        logger.warning(
            "Disk space at %s not readable - build continues (check skipped)",
            path,
        )
        return None

    if available < minimum:
        # The keep bound comes from settings, not a literal: the operator edits
        # BUILD_CACHE_KEEP_GB, and a hardcoded number here would start advising
        # a prune that contradicts their own configuration — the same
        # config-drift bug the watchdog note is tested against.
        keep = settings.build_cache_keep_gb
        return (
            f"Not enough disk space: {available} GB free at {path}, "
            f"{minimum} GB needed (threshold BUILD_MIN_FREE_GB). "
            "A build without space dies in the middle of writing a layer with a "
            "raw \"no space left on device\". "
            f"Fix: docker builder prune --keep-storage {keep}g, "
            "or lower the threshold (BUILD_MIN_FREE_GB in .env)."
        )

    logger.debug("Disk space preflight: %.1f GB free (threshold %d GB)", available, minimum)
    return None


def build_cache_cleanup() -> None:
    """Trim the build cache below the ceiling after a SUCCESSFUL build.

    Only call after success: a cache wipe after a FAILED build
    destroys exactly the layer cache the retry needs.

    Never raises - a cache problem after a green build is not a build failure,
    and turning it into one would fail a build that has already
    produced its image.
    """
    keep = settings.build_cache_keep_gb
    try:
        proc = docker_gateway.run(
            ["builder", "prune", "--force", "--keep-storage", f"{keep}g"],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except Exception as e:  # noqa: BLE001 — best-effort, see docstring
        logger.warning("Build cache cleanup failed: %s", e)
        return
    if proc.returncode != 0:
        logger.warning("docker builder prune failed: %s", proc.stderr[:200])
    else:
        logger.info("Build cache limited to %d GB", keep)
