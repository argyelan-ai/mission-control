"""ENABLE_BACKGROUND_SERVICES (Architektur E, Teil 1 — Vorbereitung Worker-Container).

``start_background_services()``/``stop_background_services()`` in
``app.main`` are the shared start path for the API lifespan AND
``backend/app/worker.py``. CI has no real Postgres/Redis service
(see conftest.py — everything runs against in-memory SQLite + fakeredis), and
every service ``.start()`` hangs on exactly these two — that is why these
tests are deliberately fully mocked instead of running the real lifespan().
The structural wiring (source inspection) follows the pattern from
``test_boot_secret_guard.py::test_lifespan_wires_the_guard``.
"""

import asyncio
import contextlib
import inspect
import os
import re
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import app.main as main
from app.config import Settings

# The 17 "simple" singleton services that start_/stop_background_services()
# call directly (vault_watcher/vault_compactor hang on the vault wiring in
# lifespan() and are gated separately there — see PR text "point of contention").
THE_17_SIMPLE_SERVICES = [
    "scheduler",
    "watchdog",
    "task_runner",
    "loop_runner",
    "group_runner",
    "intelligence",
    "file_indexer",
    "embedding_retry",
    "obsidian_export",
    "runtime_schedule_service",
    "runtime_watcher",
    "runtime_pulse",
    "cli_update_checker",
    "model_catalog_checker",
    "local_registry_checker",
    "telegram_bot",
    "slack_socket",
]


def test_enable_background_services_defaults_true():
    # Without the env set, nothing about today's behaviour may change —
    # everything keeps running in the API process as long as no worker exists (part 2).
    assert Settings(_env_file=None).enable_background_services is True


def test_enable_background_services_env_override_false(monkeypatch):
    monkeypatch.setenv("ENABLE_BACKGROUND_SERVICES", "false")
    assert Settings().enable_background_services is False


def test_enable_background_services_constructor_override():
    assert Settings(_env_file=None, enable_background_services=False).enable_background_services is False


def test_lifespan_gates_background_services_on_the_flag():
    # The switch only protects if lifespan() actually queries it.
    src = inspect.getsource(main.lifespan)
    assert src.count("if settings.enable_background_services:") >= 2  # Start + Shutdown
    assert "await start_background_services(app)" in src
    assert "await stop_background_services(app)" in src


def test_lifespan_gates_vault_watcher_and_compactor_too():
    # Point of contention from the PR text: vault_watcher/vault_compactor hang on the
    # vault wiring (not in start_background_services), but must
    # still sit behind the same switch.
    #
    # Since architecture E part 2 the vault wiring lives in app.background
    # (start_vault_services) — the API lifespan DELEGATES there. The
    # gating must remain unchanged in the delegated implementation:
    # bestehen: watcher.start() direkt im if-Block, compactor im try
    # direkt dahinter.
    #
    # Regex instead of a source comparison incl. exact indentation (reviewer review
    # PR #479, M4): any reformatting (black/ruff, an extra
    # comment) broke the old verbatim comparison without anything
    # changing in behaviour. \s+ tolerates any
    # indentation depth/kind, but still requires that the call
    # stands DIRECTLY in the if block (precedent test_boot_secret_guard.py
    # matches only a function name — here additionally the block structure,
    # because vault_watcher/vault_compactor could otherwise slip out of the
    # gating unnoticed).
    import app.background as bg_mod

    src = inspect.getsource(bg_mod.start_vault_services)
    assert re.search(
        r"if settings\.enable_background_services:\s*\n\s*await vault_watcher\.start\(\)",
        src,
    ), "vault_watcher.start() must stand directly in the ENABLE_BACKGROUND_SERVICES if block"
    assert re.search(
        r"if settings\.enable_background_services:\s*\n\s*try:\s*\n\s*vault_compactor = VaultCompactor\(",
        src,
    ), "vault_compactor = VaultCompactor(...) must stand directly in the ENABLE_BACKGROUND_SERVICES if block"
    # And the API lifespan really delegates — no second vault wiring in app.main.
    assert "start_vault_services" in inspect.getsource(main.lifespan)
    assert "stop_vault_services" in inspect.getsource(main.lifespan)


import app.background as bg_mod


@contextlib.asynccontextmanager
async def _patched_service_starts(mocks: dict[str, AsyncMock]):
    with contextlib.ExitStack() as stack:
        for name, mock in mocks.items():
            stack.enter_context(patch.object(getattr(bg_mod, name), "start", mock))
        yield



