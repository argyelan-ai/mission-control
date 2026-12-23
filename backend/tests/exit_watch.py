"""A process that has run all its tests ends. A thread that a test left open
keeps it for ever, and nothing says so: ``faulthandler_timeout`` only watches
while a test runs. In CI that stood still for 53 minutes, after the last test."""
from __future__ import annotations

import faulthandler
import sys

#: Ending takes a few seconds, on a slow machine too.
SECONDS = 120


def watch_the_exit(seconds: float = SECONDS) -> None:
    """If the process is still there after that, it prints where each of its
    threads is and ends, not as a success."""
    faulthandler.dump_traceback_later(seconds, exit=True, file=sys.__stderr__)
