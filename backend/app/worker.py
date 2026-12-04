"""Standalone entrypoint for Mission Control's background services.

Architecture E, part 2 (separate ``mc-worker`` container — see PR text).
Starts the same boot path as the API lifespan, WITHOUT importing ``app.main``
— neither at module import nor in the boot path: the complete FastAPI body
(``app = FastAPI(...)`` + all ``include_router()`` calls + CORS/rate-limit
middleware + verticals discovery) loads exclusively in the API process. An
import error in any router no longer cripples the worker (review PR #500,
B1/B2: the earlier version still pulled in app.main in ``prepare_process()``
via ``from app.main import _seed_*``; the seed helpers now live in
``app.seeds`` — test: ``tests/test_worker_no_main_import.py``, which checks
the boot path in a subprocess, not just the import time).

Boot path (identical to the API lifespan, see ``app.background``):
    1. ``prepare_process()`` — boot secret guard, DB seeds,
       channel/AI provider overrides, Qdrant index setup
    2. ``start_background_services()`` — the singleton services gated by
       ENABLE_BACKGROUND_SERVICES (scheduler/watchdog/task runner/telegram/
       slack socket/...)
    3. ``start_vault_services()`` — vault wiring (index/activity/git/
       embeddings/watcher/compactor/lint cron). Before part 2 bound to the
       API lifespan, now runs HERE.

Run (same image as the API, separate compose service ``mc-worker`` with
``command: python -m app.worker``):

    python -m app.worker

``ENABLE_BACKGROUND_SERVICES`` must be ``true`` in EXACTLY ONE of the two
processes (compose sets: API=false, worker=true) — otherwise
scheduler/watchdog/etc. start twice. The scheduler Redis lock (see #133)
additionally guards against that, but is unnecessary with correct wiring.

Deliberately NOT in the worker (request-bound or API-domain-specific):
- HTTP routers, terminal/browser WebSockets (only meaningful in the API
  process)
- ``jarvis_briefing_loop`` + ``telegram_topic_purge_loop`` (API-lifespan
  crons; tied to the chat/report surfaces of the API process — running them
  in both processes would be a behaviour change that is not part of this
  move)

The vault decay cron keeps running in the API (unconditional, as before
part 2); the vault lint cron is part of ``start_vault_services`` and runs in
the ENABLE_BACKGROUND_SERVICES process (here) — not in the API when
flag=false (review PR #500, B3: previously it ran in BOTH processes).
"""

import asyncio
import logging
import os
import signal
import time
from types import SimpleNamespace

from app.config import settings
from app.background import (
    prepare_process,
    start_background_services,
    stop_background_services,
    start_vault_services,
    stop_vault_services,
)

logger = logging.getLogger("mc.worker")


class _WorkerState:
    """Minimal state carrier for start_/stop_background_services() — the API
    passes its FastAPI app (uses app.state for obsidian_export_started +
    gh_monitor_task), the worker only needs an attribute bag."""

    def __init__(self) -> None:
        self.state = SimpleNamespace()


async def run() -> None:
    if not settings.enable_background_services:
        logger.warning(
            "ENABLE_BACKGROUND_SERVICES=false — worker hat nichts zu starten, beende."
        )
        return

    # W4 (2026-09-11, card 70d6b417 — review PR #509, blocker B1): the
    # handler registration used to come AFTER start_background_services()/
    # start_vault_services(). A SIGTERM arriving during those two (among
    # others the vault reindex) therefore hit SIG_DFL — no Python handler.
    #
    # This is not the harmless "the process just dies immediately instead of
    # later" (which is how it would be for an ordinary process — shown by a
    # subprocess repro in the PR text: SIG_DFL normally kills instantly,
    # rc=-15). But mc-worker runs as PID 1 of its container
    # (docker-entrypoint.sh: `exec "$@"`, no tini/dumb-init in front, no
    # `init: true` in docker-compose.yml). For PID 1 of a PID namespace a
    # kernel special rule applies (see `man 7 pid_namespaces`): a signal
    # WITHOUT a registered handler is NOT processed with the default action
    # but simply DISCARDED (exceptions: SIGKILL/SIGSTOP). So a SIGTERM during
    # boot does not meet "process dies immediately" but "signal vanishes
    # without a trace" — `docker stop` therefore waits the full
    # `stop_grace_period` (30s) and only then escalates to SIGKILL. Exactly
    # the measured finding (review, blocker B1).
    #
    # Register the handler now BEFORE every boot step: a SIGTERM during
    # prepare_process()/start_background_services()/start_vault_services() is
    # caught (`stop` is set) and, as soon as the running (non-abortable) boot
    # step is done, the worker immediately takes the orderly shutdown path
    # instead of letting the signal fizzle. The steps themselves stay
    # non-cooperatively abortable (unchanged), but there is now at least a
    # path that cleans up the scheduler lock/heartbeat properly instead of
    # relying on the 15s heartbeat TTL from #506.
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    registered: list[signal.Signals] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
        registered.append(sig)

    await prepare_process()

    logger.info("Worker starting background services (no HTTP router, no open port)")
    state = _WorkerState()
    await start_background_services(state)
    vault_runtime = await start_vault_services(state)
    logger.info("Worker: background services running")
    # W3 (review PR #500): the old compose healthcheck checked
    # os.kill(1, 0) — PID 1 is the worker itself, so the check could never
    # fail. Heartbeat file instead of a tautology: a loop touches
    # /tmp/mc-worker.alive every 30s, the healthcheck checks its age. If the
    # event loop dies (or hangs), the file ages and the container goes
    # unhealthy. /tmp is container-local, not a volume.
    heartbeat_path = os.environ.get("MC_WORKER_HEARTBEAT", "/tmp/mc-worker.alive")
    async def _heartbeat_loop() -> None:
        while True:
            try:
                with open(heartbeat_path, "w") as fh:
                    fh.write(str(time.time()))
            except OSError:
                pass  # the healthcheck must not crash on a file error
            await asyncio.sleep(30)

    heartbeat_task = asyncio.create_task(_heartbeat_loop(), name="worker_heartbeat")

    # Handlers are already registered (see above, before prepare_process()) —
    # CPython does NOT turn SIGTERM into an exception, the default
    # disposition ends the process immediately without any `finally` running;
    # `docker stop` sends SIGTERM (not SIGINT). `stop` may already be set at
    # this point if the signal arrived during one of the boot steps above —
    # `wait()` then returns immediately.
    try:
        await stop.wait()
    finally:
        heartbeat_task.cancel()
        for sig in registered:
            loop.remove_signal_handler(sig)
        logger.info("Worker faehrt Hintergrund-Dienste herunter")
        await stop_vault_services(vault_runtime)
        await stop_background_services(state)


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