@contextlib.asynccontextmanager
async def _patched_service_stops(mocks: dict[str, AsyncMock]):
    with contextlib.ExitStack() as stack:
        for name, mock in mocks.items():
            stack.enter_context(patch.object(getattr(bg_mod, name), "stop", mock))
        yield


async def _noop_gh_monitor() -> None:
    return


@pytest.mark.asyncio
async def test_start_vault_services_lint_task_is_none_when_flag_false(monkeypatch):
    # Reviewer review PR #500, blocker B3: start_vault_services() runs in BOTH
    # processes (API lifespan + worker.run()). If the lint cron created its
    # asyncio task unconditionally, _vault_lint_loop ran twice — two
    # writers on _lint/YYYY-MM-DD.md, two operator pings. The cron is
    # part of the ENABLE_BACKGROUND_SERVICES inventory; with flag=False
    # lint_task may stay None (the watcher/compactor object may still
    # exist — only .start() is gated).
    import app.background as bg

    monkeypatch.setattr(bg.settings, "enable_background_services", False)
    # Decouple the vault wiring from disk/Redis: only the gating matters.
    monkeypatch.setattr(bg.VaultIndex, "rebuild_from_vault", lambda self: {
        "scanned": 0, "indexed": 0, "skipped": 0, "errors": 0,
    })
    monkeypatch.setattr(
        bg.VaultWatcher, "start", AsyncMock(),
    )

    runtime = await bg.start_vault_services(SimpleNamespace(state=SimpleNamespace()))

    assert runtime["vault_lint_task"] is None, (
        "vault_lint_task must be None with ENABLE_BACKGROUND_SERVICES=False "
        "(B3: otherwise the lint cron runs in both processes)"
    )


@pytest.mark.asyncio
async def test_start_vault_services_lint_task_scheduled_when_flag_true(monkeypatch):
    # Counterpart: with flag=True the cron is a running task (and is
    # cancelled by stop_vault_services at shutdown).
    import app.background as bg

    monkeypatch.setattr(bg.settings, "enable_background_services", True)
    monkeypatch.setattr(bg.settings, "vault_lint_interval_hours", 99999)
    monkeypatch.setattr(bg.VaultIndex, "rebuild_from_vault", lambda self: {
        "scanned": 0, "indexed": 0, "skipped": 0, "errors": 0,
    })
    monkeypatch.setattr(
        bg.VaultWatcher, "start", AsyncMock(),
    )

    runtime = await bg.start_vault_services(SimpleNamespace(state=SimpleNamespace()))
    try:
        assert runtime["vault_lint_task"] is not None
    finally:
        if runtime["vault_lint_task"] is not None:
            runtime["vault_lint_task"].cancel()
            try:
                await runtime["vault_lint_task"]
            except (asyncio.CancelledError, Exception):
                pass


@pytest.mark.asyncio
async def test_start_background_services_starts_all_17_plus_gh_monitor(monkeypatch):
    # obsidian_export.start() additionally depends on its own flag
    # (obsidian_export_enabled, default False) — switched on for this test so that
    # really all 17 run through.
    monkeypatch.setattr(main.settings, "obsidian_export_enabled", True)
    monkeypatch.setattr(
        "app.services.task_queue.purge_finished_queue_entries",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        "app.services.github_visibility_monitor.run_forever",
        _noop_gh_monitor,
    )

    start_mocks = {name: AsyncMock() for name in THE_17_SIMPLE_SERVICES}
    async with _patched_service_starts(start_mocks):
        await main.start_background_services(main.app)

    for name, mock in start_mocks.items():
        mock.assert_awaited_once()

    # gh_monitor runs as its own task, not as a .start() method.
    gh_task = main.app.state.gh_monitor_task
    assert gh_task is not None
    await gh_task  # _noop_gh_monitor() gibt sofort zurueck

    # Clean up so that later tests do not inherit an already-finished task.
    monkeypatch.setattr(main.settings, "obsidian_export_enabled", False)
    # m6 (reviewer review PR #479): main.app is the real global FastAPI object
    # (not a test double) — without this reset every later test that touches
    # app.state inherits the already-finished task from here.
    del main.app.state.gh_monitor_task


