"""A process that has run all its tests ends. A thread that a test left open
keeps it for ever, and nothing says so: ``faulthandler_timeout`` only watches
while a test runs. In CI that stood still for 53 minutes, after the last test."""
from __future__ import annotations

import faulthandler
import sys
import threading

#: Ending takes a few seconds, on a slow machine too.
SECONDS = 120


def watch_the_exit(seconds: float = SECONDS) -> None:
    """If the process is still there after that, it prints where each of its
    threads is and ends, not as a success."""
    faulthandler.dump_traceback_later(seconds, exit=True, file=sys.__stderr__)


def watch_the_end_of_a_worker(seconds: float = SECONDS) -> None:
    """A worker of xdist that has run its last test waits until the whole run
    is over, and that can take longer than :data:`SECONDS`. So its clock starts
    when it leaves: its main thread is through, and before Python waits for
    the threads that are left."""
    threading._register_atexit(watch_the_exit, seconds)
