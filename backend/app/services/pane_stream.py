"""Switch an agent's terminal stream on and off (live layer).

``tmux pipe-pane`` continuously writes everything that appears in a pane to a
file — push instead of polling. The file lives in the container under
``/home/agent/.claude``, and this directory is mounted onto the host for EVERY
agent container (verified live for claude, omp and kimi:
``~/.mc/agents/<slug>/claude-config`` → ``/home/agent/.claude``).

So the backend reads the stream with the same mechanism as a transcript:
byte offsets, file I/O in a thread, errors caught per pass. No new transport,
no extra service, no second WebSocket chain.

The stream is optional, the transcript is mandatory: if anything here fails,
the preview drops out — the chat itself must not notice.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
from pathlib import Path

logger = logging.getLogger("mc.pane_stream")

#: Root of the agent directories on the HOST. ``HOME_HOST`` is required:
#: inside the backend container ``~`` points to ``/home/mcuser``, but the
#: Docker daemon needs the host's path.
AGENTS_ROOT = Path(os.environ.get("HOME_HOST") or os.path.expanduser("~")) / ".mc" / "agents"

#: Im Container: /home/agent/.claude/<STREAM_FILENAME>
STREAM_FILENAME = ".mc-pane-stream.log"
CONTAINER_STREAM_PATH = f"/home/agent/.claude/{STREAM_FILENAME}"

_TIMEOUT_SECONDS = 10


def _slug(agent) -> str | None:
    slug = getattr(agent, "slug", None)
    if slug:
        return slug
    name = getattr(agent, "name", None)
    return name.lower().replace(" ", "-") if name else None


def stream_path_for(agent) -> Path | None:
    """Host path of the stream file — or None if this agent has none.

    Host agents (boss) do not run in a container with this mount; they have
    no stream and therefore no preview.
    """
    if getattr(agent, "agent_runtime", None) != "cli-bridge":
        return None
    slug = _slug(agent)
    if not slug:
        return None
    return AGENTS_ROOT / slug / "claude-config" / STREAM_FILENAME


def _container_slug(agent) -> str | None:
    """Slug of the agent container — or None for agents without a stream.

    Same rule as :func:`stream_path_for`: a host agent (boss) has no
    ``mc-agent-<slug>`` container; a ``docker exec`` there only ends in
    "No such container" in the log (check on 2026-11-21).
    """
    if stream_path_for(agent) is None:
        return None
    return _slug(agent)


def _docker_argv(slug: str, *tmux_args: str) -> list[str]:
    # Same env/user flags as capture_pane and agent_chat_input: a wrong
    # locale breaks multibyte characters.
    return [
        "docker", "exec", "-e", "LANG=C.UTF-8", "-u", "agent",
        f"mc-agent-{slug}",
        "tmux", *tmux_args,
    ]


def _run(argv: list[str]) -> bool:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 — Docker gone, timeout, all the same
        logger.warning("pane_stream: %s failed: %s", argv[:8], exc)
        return False
    if proc.returncode != 0:
        logger.warning("pane_stream: %s -> rc=%s %s", argv[:8], proc.returncode, proc.stderr.strip())
        return False
    return True


async def start(agent) -> Path | None:
    """Switch the stream on and return the host path.

    The file is truncated first: otherwise the first poll reads the leftovers
    of the last session as fresh text — the same mistake the transcript tailer
    made once (history presented as 'live').
    """
    path = stream_path_for(agent)
    slug = _slug(agent)
    if path is None or slug is None:
        return None

    def _prepare() -> bool:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"")
        except OSError as exc:
            logger.warning("pane_stream: %s not writable: %s", path, exc)
            return False
        return _run(_docker_argv(slug, "pipe-pane", "-t", f"{slug}:0", "-O", f"cat >> {CONTAINER_STREAM_PATH}"))

    ok = await asyncio.to_thread(_prepare)
    return path if ok else None


async def pane_size(agent) -> tuple[int, int]:
    """Width and height of the pane — or 80x24 if tmux does not answer.

    The emulator must be as wide as the real pane: with 80 columns every line
    of a 168-column pane broke off at character 80 (live gate 2026-09-01).
    An error is never fatal — the preview is then just narrow.
    """
    slug = _container_slug(agent)
    if slug is None:
        return 80, 24

    def _query() -> tuple[int, int]:
        argv = _docker_argv(slug, "display", "-p", "-t", f"{slug}:0", "#{pane_width}x#{pane_height}")
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=_TIMEOUT_SECONDS)
            width, height = proc.stdout.strip().split("x")
            cols, rows = int(width), int(height)
            if cols > 0 and rows > 0:
                return cols, rows
        except Exception as exc:  # noqa: BLE001 — Docker gone, timeout, garbage in stdout
            logger.warning("pane_stream: pane size of %s unknown: %s", slug, exc)
        return 80, 24

    return await asyncio.to_thread(_query)


async def stop(agent) -> None:
    """Switch the stream off.

    ``pipe-pane`` WITHOUT a command is the off switch. With a command a second
    writer would keep running and the file would grow without a viewer.
    """
    slug = _container_slug(agent)
    if slug is None:
        return
    await asyncio.to_thread(_run, _docker_argv(slug, "pipe-pane", "-t", f"{slug}:0"))


async def is_piping(agent) -> bool | None:
    """Is tmux currently writing to the stream file? True/False — or None if
    tmux does not answer.

    A container restart (runtime switch) brings a new tmux server, and it does
    not know the old one's ``pipe-pane`` anymore. The chat tailer then stayed
    on the last frame before the restart and showed the old history for every
    new question (2026-09-06, omp agent). ``#{pane_pipe}`` is tmux's own flag
    for this. No answer is NOT a verdict: a timeout must not clear the
    emulator.
    """
    slug = _container_slug(agent)
    if slug is None:
        return None

    def _query() -> bool | None:
        argv = _docker_argv(slug, "display", "-p", "-t", f"{slug}:0", "#{pane_pipe}")
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 — Docker gone, timeout
            logger.warning("pane_stream: pane_pipe of %s unknown: %s", slug, exc)
            return None
        out = proc.stdout.strip()
        if proc.returncode != 0 or out not in ("0", "1"):
            return None
        return out == "1"

    return await asyncio.to_thread(_query)


async def ensure(agent) -> Path | None:
    """Switch the stream back on if it has broken off.

    Returns the path if it was switched on again (the file is then truncated,
    the reader must start from the beginning) — otherwise None. If the stream
    is running or its state is unknown, nothing is touched: a second
    ``pipe-pane`` would restart the stream and truncate the file mid-read.
    """
    if await is_piping(agent) is False:
        return await start(agent)
    return None