@pytest.mark.asyncio
async def test_stop_background_services_stops_all_17_plus_gh_monitor(monkeypatch):
    monkeypatch.setattr(
        "app.services.github_visibility_monitor.run_forever",
        _noop_gh_monitor,
    )
    monkeypatch.setattr(
        "app.services.task_queue.purge_finished_queue_entries",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(main.settings, "obsidian_export_enabled", True)

    start_mocks = {name: AsyncMock() for name in THE_17_SIMPLE_SERVICES}
    async with _patched_service_starts(start_mocks):
        await main.start_background_services(main.app)

    stop_mocks = {name: AsyncMock() for name in THE_17_SIMPLE_SERVICES}
    async with _patched_service_stops(stop_mocks):
        await main.stop_background_services(main.app)

    for name, mock in stop_mocks.items():
        mock.assert_awaited_once()

    monkeypatch.setattr(main.settings, "obsidian_export_enabled", False)
    # m6 (reviewer review PR #479): stop_background_services() cancels the task,
    # but does not delete the attribute — same reset as in the start test.
    del main.app.state.gh_monitor_task


@pytest.mark.asyncio
async def test_worker_run_does_nothing_when_flag_is_false(monkeypatch):
    import app.worker as worker

    monkeypatch.setattr(worker.settings, "enable_background_services", False)
    prepare_mock = AsyncMock()
    start_mock = AsyncMock()
    monkeypatch.setattr(worker, "prepare_process", prepare_mock)
    monkeypatch.setattr(worker, "start_background_services", start_mock)

    await worker.run()

    prepare_mock.assert_not_awaited()
    start_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_run_prepares_process_before_starting_services(monkeypatch):
    # Reviewer review PR #479, blocker B2: the old identity check
    # (`worker.start_background_services is main.start_background_services`)
    # could not fail as long as the import stood — it did NOT
    # check that worker.run() goes through the same preparation path (boot secret
    # guard, DB seeds, channel/AI provider overrides) as
    # main.lifespan() before the services start. This test runs
    # worker.run() for real (with mocked services) and checks the order.
    import app.worker as worker

    call_order: list[str] = []

    async def _fake_prepare():
        call_order.append("prepare_process")

    async def _fake_start(app):
        call_order.append("start_background_services")

    async def _fake_stop(app):
        call_order.append("stop_background_services")

    monkeypatch.setattr(worker, "prepare_process", _fake_prepare)
    monkeypatch.setattr(worker, "start_background_services", _fake_start)
    monkeypatch.setattr(worker, "stop_background_services", _fake_stop)
    monkeypatch.setattr(worker.settings, "enable_background_services", True)

    async def _stop_soon():
        await asyncio.sleep(0.02)
        os.kill(os.getpid(), signal.SIGTERM)

    await asyncio.wait_for(asyncio.gather(worker.run(), _stop_soon()), timeout=5)

    assert call_order == [
        "prepare_process",
        "start_background_services",
        "stop_background_services",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
async def test_worker_run_shuts_down_gracefully_on_signal(monkeypatch, sig):
    # Blocker B1 (reviewer review PR #479): CPython does NOT turn SIGTERM into an
    # exception — the default disposition ends the process immediately,
    # WITHOUT a `finally` block running. `docker stop` sends SIGTERM
    # (not SIGINT). Before the fix stop_background_services() never ran on
    # SIGTERM — the Redis scheduler lock (RedisKeys.scheduler_lock(),
    # see #133) stayed in place, Slack socket/Telegram poller stayed open.
    #
    # Probe (from the review): "SIGTERM -> rc=-15, finally did NOT run" vs.
    # "SIGINT -> rc=0, finally ran". This test sends both signals
    # for real to its own process (not simulated) and checks that
    # stop_background_services() runs in EVERY case, because worker.run()
    # now registers its own handlers for both signals instead of relying on
    # asyncio.run()'s KeyboardInterrupt path (which works only for
    # SIGINT).
    import app.worker as worker

    monkeypatch.setattr(worker, "prepare_process", AsyncMock())
    start_mock = AsyncMock()
    stop_mock = AsyncMock()
    monkeypatch.setattr(worker, "start_background_services", start_mock)
    monkeypatch.setattr(worker, "stop_background_services", stop_mock)
    monkeypatch.setattr(worker.settings, "enable_background_services", True)

    async def _send_signal_soon():
        await asyncio.sleep(0.02)
        os.kill(os.getpid(), sig)

    await asyncio.wait_for(asyncio.gather(worker.run(), _send_signal_soon()), timeout=5)

    start_mock.assert_awaited_once()
    stop_mock.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "slow_call",
    [1, 2],
    ids=["ctor_auto_rebuild", "explicit_boot_rebuild"],
)
async def test_vault_reindex_does_not_block_sigterm_handling(monkeypatch, tmp_path, slow_call):
    """W4 (11.09.2026, card 70d6b417 — leftover from #506, point 2):
    measured live, a `docker stop` right after a
    worker recreate hung for the full 30s while the worker was still in the
    vault reindex -> SIGKILL (the lock stayed in place, but was correctly stolen
    by the new worker on attempt 1 -- the #506 fix held).

    Cause (measured, not assumed -- see the
    tools/repro_sigterm.py-like setup below): ``VaultIndex(...)`` and
    ``rebuild_from_vault()`` ran synchronously in ``start_vault_services()``
    (no await, no yield point). asyncio delivers a callback registered via
    ``add_signal_handler`` only when the
    event loop polls -- a purely synchronous call stops the loop completely,
    and with it all signal processing, for its entire runtime.
    A SIGTERM arriving during the reindex (a real ``docker
    stop``) could therefore only be processed AFTER the rebuild
    was done -- with a sufficiently large vault longer than
    Docker's stop timeout, hence SIGKILL instead of a clean shutdown.

    Reproduces the signal for real (``os.kill`` on its own process,
    same pattern as ``test_worker_run_shuts_down_gracefully_on_signal``
    above) during an artificially slowed rebuild -- so it measures
    whether the event loop actually stays responsive instead of
    asserting it.
    """
    import os
    import signal
    import threading
    import time

    import app.background as bg

    # first_boot is usually already False in the session-wide test vault
    # (see conftest._TEST_VAULT_ROOT) -- the flag forces the rebuild path
    # regardless of that.
    monkeypatch.setattr(bg.settings, "vault_index_rebuild_on_boot", True)
    monkeypatch.setattr(bg.VaultWatcher, "start", AsyncMock())
    # Fresh vault -> first boot is deterministic: rebuild_from_vault()
    # runs TWICE, once in the VaultIndex constructor (auto-rebuild after a
    # schema migration) and once explicitly in start_vault_services(). Both
    # call sites must run off-loop; what is parametrized is which
    # of the two calls is slow and during which the signal arrives.
    # (The first version made both slow and sent the signal after
    # 0.3s -- that always hit the constructor, an explicit rebuild
    # turned back inline stayed green.)
    monkeypatch.setattr(bg.settings, "vault_path", tmp_path / "vault")

    REINDEX_SECONDS = 2.0
    calls = {"n": 0}
    slow_started = threading.Event()

    def _slow_rebuild(self):
        calls["n"] += 1
        if calls["n"] == slow_call:
            slow_started.set()
            time.sleep(REINDEX_SECONDS)  # stand-in for a real vault scan
        return {"scanned": 0, "indexed": 0, "skipped": 0, "errors": 0}

    monkeypatch.setattr(bg.VaultIndex, "rebuild_from_vault", _slow_rebuild)

    loop = asyncio.get_running_loop()
    signal_received_at: dict[str, float] = {}

    def _on_term():
        signal_received_at["t"] = time.monotonic()

    loop.add_signal_handler(signal.SIGTERM, _on_term)
    try:
        sent: dict[str, float] = {}

        def _sender():
            if not slow_started.wait(timeout=10):
                return
            time.sleep(0.3)
            sent["t"] = time.monotonic()
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=_sender, daemon=True).start()

        runtime = await bg.start_vault_services(SimpleNamespace(state=SimpleNamespace()))

        # Give the loop a moment to deliver the already queued callback
        # if it has not fired already.
        await asyncio.sleep(0.1)

        assert calls["n"] == 2, (
            f"rebuild_from_vault() ran {calls['n']}x instead of 2x (constructor + "
            "explicit boot rebuild) -- test assumption no longer holds"
        )
        assert "t" in sent, "Signal was never sent (slow call never reached)"
        assert "t" in signal_received_at, "SIGTERM handler never fired"
        delay = signal_received_at["t"] - sent["t"]
        assert delay < 1.0, (
            f"SIGTERM was only processed after {delay:.2f}s -- the "
            f"vault reindex ({REINDEX_SECONDS}s) "
            "blocked the event loop instead of running in its own thread"
        )
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        if "runtime" in locals():
            await bg.stop_vault_services(runtime)


