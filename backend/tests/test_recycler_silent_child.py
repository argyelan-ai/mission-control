"""G4 (Paritaets-Audit #521) — silent-child liveness for the recyclers.

recycler.sh kills the TUI process when the marker mtime says "idle >=
RECYCLER_IDLE_MIN". A long pytest/build run renders NOTHING in the pane, so
the marker stays stale and the recycler killed a working agent (incident
12.09.2026: "idle nach working, 36 Zyklen" + twice
``orphaned_run_redispatched``).

The fix lives in docker/shared/recycler-lib.sh (the SSoT both recycler
variants source): ``subtree_busy <pid>`` — CPU jiffies (utime+stime from
/proc/<pid>/stat) summed over the process tree, compared as a DELTA between
consecutive calls. Work = jiffies grew since the last recycler tick. The
counter-probe contract: a subtree with NO cpu progress must NOT count as
busy, or a wedged-but-warm process would block recycling forever.

Probe style: real /proc, real processes. The burner is the process UNDER
TEST itself (a bounded shell busy-loop, >=5 s lifetime) — no nested trees
with wall-clock-fragile lifetimes, no reliance on ``wait`` bookkeeping under
pytest's process handling: every script terminates on its own.

CPU measurement is inherently load-sensitive, so the assertions assert
DIRECTION (busy-child delta >= threshold vs sleeping-child delta = 0), with
generous windows, never exact counts.

Timing rule (CI flake, Dec 2026): no probe may depend on a process outliving
a wall-clock budget. The busy probe polls with a deadline instead of one
fixed 1.5 s window, its burner is killed explicitly (the ``timeout`` is only
a leak guard), and the reaped-child probes burn a fixed amount of CPU TIME
(``ulimit -t 1``) instead of a wall-clock span — so a starved CI runner can
make them slower, but not wrong.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[2] / "docker" / "shared" / "recycler-lib.sh"

pytestmark = pytest.mark.skipif(not LIB.exists(), reason="recycler-lib.sh not found")

BURNER = "timeout 6 bash -c 'while :; do :; done'"
SLEEPER = "timeout 6 bash -c 'sleep 5'"
# Long-lived variants for the delta probes: the test kills them itself, the
# timeout only guards against a leak if the test dies first.
LONG_BURNER = "timeout 60 bash -c 'while :; do :; done'"
LONG_SLEEPER = "timeout 60 sleep 60"
# Burns exactly ~1 s of CPU TIME (RLIMIT_CPU -> SIGXCPU), however long that
# takes in wall time on a loaded runner, then exits.
ONE_CPU_SECOND = '(ulimit -t 1; exec bash -c "while :; do :; done")'


@pytest.fixture()
def lib_env(tmp_path: Path, monkeypatch):
    """Point TMPDIR at the tmp_path — the delta state files must never leak
    between tests (each test needs a fresh baseline)."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    return str(tmp_path)


def _run(lib_env, body: str) -> subprocess.CompletedProcess:
    script = f'source "{LIB}"\n' + body
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=90,
        env={**os.environ, "TMPDIR": lib_env},
    )


def test_proc_cpu_jiffies_reads_utime_stime(lib_env):
    res = _run(lib_env, f'proc_cpu_jiffies {os.getpid()}\n')
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip().isdigit() and int(res.stdout) > 0


def test_proc_cpu_jiffies_empty_for_missing_pid(lib_env):
    res = _run(lib_env, 'out=$(proc_cpu_jiffies 4000000); [ -z "$out" ] && echo empty\n')
    assert "empty" in res.stdout


