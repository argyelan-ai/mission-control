"""``tests/exit_watch.py`` and the time limits of a run that stands still."""
import re
import subprocess
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
CODE = """
import threading
from tests.exit_watch import watch_the_exit

def left_open():
    threading.Event().wait()

watch_the_exit(1)
if {leaks}:
    threading.Thread(target=left_open).start()
"""


def _run(leaks: bool) -> tuple[int, str, float]:
    began = time.monotonic()
    done = subprocess.run([sys.executable, "-c", CODE.format(leaks=leaks)], cwd=BACKEND, capture_output=True, text=True, timeout=60)
    return done.returncode, done.stderr, time.monotonic() - began


def test_a_process_that_does_not_end_says_where_it_stands():
    code, said, _ = _run(leaks=True)
    assert code != 0 and "left_open" in said


def test_a_process_that_ends_is_not_touched():
    code, said, _ = _run(leaks=False)
    assert (code, said) == (0, "")


def test_every_job_of_the_ci_has_a_time_limit():
    """Without one a job that stands still holds a machine for six hours."""
    text = (BACKEND.parent / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    jobs = re.split(r"(?m)^  (?=[a-z][a-z-]*:\n)", text.split("\njobs:\n", 1)[1])[1:]
    assert len(jobs) > 8
    assert [j.split(":", 1)[0] for j in jobs if not re.search(r"(?m)^    timeout-minutes: \d+$", j)] == []
