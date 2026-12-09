"""Fresh session without a file — the ``/new`` case with omp.

Finding 2026-09-01 (operator, re-measured live on ``the omp agent``): omp
does NOT create a new session file on ``/new``; that only appears with the
first message. Until then the OLD file is the newest on disk —
``find_active_session`` returns it, and the chat keeps showing the old history,
although ``✔ New session started`` has long been in the terminal.

This module remembers per agent the moment from which a fresh session
counts. A file that is OLDER than this moment belongs to the old
conversation and is no longer shown.
"""

from __future__ import annotations

import os

import pytest

from app.services import fresh_session


@pytest.fixture(autouse=True)
def _clean_marks():
    fresh_session.reset_for_tests()
    yield
    fresh_session.reset_for_tests()


def test_unmarked_agent_is_never_stale(tmp_path):
    f = tmp_path / "old.jsonl"
    f.write_text("{}\n")
    assert fresh_session.is_stale("a1", f) is False


def test_file_older_than_the_mark_is_stale(tmp_path):
    f = tmp_path / "old.jsonl"
    f.write_text("{}\n")
    os.utime(f, (1_000, 1_000))
    fresh_session.mark("a1", at=2_000)
    assert fresh_session.is_stale("a1", f) is True


def test_file_newer_than_the_mark_ends_the_fresh_state(tmp_path):
    old = tmp_path / "old.jsonl"
    old.write_text("{}\n")
    os.utime(old, (1_000, 1_000))
    fresh_session.mark("a1", at=2_000)
    assert fresh_session.is_stale("a1", old) is True

    new = tmp_path / "new.jsonl"
    new.write_text("{}\n")
    os.utime(new, (3_000, 3_000))
    assert fresh_session.is_stale("a1", new) is False
    # The new file has consumed the mark: the old one no longer counts
    # as "covered" either — there is now a real new session, the ranking
    # on disk is right again.
    assert fresh_session.is_stale("a1", old) is False


def test_marks_are_per_agent(tmp_path):
    f = tmp_path / "old.jsonl"
    f.write_text("{}\n")
    os.utime(f, (1_000, 1_000))
    fresh_session.mark("a1", at=2_000)
    assert fresh_session.is_stale("other", f) is False
