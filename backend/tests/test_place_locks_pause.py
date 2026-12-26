"""The pause between two tries for a place lock (``place_locks._pause``)."""
from __future__ import annotations

from app.services import place_locks


def test_a_waiter_without_an_end_can_try_for_ever():
    """An install behind an install, a delete, the global lock wait without
    a deadline: thousands of tries, each pause still in its bounds."""
    for tries in (0, 1, 3, 8, 1023, 1024, 10_000, 10**6):
        pause = place_locks._pause(tries)
        assert place_locks._PAUSE_FIRST_S <= pause <= place_locks._PAUSE_MOST_S, tries