def test_worker_run_registers_signal_handlers_before_boot_steps():
    """W4 (11.09.2026, card 70d6b417 — reviewer review PR #509, blocker B1):

    The test above (test_vault_reindex_does_not_block_sigterm_handling)
    registers its SIGTERM handler BEFORE the call to
    start_vault_services() -- so in exactly the wrong order
    compared with worker.run(), which did not register the handler until after prepare_process()
    + start_background_services() + start_vault_services() at all.
    A SIGTERM that arrived during these three steps
    therefore ran on SIG_DFL -- no Python handler. For an ORDINARY
    process SIG_DFL/SIGTERM kills immediately (subprocess repro, see PR text:
    rc=-15, no measurable delay) -- but mc-worker runs as PID 1
    of its container, where per
    `man 7 pid_namespaces` the kernel does not apply the default action to a signal without a handler but
    discards it (see the worker.py comment above for details) -- which is what first explains the
    measured 30s hang until SIGKILL. The test above therefore proved
    only that the loop stays responsive IF a handler already
    exists -- not that one exists in the worker at all when
    it matters. Fix: handler registration moved to the start of
    run(), before every boot step.

    This guard assertion deliberately runs WITHOUT a real signal (an
    unhandled SIGTERM in the test process itself would end not the test
    but the entire pytest run -- the actual
    subprocess repro for that is in the PR text). Instead a structural
    source-code check, analogous to the pattern in test_boot_secret_guard.py::
    test_lifespan_wires_the_guard: without the fix (handler block AFTER the
    three boot calls) this assertion is RED -- with the fix GREEN.
    """
    import app.worker as worker

    src = inspect.getsource(worker.run)
    handler_idx = src.index("add_signal_handler")
    prepare_idx = src.index("await prepare_process()")
    start_bg_idx = src.index("await start_background_services(state)")
    start_vault_idx = src.index("await start_vault_services(state)")

    assert handler_idx < prepare_idx, (
        "add_signal_handler() must come BEFORE prepare_process() -- otherwise "
        "an early-arriving SIGTERM hits SIG_DFL"
    )
    assert handler_idx < start_bg_idx, (
        "add_signal_handler() must come BEFORE start_background_services()"
    )
    assert handler_idx < start_vault_idx, (
        "add_signal_handler() must come BEFORE start_vault_services() -- "
        "that was blocker B1 from reviewer review PR #509"
    )


