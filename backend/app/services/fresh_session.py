"""Fresh session for which no file exists yet.

Finding 01.09.2026, measured live on the omp agent: omp does NOT create a new
session file on ``/new``. The terminal immediately shows
``✔ New session started``, but nothing happens on disk - the file
only appears with the first message of the new session. Until then the
OLD file is the newest, ``find_active_session`` keeps returning it, and the
chat showed the old history as if nothing had happened (operator finding:
"omp does not handle /new correctly and does not clear the chat history").

Claude Code does not have this problem: its ``/clear`` writes an
entry into a NEW file, the rollover happens on its own.

This module keeps, per agent, the moment from which a fresh session applies.
It is set by the live tailer when the marker newly appears in the terminal
(``transcript_chat``); it is read by the history route - which has to
answer empty as long as only older files exist, otherwise the
refetch after ``session_changed`` immediately brings back the old history.

Deliberately in process memory: the gap is short (until the first message)
and a backend restart in exactly this gap at worst shows the
old history once more - involving the database for this would be
disproportionate.
"""

from __future__ import annotations

import time
from pathlib import Path

_marks: dict[str, float] = {}


def mark(agent_id: str, at: float | None = None) -> None:
    """From ``at`` (Unix seconds, default: now) a fresh session applies
    for this agent."""
    _marks[str(agent_id)] = time.time() if at is None else at


def is_stale(agent_id: str, session_path: Path) -> bool:
    """Does this file belong to the OLD conversation before the mark?

    A file written after the mark IS the new session -
    it consumes the mark, from then on the disk alone decides again.
    """
    marked_at = _marks.get(str(agent_id))
    if marked_at is None:
        return False
    try:
        mtime = session_path.stat().st_mtime
    except OSError:
        return False
    if mtime >= marked_at:
        _marks.pop(str(agent_id), None)
        return False
    return True


def marked_at(agent_id: str) -> float | None:
    return _marks.get(str(agent_id))


def reset_for_tests() -> None:
    _marks.clear()
