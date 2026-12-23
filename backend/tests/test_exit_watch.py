"""``tests/exit_watch.py`` and the time limits of a run that stands still."""
import re
import subprocess
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
CODE = """
import threading
import time
from tests.exit_watch import watch_the_end_of_a_worker, watch_the_exit

def left_open():
    threading.Event().wait()

{watch}(1)
time.sleep({waits})
if {leaks}:
    threading.Thread(target=left_open).start()
"""


def _run(leaks: bool, watch: str = "watch_the_exit", waits: float = 0) -> tuple[int, str, float]:
    began = time.monotonic()
    done = subprocess.run([sys.executable, "-c", CODE.format(leaks=leaks, watch=watch, waits=waits)], cwd=BACKEND, capture_output=True, text=True, timeout=60)
    return done.returncode, done.stderr, time.monotonic() - began


def test_a_process_that_does_not_end_says_where_it_stands():
    code, said, _ = _run(leaks=True)
    assert code != 0 and "left_open" in said


def test_a_process_that_ends_is_not_touched():
    code, said, _ = _run(leaks=False)
    assert (code, said) == (0, "")


def test_a_worker_that_is_done_early_is_not_ended_while_the_others_run():
    """It waits for the end of the run, longer than its clock."""
    assert _run(leaks=False, watch="watch_the_end_of_a_worker", waits=2)[:2] == (0, "")


def test_a_worker_that_does_not_end_after_that_says_it_too():
    code, said, _ = _run(leaks=True, watch="watch_the_end_of_a_worker", waits=2)
    assert code != 0 and "left_open" in said


def test_every_job_of_the_ci_has_a_time_limit():
    """Without one a job that stands still holds a machine for six hours."""
    text = (BACKEND.parent / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    jobs = re.split(r"(?m)^  (?=[a-z][a-z-]*:\n)", text.split("\njobs:\n", 1)[1])[1:]
    assert len(jobs) > 8
    assert [j.split(":", 1)[0] for j in jobs if not re.search(r"(?m)^    timeout-minutes: \d+$", j)] == []