@pytest.mark.asyncio
async def test_worker_run_survives_sigterm_during_vault_reindex(monkeypatch):
    """W4 (11.09.2026, card 70d6b417 — reviewer review PR #509, blocker B1):

    Runs the REAL production path (worker.run(), not just
    start_vault_services() in isolation) with a SIGTERM arriving during
    a slowed vault reindex -- exactly the scenario the review
    demanded. prepare_process()/start_background_services()/
    stop_background_services() are mocked (same pattern as
    test_worker_run_shuts_down_gracefully_on_signal above; CI has no
    real Postgres/Redis for these 17 services), start_vault_services()/
    stop_vault_services() are REAL -- that is the part the
    B1 blocker was about.

    Safe, because with the B1 fix the handler is long registered BEFORE
    this test sends the signal at all -- an unhandled SIGTERM
    (which would kill the test run) can no longer occur here. This
    is exactly the behaviour change to be proven: before
    (handler registration after start_vault_services) this test would
    have died for real with rc=-15 on a direct call instead of asserting --
    see the subprocess repro in the PR text for the evidence of this red
    behaviour (in-process a SIGTERM death is not safely reproducible,
    see the docstring of test_worker_run_registers_signal_handlers_before_boot_steps).
    """
    import os
    import signal
    import time

    import app.background as bg
    import app.worker as worker

    monkeypatch.setattr(worker, "prepare_process", AsyncMock())
    start_mock = AsyncMock()
    stop_mock = AsyncMock()
    monkeypatch.setattr(worker, "start_background_services", start_mock)
    monkeypatch.setattr(worker, "stop_background_services", stop_mock)
    monkeypatch.setattr(worker.settings, "enable_background_services", True)

    monkeypatch.setattr(bg.settings, "vault_index_rebuild_on_boot", True)
    monkeypatch.setattr(bg.VaultWatcher, "start", AsyncMock())

    REINDEX_SECONDS = 0.5

    def _slow_rebuild(self):
        time.sleep(REINDEX_SECONDS)
        return {"scanned": 0, "indexed": 0, "skipped": 0, "errors": 0}

    monkeypatch.setattr(bg.VaultIndex, "rebuild_from_vault", _slow_rebuild)

    async def _send_signal_mid_reindex():
        await asyncio.sleep(0.1)  # after start(), during the 0.5s reindex
        os.kill(os.getpid(), signal.SIGTERM)

    await asyncio.wait_for(
        asyncio.gather(worker.run(), _send_signal_mid_reindex()), timeout=5
    )

    start_mock.assert_awaited_once()
    stop_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_vault_compactor_stop_does_not_block_event_loop(monkeypatch):
    """W4 (11.09.2026, card 70d6b417): second finding when reworking
    blocker B1 (reviewer review PR #509) -- a grep for every synchronous
    ``.join(`` in the backend (``grep -rn "\\.join(" backend/app/``) showed
    that ``VaultCompactor.stop()`` (vault_compactor.py:60) has exactly the same
    bug class as the original vault reindex and
    ``VaultWatcher.stop()`` -- a plain-sync ``Thread.join(timeout=5)``
    in the event loop, which can block all signal processing for up to 5s.
    In the original PR ``VaultWatcher.stop()`` was fixed,
    ``VaultCompactor.stop()`` (identical code, different module) was
    overlooked.

    Same test pattern as test_vault_reindex_does_not_block_sigterm_handling:
    register the handler BEFORE the call (that is safe here -- it is about
    responsiveness with an already existing handler, not about
    its existence), slow Observer.join artificially, send SIGTERM
    during the join, measure the processing delay.
    """
    import os
    import signal
    import threading
    import time
    from unittest.mock import MagicMock

    from app.services.vault_compactor import VaultCompactor

    redis_mock = MagicMock(set=AsyncMock(return_value=True), publish=AsyncMock())
    compactor = VaultCompactor(vault_path=None, redis=redis_mock)

    JOIN_SECONDS = 1.5

    class _FakeObserver:
        def stop(self):
            pass

        def join(self, timeout=None):
            time.sleep(JOIN_SECONDS)  # stand-in for a real, slowly draining observer thread

    compactor._observer = _FakeObserver()

    loop = asyncio.get_running_loop()
    signal_received_at: dict[str, float] = {}

    def _on_term():
        signal_received_at["t"] = time.monotonic()

    loop.add_signal_handler(signal.SIGTERM, _on_term)
    try:
        sent_at = time.monotonic()

        def _sender():
            time.sleep(0.2)
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=_sender, daemon=True).start()

        await compactor.stop()

        await asyncio.sleep(0.1)

        assert "t" in signal_received_at, "SIGTERM handler never fired"
        delay = signal_received_at["t"] - sent_at
        assert delay < 1.0, (
            f"SIGTERM was only processed after {delay:.2f}s -- "
            f"VaultCompactor.stop() ({JOIN_SECONDS}s Observer.join) "
            "blocked the event loop instead of running in its own thread"
        )
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