def test_subtree_busy_true_for_active_process(lib_env):
    """PROBE (red without the fix): a burner over two ticks = BUSY.

    The first call primes, then the probe polls one tick per second until a
    tick reports busy (deadline 30 s). A fixed single 1.5 s window was flaky
    on loaded CI runners: the burner lived only 6 s of wall time, and once
    the sampling itself slowed down it had exited before the second tick —
    a vanished tree reads as idle. Here the burner outlives the deadline and
    is killed by the test, so only "never busy" fails the probe."""
    res = _run(
        lib_env,
        "BIN &\npid=$!\n"
        "sleep 0.5\n"
        'subtree_busy "$pid" && r1=busy || r1=idle\n'
        "r2=idle\n"
        "end=$((SECONDS + 30))\n"
        'while [ "$SECONDS" -lt "$end" ]; do\n'
        "  sleep 1\n"
        '  if subtree_busy "$pid"; then r2=busy; break; fi\n'
        "done\n"
        'echo "$r1 $r2"\n'
        'kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null || true\n'
        .replace("BIN", LONG_BURNER),
    )
    assert res.returncode == 0, res.stderr
    r1, r2 = res.stdout.split()
    assert r1 == "idle", "first call only primes the baseline"
    assert r2 == "busy", "a process burning CPU must count as work"


