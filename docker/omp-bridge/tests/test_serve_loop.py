#!/usr/bin/env python3
"""ADR-045 §4.3 — unit tests for bridge.py `--serve` poll loop + real lifecycle.

Exercises the injection seams (no network, no omp subprocess):
  - new_task → ack + finish (genuine completion contract)
  - ack-dedup: the same dispatch_attempt_id delivered twice spawns ONE run
  - idle between tasks clears the dedup cache
  - a retryable-then-exhausted abort resolves terminally as a blocker
  - container_workspace_path host→/workspace translation + null fallback
  - _default_model_selector always yields a provider-qualified selector
Run: python3 test_serve_loop.py
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))  # import bridge.py

import bridge  # noqa: E402


def _finish_outcome() -> "bridge.RunOutcome":
    o = bridge.RunOutcome()
    o.saw_session = True
    o.saw_agent_start = True
    o.saw_agent_end = True
    o.final_stop_reason = "stop"
    o.final_text = (
        "## Was wurde gemacht\nDatei erstellt und getestet, alles laeuft.\n"  # lang-de-ok: German wire format / production text / test data
        "## Was hat funktioniert\nDer deterministische Fix, zweiter Lauf gruen.\n"
        "## Was war unklar\nNichts Wesentliches, Aufgabe war eindeutig.\n"
        "## Lesson fuer Agent-Memory\nImmer erst reproduzieren, dann fixen.\n"  # lang-de-ok: German wire format / production text / test data
        "TASK_COMPLETE"
    )
    return o


def _crash_outcome() -> "bridge.RunOutcome":
    o = bridge.RunOutcome()
    o.saw_session = True
    o.saw_agent_start = True
    o.saw_agent_end = False  # no agent_end -> ABORT_CRASH (retryable)
    return o


class RecordingLifecycle(bridge.MCLifecycle):
    def __init__(self):
        self.calls = []

    def ack(self, task_id):
        self.calls.append(("ack", task_id))

    def finish(self, task_id, reflection, *, review):
        self.calls.append(("finish", task_id, review))

    def set_blocker(self, task_id, *, blocker_type, question):
        self.calls.append(("blocker", task_id, blocker_type))

    def comment(self, task_id, text):
        self.calls.append(("comment", task_id))


def _run(poll_states, run_factory, *, iterations, lifecycle=None, recovery_fn=None,
         task_lock_path=None, child_alive=None, boot_epoch=None, window_epoch=None):
    lc = lifecycle or RecordingLifecycle()
    it = iter(poll_states)

    def poll():
        try:
            item = next(it)
        except StopIteration:
            return {"state": "idle"}
        if isinstance(item, BaseException):
            raise item
        return item

    # Isolated context-env path: the default MC_CONTEXT_ENV_PATH is the LIVE
    # /tmp/mc-context.env the real bridge writes for the agent's `mc` CLI —
    # a test run must never clobber it with fixture ids (task-1/board-1).
    import tempfile
    ctx = os.path.join(tempfile.mkdtemp(prefix="omp-serve-ctx-"), "mc-context.env")

    # `boot_epoch=None` (the default) exercises the REAL `_container_boot_epoch()`
    # default rather than stubbing it — most of these tests don't care about
    # the wall-clock value, only about relative order (lock epoch vs. this
    # process's own container boot, which is always in the past by now).
    # Pass an explicit epoch to control which side of "this boot" a lock
    # timestamp falls on.
    boot_epoch_fn = (lambda: boot_epoch) if boot_epoch is not None else None

    bridge.serve_loop(
        poll_interval=0,
        max_iterations=iterations,
        _poll_fn=poll,
        _recovery_fn=recovery_fn if recovery_fn is not None else (lambda: None),
        _lifecycle_factory=lambda task: lc,
        _run_factory=run_factory,
        _sleep=lambda _s: None,
        _context_env_path=ctx,
        _task_lock_path=task_lock_path,
        _child_alive_fn=child_alive,
        _window_epoch_fn=(lambda: window_epoch) if window_epoch is not None else None,
        _boot_epoch_fn=boot_epoch_fn,
    )
    return lc


TASK = {
    "id": "task-1", "board_id": "board-1", "dispatch_attempt_id": "att-1",
    "workspace_path": "/Users/testuser/.mc/workspaces/sparky/proj/.worktrees/task-1",
    "prompt": "Do the thing.",
}


def test_new_task_ack_then_finish():
    seen_cwd = {}

    def rf(task, cwd):
        seen_cwd["cwd"] = cwd
        return _finish_outcome

    lc = _run([{"state": "new_task", "task": TASK}], rf, iterations=1)
    assert ("ack", "task-1") in lc.calls
    assert any(c[0] == "finish" for c in lc.calls)
    # cwd translated to the container view.
    assert seen_cwd["cwd"] == "/workspace/proj/.worktrees/task-1"
    print("PASS test_new_task_ack_then_finish")


def test_ack_dedup_same_attempt_runs_once():
    runs = {"n": 0}

    def rf(task, cwd):
        def _once():
            runs["n"] += 1
            return _finish_outcome()
        return _once

    # Same attempt delivered on two consecutive polls -> exactly one run.
    lc = _run(
        [{"state": "new_task", "task": TASK}, {"state": "new_task", "task": TASK}],
        rf, iterations=2,
    )
    assert runs["n"] == 1, runs
    assert sum(1 for c in lc.calls if c[0] == "ack") == 1
    print("PASS test_ack_dedup_same_attempt_runs_once")


def test_idle_clears_dedup_then_reruns():
    runs = {"n": 0}

    def rf(task, cwd):
        def _once():
            runs["n"] += 1
            return _finish_outcome()
        return _once

    lc = _run(
        [
            {"state": "new_task", "task": TASK},
            {"state": "idle"},
            {"state": "new_task", "task": TASK},
        ],
        rf, iterations=3,
    )
    assert runs["n"] == 2, runs
    print("PASS test_idle_clears_dedup_then_reruns")


# ── Startup recovery (G2, dispatch-path-parity #521 row 7 / card f5cc4cee
# point e): a container restart drops every in-memory bridge state while the
# backend still shows the card `in_progress` with a live ack. Poll then
# reports `state: working` WITHOUT a task object forever (agents.py:3167).
# serve_loop must recover it via GET /me/active-task-recovery on the very
# first iteration only — never on a later, genuine mid-run `working`.


def test_startup_recovery_runs_active_task_on_working_with_no_task():
    runs = {"n": 0}

    def rf(task, cwd):
        def _once():
            runs["n"] += 1
            return _finish_outcome()
        return _once

    recovery_calls = {"n": 0}

    def recovery():
        recovery_calls["n"] += 1
        return {"state": "new_task", "task": TASK}

    # First poll reports `working` with no task — exactly what agents.py:3167
    # returns for an ack'd in_progress/waiting card with no live run signal.
    lc = _run(
        [{"state": "working", "task_id": "task-1"}],
        rf, iterations=1, recovery_fn=recovery,
    )
    assert recovery_calls["n"] == 1, recovery_calls
    assert runs["n"] == 1, runs
    assert ("ack", "task-1") in lc.calls
    assert any(c[0] == "finish" for c in lc.calls)
    print("PASS test_startup_recovery_runs_active_task_on_working_with_no_task")


def test_startup_recovery_noop_when_nothing_active():
    # GET /me/active-task-recovery reports {"active": false} → _make_http_recovery
    # (and any equivalent test double) returns None. serve_loop must fall back
    # to idling, not crash or spin.
    lc = _run(
        [{"state": "working", "task_id": "task-1"}],
        lambda task, cwd: (_ for _ in ()).throw(AssertionError("must not run")),
        iterations=1, recovery_fn=lambda: None,
    )
    assert lc.calls == []
    print("PASS test_startup_recovery_noop_when_nothing_active")


def test_startup_recovery_only_fires_on_first_iteration():
    # A SECOND `working`-with-no-task poll (this bridge's OWN turn genuinely
    # in flight, e.g. a message-nudge turn outside the dispatch bookkeeping)
    # must NOT trigger another recovery fetch — only the very first iteration
    # is a startup boundary.
    recovery_calls = {"n": 0}

    def recovery():
        recovery_calls["n"] += 1
        return None

    lc = _run(
        [
            {"state": "working", "task_id": "task-1"},
            {"state": "working", "task_id": "task-1"},
        ],
        lambda task, cwd: (_ for _ in ()).throw(AssertionError("must not run")),
        iterations=2, recovery_fn=recovery,
    )
    assert recovery_calls["n"] == 1, recovery_calls
    assert lc.calls == []
    print("PASS test_startup_recovery_only_fires_on_first_iteration")


def test_startup_recovery_survives_a_failed_first_poll():
    # Review PR #522 W3: `iterations == 1` burned the one-shot startup-
    # recovery check on a poll that never got an answer — exactly the
    # moment right after container start, when the backend is LEAST likely
    # to be reachable yet (entrypoint.sh budgets up to 6 bootstrap retries
    # for it). A poll error on iteration 1 used to mean recovery would never
    # fire again for the rest of this process's life. Simulate that: the
    # first poll raises, the second succeeds with `working`/no task — the
    # check must fire on THAT poll, not be permanently spent.
    recovery_calls = {"n": 0}

    def recovery():
        recovery_calls["n"] += 1
        return {"state": "new_task", "task": TASK}

    runs = {"n": 0}

    def rf(task, cwd):
        def _once():
            runs["n"] += 1
            return _finish_outcome()
        return _once

    lc = _run(
        [
            RuntimeError("backend not reachable yet"),
            {"state": "working", "task_id": "task-1"},
        ],
        rf, iterations=2, recovery_fn=recovery,
    )
    assert recovery_calls["n"] == 1, recovery_calls
    assert runs["n"] == 1, runs
    assert any(c[0] == "finish" for c in lc.calls)
    print("PASS test_startup_recovery_survives_a_failed_first_poll")


def test_startup_recovery_not_triggered_by_idle_or_new_task():
    # Recovery is scoped to the EXACT `working`-with-no-task gap — a normal
    # idle or new_task first poll must never call it.
    recovery_calls = {"n": 0}

    def recovery():
        recovery_calls["n"] += 1
        return {"state": "new_task", "task": TASK}

    def rf(task, cwd):
        return _finish_outcome

    lc = _run([{"state": "idle"}], rf, iterations=1, recovery_fn=recovery)
    assert recovery_calls["n"] == 0, recovery_calls
    assert lc.calls == []

    lc2 = _run(
        [{"state": "new_task", "task": TASK}], rf, iterations=1, recovery_fn=recovery,
    )
    assert recovery_calls["n"] == 0, recovery_calls
    assert any(c[0] == "finish" for c in lc2.calls)
    print("PASS test_startup_recovery_not_triggered_by_idle_or_new_task")


def test_startup_recovery_skipped_when_lock_postdates_container_boot():
    # Review PR #522 B1, round 2: omp-recycler.sh:57-59 respawns bridge.py
    # without any task_active gate whenever it isn't alive — a bare
    # bridge-only crash/respawn leaves Window 0 (the persistent native TUI,
    # and any turn running in it) untouched. serve_loop must NOT mistake
    # that for a genuine orphan and re-deliver the prompt via recovery,
    # because run_native_turn's isolate path calls controller.relaunch()
    # (`tmux respawn-window -k`) and would kill the still-running turn.
    # Round 1 used "Window 0's child alive" as the signal — WRONG, because
    # entrypoint.sh always builds Window 0 with a live child BEFORE Window 1
    # (bridge.py) starts, so it looks alive on iteration 1 regardless of
    # which case this is (see test_startup_recovery_runs_when_lock_predates_
    # container_boot_even_if_child_alive below for the regression this
    # caused). Round 2 signal: the lock's own timestamp (`_set_task_lock`
    # writes `int(time.time())`) vs. this container's boot time — a lock
    # newer than the boot means it was set DURING this life, so a turn may
    # genuinely still be running.
    import tempfile
    lock_path = os.path.join(tempfile.mkdtemp(prefix="omp-lock-"), "task.lock")
    with open(lock_path, "w", encoding="utf-8") as fh:
        fh.write("2000000000")  # set "after" the boot_epoch stub below

    recovery_calls = {"n": 0}

    def recovery():
        recovery_calls["n"] += 1
        return {"state": "new_task", "task": TASK}

    lc = _run(
        [{"state": "working", "task_id": "task-1"}],
        lambda task, cwd: (_ for _ in ()).throw(AssertionError("must not run")),
        iterations=1, recovery_fn=recovery,
        task_lock_path=lock_path, boot_epoch=1000000000,
    )
    assert recovery_calls["n"] == 0, recovery_calls
    assert lc.calls == []
    # The lock must survive too — it is NOT stale, a turn appears to still
    # own it, so treating it as orphaned would also be wrong.
    assert os.path.exists(lock_path), "lock must not be removed while a turn appears in flight"
    print("PASS test_startup_recovery_skipped_when_lock_postdates_container_boot")


def test_startup_recovery_runs_when_lock_predates_container_boot_even_if_child_alive():
    # THE round-2 regression test (review PR #522 B1, round 2 finding): this
    # mirrors entrypoint.sh's actual startup order — Window 0 (with a live
    # shell/TUI child) is always built BEFORE Window 1 (bridge.py) starts,
    # so on a REAL container restart the child is alive too, exactly like on
    # a bridge-only respawn. `child_alive=True` here reproduces that; the
    # only thing that must decide is whether the lock predates THIS
    # container's boot. It does (it's from a genuinely dead previous life),
    # so recovery must fire and the orphaned lock must be cleared — the
    # round-1 fix got this backwards and left both broken (review evidence:
    # "[serve] task lock present and Window 0 child alive ... skipping
    # startup recovery" fired on exactly this scenario).
    import tempfile
    lock_path = os.path.join(
        tempfile.mkdtemp(prefix="omp-lock-predates-boot-"), "task.lock"
    )
    with open(lock_path, "w", encoding="utf-8") as fh:
        fh.write("1000000000")  # set "before" the boot_epoch stub below

    runs = {"n": 0}

    def rf(task, cwd):
        def _once():
            runs["n"] += 1
            return _finish_outcome()
        return _once

    recovery_calls = {"n": 0}

    def recovery():
        recovery_calls["n"] += 1
        return {"state": "new_task", "task": TASK}

    lc = _run(
        [{"state": "working", "task_id": "task-1"}],
        rf, iterations=1, recovery_fn=recovery,
        task_lock_path=lock_path, boot_epoch=2000000000,
        child_alive=lambda: True,  # Window 0 always looks alive at this point
    )
    assert recovery_calls["n"] == 1, recovery_calls
    assert runs["n"] == 1, runs
    assert any(c[0] == "finish" for c in lc.calls)
    assert not os.path.exists(lock_path), "a genuinely orphaned lock must still be removed"
    print(
        "PASS test_startup_recovery_runs_when_lock_predates_container_boot_even_if_child_alive"
    )


def test_startup_recovery_falls_back_to_child_alive_when_boot_epoch_unavailable():
    # Defensive fallback: `_container_boot_epoch()` returns None when /proc
    # is unreadable (e.g. a non-Linux dev host). serve_loop must not guess —
    # it falls back to the round-1 child-alive signal rather than silently
    # always-stale or always-fresh.
    import tempfile
    lock_path = os.path.join(
        tempfile.mkdtemp(prefix="omp-lock-no-boot-epoch-"), "task.lock"
    )
    with open(lock_path, "w", encoding="utf-8") as fh:
        fh.write("123")

    recovery_calls = {"n": 0}

    def recovery():
        recovery_calls["n"] += 1
        return {"state": "new_task", "task": TASK}

    it = iter([{"state": "working", "task_id": "task-1"}])

    def poll():
        try:
            return next(it)
        except StopIteration:
            return {"state": "idle"}

    lc_holder = RecordingLifecycle()
    import tempfile as _tempfile
    ctx = os.path.join(_tempfile.mkdtemp(prefix="omp-serve-ctx-"), "mc-context.env")
    bridge.serve_loop(
        poll_interval=0, max_iterations=1,
        _poll_fn=poll, _recovery_fn=recovery,
        _lifecycle_factory=lambda t: lc_holder,
        _run_factory=lambda task, cwd: (_ for _ in ()).throw(AssertionError("must not run")),
        _sleep=lambda _s: None,
        _context_env_path=ctx,
        _task_lock_path=lock_path,
        _boot_epoch_fn=lambda: None,  # simulates /proc unavailable
        _child_alive_fn=lambda: True,  # falls back to "in flight"
    )
    assert recovery_calls["n"] == 0, recovery_calls
    assert lc_holder.calls == []
    assert os.path.exists(lock_path), "fallback treated the turn as in flight, lock kept"
    print("PASS test_startup_recovery_falls_back_to_child_alive_when_boot_epoch_unavailable")


def test_startup_recovery_runs_when_window_recreated_despite_fresh_boot():
    # THE hole-4 regression (2026-09-18 incident): the WHOLE tmux server dies
    # while the container lives on. entrypoint.sh:301-309 recreates the full
    # session (Window 0 included) — PID 1 never changes, so the lock (written
    # before the crash) postdates the boot epoch and round 2 wrongly said "a
    # turn is in flight": recovery skipped forever, orphaned lock, deaf
    # agent. The current Window 0 was created AFTER the lock — the turn that
    # wrote it ran in the OLD window and cannot be alive. Recovery must fire
    # and the lock must be cleared.
    import tempfile
    lock_path = os.path.join(
        tempfile.mkdtemp(prefix="omp-lock-window-epoch-"), "task.lock"
    )
    with open(lock_path, "w", encoding="utf-8") as fh:
        fh.write("1500000000")  # written mid-life, before the tmux death

    recovery_calls = {"n": 0}

    def recovery():
        recovery_calls["n"] += 1
        return {"state": "new_task", "task": TASK}

    runs = {"n": 0}

    def rf(task, cwd):
        def _once():
            runs["n"] += 1
            return _finish_outcome()
        return _once

    lc = _run(
        [{"state": "working", "task_id": "task-1"}],
        rf, iterations=1, recovery_fn=recovery,
        task_lock_path=lock_path,
        boot_epoch=1000000000,    # lock POSTDATES boot → round 2 kept it
        window_epoch=1600000000,  # Window 0 recreated AFTER the lock → stale
    )
    assert recovery_calls["n"] == 1, recovery_calls
    assert runs["n"] == 1, runs
    assert ("ack", "task-1") in lc.calls
    assert any(c[0] == "finish" for c in lc.calls)
    assert not os.path.exists(lock_path), "orphaned lock must be cleared"
    print("PASS test_startup_recovery_runs_when_window_recreated_despite_fresh_boot")


def test_startup_recovery_skipped_when_lock_postdates_window():
    # Bridge-only respawn (PR #522 case) WITH the window seam live: Window 0
    # predates the lock → the turn may genuinely still own it → leave the
    # lock, skip recovery.
    import tempfile
    lock_path = os.path.join(
        tempfile.mkdtemp(prefix="omp-lock-window-fresh-"), "task.lock"
    )
    with open(lock_path, "w", encoding="utf-8") as fh:
        fh.write("2000000000")

    recovery_calls = {"n": 0}

    def recovery():
        recovery_calls["n"] += 1
        return {"state": "new_task", "task": TASK}

    runs = {"n": 0}

    def rf(task, cwd):
        def _once():
            runs["n"] += 1
            return _finish_outcome()
        return _once

    lc = _run(
        [{"state": "working", "task_id": "task-1"}],
        rf, iterations=1, recovery_fn=recovery,
        task_lock_path=lock_path,
        boot_epoch=1000000000,
        window_epoch=1500000000,  # window PREDATES the lock → in flight
    )
    assert recovery_calls["n"] == 0, recovery_calls
    assert lc.calls == []
    assert os.path.exists(lock_path), "lock must survive while a turn appears in flight"
    print("PASS test_startup_recovery_skipped_when_lock_postdates_window")


def test_make_http_recovery_translates_active_and_inactive():
    import urllib.request

    class _FakeResp:
        def __init__(self, body: bytes):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self._body

    responses = [b'{"active": false, "reason": "no_active_task"}']

    def fake_urlopen(req, timeout=0):
        return _FakeResp(responses[0])

    orig = urllib.request.urlopen
    urllib.request.urlopen = fake_urlopen
    try:
        recover = bridge._make_http_recovery("http://backend:8000", "tok")
        assert recover() is None

        responses[0] = (
            b'{"active": true, "task": {"id": "t9", "title": "x", '
            b'"status": "in_progress", "board_id": "b1", '
            b'"workspace_path": "/ws", "prompt": "do it", '
            b'"dispatch_attempt_id": "att-9"}}'
        )
        payload = recover()
        assert payload == {
            "state": "new_task",
            "task": {
                "id": "t9", "title": "x", "status": "in_progress",
                "board_id": "b1", "workspace_path": "/ws", "prompt": "do it",
                "dispatch_attempt_id": "att-9",
            },
        }
    finally:
        urllib.request.urlopen = orig
    print("PASS test_make_http_recovery_translates_active_and_inactive")


def test_retryable_abort_exhausts_to_blocker():
    def rf(task, cwd):
        return _crash_outcome  # always crashes -> retry budget then blocker

    os.environ["OMP_MAX_RETRIES"] = "1"
    try:
        lc = _run([{"state": "new_task", "task": TASK}], rf, iterations=1)
    finally:
        del os.environ["OMP_MAX_RETRIES"]
    kinds = [c[0] for c in lc.calls]
    assert "ack" in kinds
    assert "blocker" in kinds  # always terminal, never left in_progress
    assert "finish" not in kinds
    print("PASS test_retryable_abort_exhausts_to_blocker")


def test_container_workspace_path():
    assert (
        bridge.container_workspace_path("/Users/testuser/.mc/workspaces/sparky/a/b")
        == "/workspace/a/b"
    )
    assert bridge.container_workspace_path(None) is None
    # ad-hoc / unknown shape passes through unchanged.
    assert bridge.container_workspace_path("/tmp/x") == "/tmp/x"
    print("PASS test_container_workspace_path")


def test_default_model_selector():
    assert bridge._default_model_selector("nvidia/Qwen3.6-35B-A3B-NVFP4") == (
        "mc-openai/nvidia/Qwen3.6-35B-A3B-NVFP4"
    )
    # No baked-in fallback (ADR-054): missing model is a boot error.
    try:
        bridge._default_model_selector("")
        raise AssertionError("expected RuntimeError for empty model")
    except RuntimeError:
        pass
    # already provider-qualified stays as-is.
    assert bridge._default_model_selector("mc-openai/foo") == "mc-openai/foo"
    print("PASS test_default_model_selector")


def test_ready_sentinel_printed(capfd=None):
    # OMP_BRIDGE_READY must be printed on the first completed poll.
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        bridge.serve_loop(
            poll_interval=0, max_iterations=1,
            _poll_fn=lambda: {"state": "idle"},
            _sleep=lambda _s: None,
        )
    assert "OMP_BRIDGE_READY" in buf.getvalue()
    print("PASS test_ready_sentinel_printed")


def test_write_task_context_env_writes_three_keys():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "mc-context.env")
        ok = bridge.write_task_context_env(
            {"id": "task-1", "board_id": "board-1", "dispatch_attempt_id": "att-1"}, p
        )
        assert ok is True
        body = open(p, encoding="utf-8").read()
    assert body == "TASK_ID=task-1\nBOARD_ID=board-1\nX_DISPATCH_ATTEMPT_ID=att-1\n", body
    print("PASS test_write_task_context_env_writes_three_keys")


def test_write_task_context_env_missing_fields_empty():
    # board_id/attempt absent -> empty values, never a crash (mirrors poll.sh).
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "mc-context.env")
        bridge.write_task_context_env({"id": "task-9"}, p)
        body = open(p, encoding="utf-8").read()
    assert body == "TASK_ID=task-9\nBOARD_ID=\nX_DISPATCH_ATTEMPT_ID=\n", body
    print("PASS test_write_task_context_env_missing_fields_empty")


def test_write_task_context_env_unwritable_is_best_effort():
    # An unwritable path must return False, not raise (serve loop must survive).
    ok = bridge.write_task_context_env(
        {"id": "t"}, "/nonexistent-dir-xyz/mc-context.env"
    )
    assert ok is False
    print("PASS test_write_task_context_env_unwritable_is_best_effort")


def test_serve_writes_context_env_before_run():
    # The context file must exist with the dispatch's ids by the time the run
    # (and its ack) executes — the model's first `mc ack` depends on it.
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        ctx = os.path.join(d, "mc-context.env")
        seen = {}

        def rf(task, cwd):
            # Snapshot the file as the run begins — proves write-before-run.
            seen["at_run"] = open(ctx, encoding="utf-8").read()
            return _finish_outcome

        it = iter([{"state": "new_task", "task": TASK}])
        bridge.serve_loop(
            poll_interval=0, max_iterations=1,
            _poll_fn=lambda: next(it, {"state": "idle"}),
            _lifecycle_factory=lambda task: RecordingLifecycle(),
            _run_factory=rf,
            _sleep=lambda _s: None,
            _context_env_path=ctx,
        )
    assert seen["at_run"] == (
        "TASK_ID=task-1\nBOARD_ID=board-1\nX_DISPATCH_ATTEMPT_ID=att-1\n"
    ), seen
    print("PASS test_serve_writes_context_env_before_run")



def test_serve_loop_native_path_classifies_via_classify_not_acp():
    """N1 regression (Boss-Rewrite 08.09.): WITHOUT OMP_DRIVER=acp the serve
    loop must classify through the native `classify` — a watchdog hang is
    retryable there. classify_acp has no watchdog branch: a hung run with
    saw_agent_end would fall to ABORT_UNKNOWN and the fleet would lose the
    retry for hangs/interrupts/toolUse. The call-site must therefore pass
    classify_fn ONLY on the ACP branch."""
    assert bridge._acp_env_driver() != "acp", "test requires the native default"

    def rf(task, cwd):
        def _once():
            o = bridge.RunOutcome()
            o.saw_session = True
            o.saw_agent_start = True
            o.saw_agent_end = True  # end_turn present — classify_acp would finish
            o.watchdog_killed = True  # ... but the watchdog killed it: a hang
            o.final_stop_reason = "stop"
            return o
        return _once

    saved = os.environ.pop("OMP_DRIVER", None)
    try:
        lc = _run([{"state": "new_task", "task": TASK}], rf, iterations=1)
    finally:
        if saved is not None:
            os.environ["OMP_DRIVER"] = saved
    kinds = [c[0] for c in lc.calls]
    # Native classify: hang -> retryable ABORT_HANG -> retry then blocker.
    # classify_acp would have seen end_turn+TASK... and finished the task.
    assert "blocker" in kinds, (kinds, "hang must retry, not finish")
    assert "finish" not in kinds, (kinds, "a watchdog-killed run is no finish")
    print("PASS test_serve_loop_native_path_classifies_via_classify_not_acp")


def test_serve_loop_native_path_interrupted_yields_interrupted_kind():
    """N1 (Dritt-Review #471): a natively interrupted run (heartbeat control
    channel, outcome.interrupted) must classify to Kind.INTERRUPTED on the
    serve_loop path WITHOUT OMP_DRIVER — classify_acp maps stopReason-based
    and would have swallowed this into SILENT_ABORT_NO_SENTINEL."""
    assert bridge._acp_env_driver() != "acp", "test requires the native default"

    def rf(task, cwd):
        def _once():
            o = bridge.RunOutcome()
            o.saw_session = True
            o.saw_agent_start = True
            o.saw_agent_end = True
            o.interrupted = True
            o.interrupt_kind = "hard"
            o.interrupt_reason = "operator stop"
            o.final_stop_reason = "stop"
            return o
        return _once

    saved = os.environ.pop("OMP_DRIVER", None)
    try:
        lc = _run([{"state": "new_task", "task": TASK}], rf, iterations=1)
    finally:
        if saved is not None:
            os.environ["OMP_DRIVER"] = saved
    kinds = [c[0] for c in lc.calls]
    # Fix 3: interrupted is terminal-but-benign — halted, NO retry, NO
    # blocker, NO finish (the backend already owns the stopped state).
    assert "finish" not in kinds, (kinds, "an interrupted run is no finish")
    assert "blocker" not in kinds, (kinds, "an interrupted run never escalates")
    print("PASS test_serve_loop_native_path_interrupted_yields_interrupted_kind")


def test_serve_loop_native_path_tooluse_retries_as_maxtime():
    """N1 (Dritt-Review #471): stopReason=toolUse on the native serve_loop
    path (WITHOUT OMP_DRIVER) must classify to Kind.ABORT_MAXTIME —
    retryable, retry budget then terminal blocker. classify_acp would have
    swallowed this into SILENT_ABORT_NO_SENTINEL and lost the retry."""
    assert bridge._acp_env_driver() != "acp", "test requires the native default"

    def rf(task, cwd):
        def _once():
            o = bridge.RunOutcome()
            o.saw_session = True
            o.saw_agent_start = True
            o.saw_agent_end = True
            o.final_stop_reason = "toolUse"  # --max-time cut a tool mid-flight
            return o
        return _once

    saved = os.environ.pop("OMP_DRIVER", None)
    try:
        lc = _run([{"state": "new_task", "task": TASK}], rf, iterations=1)
    finally:
        if saved is not None:
            os.environ["OMP_DRIVER"] = saved
    kinds = [c[0] for c in lc.calls]
    # Native classify: toolUse -> ABORT_MAXTIME (retryable) -> retry comment,
    # budget exhausted -> terminal blocker. classify_acp would have produced
    # SILENT_ABORT_NO_SENTINEL: terminal, retry lost.
    assert "comment" in kinds, (kinds, "the retry must be logged")
    assert "blocker" in kinds, (kinds, "toolUse must exhaust the retry budget, not stop silently")
    assert "finish" not in kinds, (kinds, "a maxtime-cut run is no finish")
    print("PASS test_serve_loop_native_path_tooluse_retries_as_maxtime")



def test_call_site_classify_fn_conditioned_on_acp_driver():
    """N1 (verifiziert am Call-Site): classify_fn=classify_acp darf nur im
    ACP-Zweig am drive_live_run-Aufruf stehen. Der native Pfad behaelt
    classify() (None -> Default in drive_live_run)."""
    import inspect
    src = inspect.getsource(bridge)
    call = [ln for ln in src.splitlines() if "classify_fn=classify_acp" in ln]
    assert len(call) == 1, call
    assert "if" in call[0] and "_acp_env_driver() == \"acp\"" in call[0], call
    print("PASS test_call_site_classify_fn_conditioned_on_acp_driver")

if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in fns:
        try:
            fn()
        except AssertionError as e:
            failed += 1
            print(f"FAIL {fn.__name__}: {e}")
    print(f"\n{len(fns) - failed} passed, {failed} failed")
    raise SystemExit(1 if failed else 0)