@pytest.mark.asyncio
async def test_stop_vault_services_names_the_slow_step_in_log(caplog):
    """W4 (11.09.2026, card 70d6b417 — reviewer review PR #509 DoD point 4):
    "the culpable shutdown step is named BY NAME from the `_timed_stop` log,
    not assumed". stop_vault_services() had no timing at all BEFORE
    this fix -- unlike stop_background_services(),
    which has logged its 17 steps individually since the deploy #504 incident.

    Simulates a slow compactor stop (the cause found in reality,
    see test_vault_compactor_stop_does_not_block_event_loop) and checks
    that the log names the step -- not "something was
    slow", but specifically "vault_compactor".
    """
    import logging
    import time

    import app.background as bg

    class _SlowCompactor:
        async def stop(self):
            await asyncio.to_thread(time.sleep, 1.2)

    runtime = {
        "vault_lint_task": None,
        "vault_compactor": _SlowCompactor(),
        "vault_watcher": None,
        "vault_index": None,
    }

    with caplog.at_level(logging.INFO, logger="mc.startup"):
        await bg.stop_vault_services(runtime)

    matching = [
        r for r in caplog.records
        if "Shutdown: vault_compactor stopped in" in r.getMessage()
    ]
    assert matching, (
        "Log does not name the slow step -- found "
        f"lines: {[r.getMessage() for r in caplog.records]}"
    )
    logged_seconds = float(matching[0].getMessage().rsplit(" ", 1)[-1].rstrip("s"))
    assert logged_seconds >= 1.0, (
        f"logged duration ({logged_seconds}s) does not match the simulated "
        "1.2s compactor stop"
    )
    assert matching[0].levelname == "WARNING", (
        "Shutdown steps >1s should be logged as WARNING (see "
        "_timed_stop) so that they stand out in the deploy log instead of "
        "drowning in INFO"
    )