def test_subtree_busy_false_without_cpu_progress(lib_env):
    """COUNTER-PROBE: a sleeping process (zero jiffies delta) stays NOT busy —
    the recycler's purpose (memory hygiene / dead-session cleanup) survives.
    Every tick over the same kind of window as the busy probe must be idle,
    and the sleeper must still be alive at the end, so "idle" cannot come
    from a vanished tree."""
    res = _run(
        lib_env,
        "BIN &\npid=$!\n"
        "sleep 0.5\n"
        'subtree_busy "$pid" && out=busy || out=idle\n'
        "for i in 1 2 3; do\n"
        "  sleep 1\n"
        '  subtree_busy "$pid" && out="$out busy" || out="$out idle"\n'
        "done\n"
        'kill -0 "$pid" 2>/dev/null && out="$out alive" || out="$out gone"\n'
        'echo "$out"\n'
        'kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null || true\n'
        .replace("BIN", LONG_SLEEPER),
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.split() == ["idle"] * 4 + ["alive"], (
        "a process with no cpu delta is not work"
    )


def test_subtree_busy_counts_reaped_children(lib_env):
    """PROBE (product bug): CPU burned by a child that EXITED between two
    ticks is still work. A build or test run spends its CPU in short-lived
    children; summing only the live processes lost every exited child's
    jiffies, so a tree at 100% CPU read as idle (or negative) on many ticks.
    Deterministic: the child burns exactly ~1 s of CPU time, is reaped by
    the wrapper, and only then is the second tick taken."""
    res = _run(
        lib_env,
        "bash -c 'while [ ! -e \"$TMPDIR/go\" ]; do sleep 0.05; done; "
        + ONE_CPU_SECOND
        + "; touch \"$TMPDIR/done\"; exec sleep 60' &\npid=$!\n"
        "sleep 0.3\n"
        'subtree_busy "$pid" && r1=busy || r1=idle\n'
        'touch "$TMPDIR/go"\n'
        "end=$((SECONDS + 30))\n"
        'while [ ! -e "$TMPDIR/done" ] && [ "$SECONDS" -lt "$end" ]; do sleep 0.1; done\n'
        '[ -e "$TMPDIR/done" ] && d=done || d=timeout\n'
        'subtree_busy "$pid" && r2=busy || r2=idle\n'
        'echo "$r1 $d $r2"\n'
        'kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null || true\n',
    )
    assert res.returncode == 0, res.stderr
    r1, d, r2 = res.stdout.split()
    assert r1 == "idle", "first call only primes the baseline"
    assert d == "done", "the one-cpu-second child never finished"
    assert r2 == "busy", "CPU of a reaped child is work done since the last tick"


def test_subtree_pids_handles_comm_with_spaces_and_parens(lib_env):
    """Tree traversal must parse the ppid AFTER the last ')' of
    /proc/<pid>/stat: a process whose comm is "a b) c" shifted the fields of
    a naive whitespace split and dropped out of the subtree — together with
    everything below it.

    The odd comm comes from a SHELL SCRIPT with that file name (the kernel
    sets comm to the basename of the executed file), not from a copied
    binary: on multicall coreutils/busybox a renamed copy of `sleep` exits
    with "unknown program". The script keeps a `sleep` child, so the probe
    also proves the BFS walks THROUGH the odd process. The test waits for the
    exec to land (comm switches from the forking shell's name) instead of a
    fixed sleep."""
    res = _run(
        lib_env,
        'odd="$TMPDIR/a b) c"\n'
        "printf '#!/bin/sh\\nsleep 30\\n' > \"$odd\"\n"
        'chmod +x "$odd"\n'
        '"$odd" &\nwrapped=$!\n'
        "end=$((SECONDS + 30)); grandchild=\n"
        'while [ "$SECONDS" -lt "$end" ]; do\n'
        '  if [ "$(cat /proc/$wrapped/comm 2>/dev/null)" = "a b) c" ]; then\n'
        "    grandchild=$(awk -v p=\"$wrapped\" '{ s=$0; sub(/.*\\) /, \"\", s); split(s, f, \" \");"
        " if (f[2] == p) print FILENAME }' /proc/[0-9]*/stat 2>/dev/null | head -1)\n"
        '    grandchild=${grandchild#/proc/}; grandchild=${grandchild%/stat}\n'
        '    [ -n "$grandchild" ] && break\n'
        "  fi\n"
        "  sleep 0.05\n"
        "done\n"
        'echo "comm=$(cat /proc/$wrapped/comm 2>/dev/null)"\n'
        'tree=$(subtree_pids "$$")\n'
        'printf "%s\\n" "$tree" | grep -qx "$wrapped" && echo odd=found || echo odd=missing\n'
        '[ -n "$grandchild" ] && printf "%s\\n" "$tree" | grep -qx "$grandchild" '
        "&& echo below=found || echo below=missing\n"
        'kill "$grandchild" "$wrapped" 2>/dev/null; wait "$wrapped" 2>/dev/null || true\n',
    )
    assert res.returncode == 0, res.stderr
    assert "comm=a b) c" in res.stdout, (res.stdout, res.stderr)
    out = res.stdout.split()
    assert "odd=found" in out, "a process with ') ' in its comm is lost"
    assert "below=found" in out, "the subtree below an odd comm is lost"


def test_subtree_busy_missing_pid_is_never_busy(lib_env):
    """A vanished root must not block the recycler (fail-open to recycle)."""
    res = _run(lib_env, 'subtree_busy 4000000 && echo busy || echo idle\n')
    assert "idle" in res.stdout


def test_busy_threshold_env_is_honored(lib_env):
    """RECYCLER_BUSY_MIN_JIFFIES raises the bar: a sleeping process can never
    reach an unreachable threshold (deterministic — no CPU timing involved)."""
    res = _run(
        lib_env,
        "export RECYCLER_BUSY_MIN_JIFFIES=100000000\n"
        "BIN &\npid=$!\n"
        "sleep 0.5\n"
        'subtree_busy "$pid" && r1=busy || r1=idle\n'
        "sleep 1.5\n"
        'subtree_busy "$pid" && r2=busy || r2=idle\n'
        'echo "$r2"\n'
        'wait "$pid" 2>/dev/null || true\n'
        .replace("BIN", SLEEPER),
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "idle", "0 jiffies can never cross the threshold"


def test_subtree_pids_enumerates_children(lib_env):
    """Tree traversal: the burner runs as a CHILD of a wrapper — subtree_pids
    must list wrapper AND child (enumeration is deterministic; CPU timing is
    covered by the single-process probes above)."""
    burner = BURNER.replace("'", '"')
    res = _run(
        lib_env,
        f"bash -c '{burner}; exit 0' &\npid=$!\n"
        "sleep 0.5\n"
        'echo "pids: $(subtree_pids "$pid" | wc -l)"\n'
        'wait "$pid" 2>/dev/null || true\n',
    )
    assert res.returncode == 0, res.stderr
    line = next(l for l in res.stdout.splitlines() if l.startswith("pids:"))
    count = int(line.split(":")[1])
    assert count >= 2, f"subtree_pids must include the child (got {count})"


def test_subtree_busy_delta_not_cumulative(lib_env):
    """A tree that burned CPU BEFORE priming (cumulative jiffies high — here
    in a child it has already reaped, so the work sits in cutime) but is now
    asleep must NOT be busy — the delta, not the total, is the signal.
    Deterministic: the child burns ~1 s of CPU time and is reaped before the
    first call; the wrapper is still alive for both calls."""
    res = _run(
        lib_env,
        "bash -c '"
        + ONE_CPU_SECOND
        + "; touch \"$TMPDIR/done\"; exec sleep 60' &\npid=$!\n"
        "end=$((SECONDS + 30))\n"
        'while [ ! -e "$TMPDIR/done" ] && [ "$SECONDS" -lt "$end" ]; do sleep 0.1; done\n'
        "sleep 0.2\n"
        'subtree_busy "$pid" && r1=busy || r1=idle\n'  # primes with the HIGH total
        "sleep 1\n"
        'subtree_busy "$pid" && r2=busy || r2=idle\n'  # zero delta — must stay idle
        'echo "high=$(subtree_cpu_jiffies "$pid") $r2"\n'
        'kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null || true\n',
    )
    assert res.returncode == 0, res.stderr
    high, r2 = res.stdout.split()
    assert int(high.split("=")[1]) >= 50, f"reaped child's CPU not in the total ({high})"
    assert r2 == "idle", "past work must not block today's recycle"


def test_both_recyclers_source_the_shared_lib():
    """The guard must exist in BOTH image variants (they drifted once before —
    that is why recycler-lib.sh exists at all)."""
    for variant in ("mc-agent-base", "mc-claude-agent"):
        script = (LIB.parents[1] / variant / "recycler.sh").read_text()
        assert "subtree_busy" in script, f"{variant}/recycler.sh lacks the G4 guard"
        assert "recycler-lib.sh" in script, f"{variant}/recycler.sh must source the shared lib"


def test_recycler_guard_samples_busy_every_tick():
    """WIRING PROBE (review blocker on 741d0ff): the recycler guard must call
    subtree_busy EVERY tick, not only once IDLE_MIN crosses the threshold.

    Behind the short-circuit AND (`idle && subtree_busy`), the very tick that
    crosses the threshold is the PRIMING call — it returns false by contract,
    so a genuinely busy silent child got recycled in exactly the tick the
    guard was supposed to save it. The fix calls subtree_busy unconditionally
    and the guard evaluates the cached verdict.

    Asserted on the script text (the real loop cannot run here — no tmux /
    claude / markers) with a positive AND a negative probe, so a regression
    to `IDLE_MIN ... && subtree_busy` goes red again.
    """
    for variant in ("mc-agent-base", "mc-claude-agent"):
        script = (LIB.parents[1] / variant / "recycler.sh").read_text()
        assert "SUBTREE_BUSY_NOW" in script, (
            f"{variant}/recycler.sh samples subtree_busy only behind the idle "
            "threshold — the threshold-crossing tick is the priming call and "
            "kills a working silent child (review blocker)"
        )
        assert 'subtree_busy "$PID" && SUBTREE_BUSY_NOW=true' in script, (
            f"{variant}/recycler.sh must sample the busy delta unconditionally"
        )
        assert '&& [ "$SUBTREE_BUSY_NOW" = "true" ]' in script, (
            f"{variant}/recycler.sh guard must evaluate the sampled verdict"
        )
        # Negative probe: no direct short-circuit sampling left in a guard.
        assert '&& subtree_busy "$PID"' not in script, (
            f"{variant}/recycler.sh still samples subtree_busy behind the "
            "threshold AND — priming tick kills the busy child"
        )
