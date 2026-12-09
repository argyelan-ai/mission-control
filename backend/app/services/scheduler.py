"""
Scheduler Service — runs scheduled jobs via APScheduler.

Runs as an asyncio background service in the FastAPI lifespan.
Jobs are loaded from the DB and registered in APScheduler.
"""

import asyncio
import logging
import uuid

from app.utils import create_tracked_task
from datetime import datetime, timedelta, timezone

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.database import engine
from app.models.scheduled_job import ScheduledJob
from app.services.activity import emit_event
from app.services.operator_time import operator_tz

logger = logging.getLogger("mc.scheduler")


# Lock lifecycle:
#   Keep TTL short (120s) so a crash heals quickly — no hanging 1h lock.
#   Refresh task keeps the lock alive as long as the service runs.
#   Acquire with retry — if an old worker still holds the lock, we wait
#   instead of giving up immediately at boot (a bug that until 2026-05-19
#   caused an abrupt container restart to leave the scheduler completely
#   dead until the next restart).
#
#   Ownership (W4, 11.09.2026 — incident: Deploy #504 left the scheduler
#   dead for 2 min because the old worker's stop() never got to run before
#   SIGKILL, and the lock could only heal via TTL): the lock value is a
#   random owner id, not a constant "1". stop()/the refresh loop only ever
#   mutate the lock via compare-and-delete / compare-and-expire, so a late
#   stop() from a dying old worker can never rip the lock out from under a
#   new worker that has since acquired it. A short-TTL heartbeat key lets a
#   new worker detect a dead-without-stop() old owner (crash/OOM/SIGKILL)
#   and steal the lock immediately instead of waiting out the full
#   LOCK_TTL_SECONDS or the acquire retry loop.
LOCK_TTL_SECONDS = 120
LOCK_REFRESH_INTERVAL_SECONDS = 60
LOCK_ACQUIRE_MAX_ATTEMPTS = 10
LOCK_ACQUIRE_RETRY_DELAY_SECONDS = 15
# W4 (2026-09-11 — leftover from #506, measured live: the crash case took
# 18s instead of the required 10s).
#
# v1 of this fix (review PR #509, blocker B2) shortened ONLY the first retry
# to 3s. Wrong: the heartbeat (TTL 15s, refreshed every
# LOCK_HEARTBEAT_INTERVAL_SECONDS=5s) has almost always 10-15s of remaining
# life at the moment of the crash (only in a narrow 3s window right before
# expiry is the first 3s wait long enough at all). Outside that window
# attempt 2 (at t=3s) was ALWAYS still "held by another" and fell back to the
# full LOCK_ACQUIRE_RETRY_DELAY_SECONDS (15s) -> attempt 3 at t=18s. The 18s
# cliff almost always remained, measured by a probe over the heartbeat's
# remaining life (see
# test_acquire_lock_crash_takeover_scales_with_heartbeat_remaining_life).
#
# v2: the short wait applies to the first LOCK_ACQUIRE_FAST_RETRY_ATTEMPTS
# attempts (not just the first). 5 * 3s = 15s fully covers the maximum
# possible heartbeat remaining life (LOCK_HEARTBEAT_TTL_SECONDS=15) — the
# steal check therefore runs every 3s until the heartbeat expires naturally,
# instead of polling once too briefly and then missing 15s. From the 6th
# attempt on (t>=15s, so only relevant for a holder that is actually alive)
# the slow 15s cadence applies again, so that a legitimately living worker is
# not polled more often than before.
#
# Honest about the DoD (card 70d6b417 demands "takeover within 10s of the
# crash"): with an unchanged heartbeat TTL=15s that is structurally NOT
# reachable, see review B2 — a steal BEFORE the TTL expires would be a design
# break (it could steal the lock from a living worker). Reachable and proven
# with this fix: takeover at the latest ~3s AFTER the actual heartbeat
# expiry, so in the worst case (crash right after a refresh, full 15s of
# remaining life) about 15-18s from the crash instead of the previous fixed
# 18s ALWAYS. Question to the card author via mc ask whether "<10s from
# heartbeat expiry" instead of "<10s from the crash" is the intended DoD —
# NOT silently reinterpreted in the PR.
# The heartbeat TTL itself deliberately stays untouched (ticket requirement).
LOCK_ACQUIRE_RETRY_DELAY_FIRST_SECONDS = 3
LOCK_ACQUIRE_FAST_RETRY_ATTEMPTS = 5
LOCK_HEARTBEAT_TTL_SECONDS = 15
LOCK_HEARTBEAT_INTERVAL_SECONDS = 5


class SchedulerService:
    def __init__(self):
        self._scheduler = AsyncIOScheduler(
            timezone=operator_tz(),
            job_defaults={
                "misfire_grace_time": 3600,  # 1h catch-up window after a missed trigger
                "coalesce": True,            # multiple missed runs → catch up only once
            },
        )
        self._running = False
        self._refresh_task: asyncio.Task | None = None
        self._heartbeat_task: asyncio.Task | None = None
        # Random per-instance owner id — the lock value, so stop()/refresh
        # can tell "my lock" from "someone else's lock" instead of blindly
        # trusting that whoever holds mc:scheduler:lock must be us.
        self._owner_id = uuid.uuid4().hex

    async def _acquire_lock(self) -> bool:
        """Tries to acquire the Redis lock, with retry.

        Returns True if the lock was acquired, False if not after all attempts.
        The retry strategy covers the case where an old worker isn't quite dead
        yet during a container restart or left a stale lock behind — thanks to
        the short TTL it expires after LOCK_TTL_SECONDS at the latest. If the
        current holder's heartbeat is missing (it died without running stop()),
        we steal the lock immediately instead of waiting through the retry
        loop or the full TTL — see _steal_stale_lock.
        """
        from app.redis_client import RedisKeys, get_redis
        redis = await get_redis()
        for attempt in range(1, LOCK_ACQUIRE_MAX_ATTEMPTS + 1):
            acquired = await redis.set(
                RedisKeys.scheduler_lock(), self._owner_id, nx=True, ex=LOCK_TTL_SECONDS
            )
            if acquired:
                await redis.set(
                    RedisKeys.scheduler_lock_heartbeat(),
                    self._owner_id,
                    ex=LOCK_HEARTBEAT_TTL_SECONDS,
                )
                if attempt > 1:
                    logger.info("Scheduler lock acquired after %d attempts", attempt)
                return True
            if await self._steal_stale_lock(redis):
                logger.info(
                    "Scheduler lock stolen on attempt %d — previous owner's heartbeat "
                    "was gone (died without running stop())",
                    attempt,
                )
                return True
            delay = (
                LOCK_ACQUIRE_RETRY_DELAY_FIRST_SECONDS
                if attempt <= LOCK_ACQUIRE_FAST_RETRY_ATTEMPTS
                else LOCK_ACQUIRE_RETRY_DELAY_SECONDS
            )
            logger.info(
                "Scheduler lock held by another worker — retry %d/%d in %ds",
                attempt,
                LOCK_ACQUIRE_MAX_ATTEMPTS,
                delay,
            )
            await asyncio.sleep(delay)
        return False

    async def _steal_stale_lock(self, redis) -> bool:
        """Take over the lock if its heartbeat is gone (previous owner died).

        Uses WATCH/MULTI on BOTH the lock and the heartbeat key, and reads
        the heartbeat only AFTER establishing the watch — not before. A
        plain "GET heartbeat, then WATCH+MULTI the lock" would leave a gap:
        another worker could win the lock AND write its first heartbeat in
        between our GET and our WATCH, and we'd steal its brand-new lock
        having decided "stale" on now-outdated information. Watching the
        heartbeat key too means any such write aborts our transaction.
        """
        from redis.exceptions import WatchError

        from app.redis_client import RedisKeys

        lock_key = RedisKeys.scheduler_lock()
        heartbeat_key = RedisKeys.scheduler_lock_heartbeat()
        async with redis.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(lock_key, heartbeat_key)
                heartbeat = await pipe.get(heartbeat_key)
                if heartbeat is not None:
                    await pipe.unwatch()
                    return False  # previous owner is still alive
                pipe.multi()
                pipe.set(lock_key, self._owner_id, ex=LOCK_TTL_SECONDS)
                pipe.set(heartbeat_key, self._owner_id, ex=LOCK_HEARTBEAT_TTL_SECONDS)
                await pipe.execute()
                return True
            except WatchError:
                return False  # lock or heartbeat changed under us — retry normally

    async def _refresh_lock_loop(self):
        """Keeps the lock alive as long as the service runs.

        Refreshes every LOCK_REFRESH_INTERVAL_SECONDS via compare-and-expire —
        only if the lock still holds OUR owner id (a stolen/expired-and-
        reacquired-by-someone-else lock must never have its TTL extended by
        us). If a refresh fails once, the lock expires after LOCK_TTL_SECONDS
        — APScheduler keeps running with the already-registered jobs
        regardless (the lock is only a boot gate, not a pre-trigger check).
        On recovery, the next worker acquires the lock automatically via
        _acquire_lock.
        """
        from app.redis_client import RedisKeys, get_redis
        redis = await get_redis()
        while self._running:
            try:
                await asyncio.sleep(LOCK_REFRESH_INTERVAL_SECONDS)
                if not self._running:
                    break
                if await self._compare_and_expire(redis, RedisKeys.scheduler_lock(), LOCK_TTL_SECONDS):
                    continue
                await self._heal_lost_lock(redis)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Scheduler lock refresh failed (will retry next tick)")

    async def _heal_lost_lock(self, redis) -> None:
        """The refresh found the lock not ours. Two cases (user test
        21.11.2026: the key was gone and the worker only warned, 60 times an
        hour, while any second worker could have started its own scheduler):

        - nobody holds it → take it back with SET NX (own id + heartbeat).
        - another worker holds it AND its heartbeat proves it alive → that
          worker runs the jobs now; stop ours (APScheduler + both loops),
          leave its lock and heartbeat alone.
        - another worker holds it but its heartbeat is gone (it died) →
          steal the lock now (same path as boot, _steal_stale_lock).
        - otherwise (heartbeat holds a different id) → keep running; the
          next tick retries. Yielding to an owner that may be dead would
          leave no scheduler anywhere once its lock expires.
        """
        from app.redis_client import RedisKeys

        lock_key = RedisKeys.scheduler_lock()
        if await redis.set(lock_key, self._owner_id, nx=True, ex=LOCK_TTL_SECONDS):
            await redis.set(
                RedisKeys.scheduler_lock_heartbeat(), self._owner_id, ex=LOCK_HEARTBEAT_TTL_SECONDS
            )
            logger.info("Scheduler lock was gone — re-acquired by this worker")
            return
        owner = await redis.get(lock_key)
        if owner == self._owner_id:
            return  # we won a race with ourselves: nothing to do
        heartbeat = await redis.get(RedisKeys.scheduler_lock_heartbeat())
        if owner is None or heartbeat != owner:
            if await self._steal_stale_lock(redis):
                logger.info("Scheduler lock owner had no heartbeat — taken over by this worker")
            else:
                logger.debug(
                    "Scheduler lock held by %r without its own heartbeat — keep running, retry next tick",
                    owner,
                )
            return
        logger.warning(
            "Scheduler lock is held by another worker (owner=%r) — stopping this "
            "worker's scheduler so jobs never run twice",
            owner,
        )
        self._running = False  # ends the refresh and heartbeat loops
        heartbeat = getattr(self, "_heartbeat_task", None)
        if heartbeat is not None:
            heartbeat.cancel()
            self._heartbeat_task = None
        self._scheduler.shutdown(wait=False)

    async def _heartbeat_loop(self):
        """Refreshes the short-TTL heartbeat key so other workers can tell
        we're still alive. Runs on a much tighter cadence than the main
        lock refresh — LOCK_HEARTBEAT_TTL_SECONDS is what bounds how long a
        crashed-without-stop() worker keeps its lock uncontested."""
        from app.redis_client import RedisKeys, get_redis
        redis = await get_redis()
        while self._running:
            try:
                await asyncio.sleep(LOCK_HEARTBEAT_INTERVAL_SECONDS)
                if not self._running:
                    break
                # Only the lock owner writes the heartbeat, so the key really
                # tells others whether the lock owner is alive.
                if await redis.get(RedisKeys.scheduler_lock()) != self._owner_id:
                    continue
                await redis.set(
                    RedisKeys.scheduler_lock_heartbeat(),
                    self._owner_id,
                    ex=LOCK_HEARTBEAT_TTL_SECONDS,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Scheduler lock heartbeat failed (will retry next tick)")

    async def _compare_and_expire(self, redis, key: str, ttl: int) -> bool:
        """EXPIRE ``key`` only if it still holds our owner id."""
        from redis.exceptions import WatchError

        async with redis.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(key)
                current = await pipe.get(key)
                if current != self._owner_id:
                    # Not ours any more: the caller decides (re-acquire or
                    # yield) and logs that, once — no warning per tick here.
                    await pipe.unwatch()
                    return False
                pipe.multi()
                pipe.expire(key, ttl)
                await pipe.execute()
                return True
            except WatchError:
                return False

    async def _release_lock_if_owner(self, redis) -> bool:
        """Compare-and-delete: only remove the lock if it still holds our
        owner id.

        Without this check, a worker whose stop() runs late (it was itself
        SIGKILLed mid-shutdown on an earlier attempt, or its stop() call was
        simply delayed) could delete the lock a NEWER worker has since
        acquired — see the 11.09.2026 incident this fixes."""
        from redis.exceptions import WatchError

        from app.redis_client import RedisKeys

        key = RedisKeys.scheduler_lock()
        async with redis.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(key)
                current = await pipe.get(key)
                if current != self._owner_id:
                    await pipe.unwatch()
                    if current is not None:
                        logger.warning(
                            "Scheduler lock now owned by a different worker "
                            "(owner=%r) — skipping delete",
                            current,
                        )
                    return False
                pipe.multi()
                pipe.delete(key)
                pipe.delete(RedisKeys.scheduler_lock_heartbeat())
                await pipe.execute()
                return True
            except WatchError:
                return False

    async def start(self):
        """Start the service — Redis lock prevents double-start across multiple workers.

        If the lock is held, we wait with retry (see _acquire_lock). This means
        an abrupt container restart is no longer a killer scenario: the old lock
        expires after LOCK_TTL_SECONDS at the latest and the new worker takes over
        (or sooner, via the heartbeat-based steal in _steal_stale_lock).
        """
        if not await self._acquire_lock():
            logger.warning(
                "Failed to acquire scheduler lock after %d attempts — service not started",
                LOCK_ACQUIRE_MAX_ATTEMPTS,
            )
            return
        self._scheduler.start()
        self._running = True
        await self._load_jobs_from_db()
        self._refresh_task = create_tracked_task(self._refresh_lock_loop())
        self._heartbeat_task = create_tracked_task(self._heartbeat_loop())
        logger.info("SchedulerService started")

    async def stop(self):
        """Stop the service."""
        if self._running:
            self._running = False
            if self._refresh_task is not None:
                self._refresh_task.cancel()
                self._refresh_task = None
            if self._heartbeat_task is not None:
                self._heartbeat_task.cancel()
                self._heartbeat_task = None
            self._scheduler.shutdown(wait=False)
            from app.redis_client import get_redis
            redis = await get_redis()
            await self._release_lock_if_owner(redis)
        logger.info("SchedulerService stopped")

    async def _load_jobs_from_db(self):
        """At startup, load all enabled jobs from the DB into APScheduler."""
        async with AsyncSession(engine, expire_on_commit=False) as session:
            result = await session.exec(
                select(ScheduledJob).where(ScheduledJob.enabled == True)  # noqa: E712
            )
            jobs = result.all()

        for job in jobs:
            self._register_job(job)
            logger.info("Loaded scheduled job: %s", job.name)

    def _build_trigger(self, job: ScheduledJob) -> tuple[str, dict]:
        """Build an APScheduler trigger from the job config."""
        # Collect optional start_date / end_date kwargs
        date_kwargs: dict = {}
        if job.start_date:
            date_kwargs["start_date"] = job.start_date
        if job.end_date:
            date_kwargs["end_date"] = job.end_date

        if job.schedule_type == "daily" and job.schedule_time:
            hour, minute = map(int, job.schedule_time.split(":"))
            # Explicit zone: the scheduler's default zone is fixed when the
            # service is built (at import); the operator zone is read now.
            return ("cron", {"hour": hour, "minute": minute,
                             "timezone": operator_tz(), **date_kwargs})
        elif job.schedule_type == "weekdays" and job.schedule_time:
            hour, minute = map(int, job.schedule_time.split(":"))
            return ("cron", {"hour": hour, "minute": minute, "day_of_week": "mon-fri",
                             "timezone": operator_tz(), **date_kwargs})
        elif job.schedule_type == "interval" and job.schedule_interval_hours:
            return ("interval", {"hours": job.schedule_interval_hours, **date_kwargs})
        elif job.schedule_type == "cron" and job.schedule_cron:
            from apscheduler.triggers.cron import CronTrigger
            trigger = CronTrigger.from_crontab(
                job.schedule_cron,
                timezone=operator_tz(),
            )
            # start_date / end_date are not easily injectable into a pre-built CronTrigger,
            # so we pass them as constructor kwargs instead by building directly.
            if date_kwargs:
                trigger = CronTrigger.from_crontab(
                    job.schedule_cron,
                    timezone=operator_tz(),
                    **date_kwargs,
                )
            # Return sentinel so _register_job knows to use the trigger object directly
            return ("__trigger_object__", {"__trigger__": trigger})
        elif job.schedule_type == "weekly_custom":
            from apscheduler.triggers.cron import CronTrigger
            # schedule_weekdays is [0,1,2,3,4] where 0=Mon (APScheduler: 0=mon)
            days = ",".join(str(d) for d in (job.schedule_weekdays or [0, 1, 2, 3, 4]))
            h, m = (job.schedule_time or "09:00").split(":")
            trigger = CronTrigger(
                day_of_week=days,
                hour=int(h),
                minute=int(m),
                timezone=operator_tz(),
                **date_kwargs,
            )
            return ("__trigger_object__", {"__trigger__": trigger})
        else:
            raise ValueError(
                f"Invalid schedule config for job {job.id}: "
                f"type={job.schedule_type}, time={job.schedule_time}, "
                f"interval={job.schedule_interval_hours}"
            )

    def _register_job(self, job: ScheduledJob):
        """Register a job in APScheduler."""
        try:
            trigger_type, trigger_kwargs = self._build_trigger(job)

            if trigger_type == "__trigger_object__":
                # Pre-built CronTrigger object (cron / weekly_custom)
                trigger_obj = trigger_kwargs["__trigger__"]
                self._scheduler.add_job(
                    self._execute_job,
                    trigger=trigger_obj,
                    id=str(job.id),
                    args=[str(job.id)],
                    replace_existing=True,
                )
            else:
                self._scheduler.add_job(
                    self._execute_job,
                    trigger=trigger_type,
                    id=str(job.id),
                    args=[str(job.id)],
                    replace_existing=True,
                    **trigger_kwargs,
                )
            create_tracked_task(self._update_next_run(str(job.id)))
        except Exception as e:
            logger.error("Failed to register job %s: %s", job.name, e)

    def _unregister_job(self, job_id: str):
        """Remove a job from APScheduler."""
        try:
            self._scheduler.remove_job(job_id)
        except Exception:
            pass

    async def _update_next_run(self, job_id: str):
        """Read next_run_at from APScheduler + write it to the DB."""
        await asyncio.sleep(0.1)
        ap_job = self._scheduler.get_job(job_id)
        if ap_job and getattr(ap_job, "next_run_time", None):
            async with AsyncSession(engine, expire_on_commit=False) as session:
                job = await session.get(ScheduledJob, uuid.UUID(job_id))
                if job:
                    job.next_run_at = ap_job.next_run_time
                    session.add(job)
                    await session.commit()

    async def _execute_job(self, job_id: str, retry_attempt: int = 0):
        """Execute a job + write a run record to the DB + SSE broadcast."""
        from app.models.scheduled_job_run import ScheduledJobRun
        from app.redis_client import RedisKeys
        from app.services.sse import broadcast

        async with AsyncSession(engine, expire_on_commit=False) as session:
            job = await session.get(ScheduledJob, uuid.UUID(job_id))
            if not job or not job.enabled:
                return

            # Snooze check: job is paused until snoozed_until
            now = datetime.now(timezone.utc)
            if job.snoozed_until and job.snoozed_until > now:
                logger.info(
                    "Job %s is snoozed until %s, skipping", job.id, job.snoozed_until
                )
                return  # No run record for snoozed jobs

            # Update drain (ADR-094 decision 7): a job that comes due while an
            # MC update runs starts no work now — it is recorded and caught up
            # once the drain is gone (update_drain.catch_up). No run record:
            # nothing ran.
            from app.services import update_drain

            drain = await update_drain.current(session)
            if drain.active:
                logger.info("Job %s is due during an MC update — deferred until it ends", job.name)
                await update_drain.defer(
                    update_drain.KIND_SCHEDULE, job_id,
                    bind=session.bind, run_id=drain.run_id,
                    detail={"retry_attempt": retry_attempt},
                )
                return

            logger.info("Executing job: %s (attempt %d)", job.name, retry_attempt)

            # Create run record
            run = ScheduledJobRun(
                job_id=uuid.UUID(job_id),
                started_at=datetime.now(timezone.utc),
                status="running",
                retry_attempt=retry_attempt,
            )
            session.add(run)
            await session.commit()
            await session.refresh(run)
            run_id = str(run.id)

        # SSE: job started
        await broadcast(
            RedisKeys.schedule_events(),
            "job.started",
            {"job_id": job_id, "run_id": run_id, "job_name": job.name},
        )

        success = False
        error = None
        detail: dict = {}

        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                job = await session.get(ScheduledJob, uuid.UUID(job_id))
                if not job:
                    return

                if job.action_type == "create_task":
                    success, error, detail = await self._do_create_task(session, job)

                elif job.action_type == "start_loop":
                    success, error, detail = await self._do_start_loop(session, job)

                else:
                    # Legacy action_type (chat_send, session_reset, api_call, run_meeting) — no longer supported
                    logger.warning(
                        "Job %s has legacy action_type '%s', skipping. Disable this job.",
                        job.id,
                        job.action_type,
                    )
                    success = False
                    error = f"Legacy action_type '{job.action_type}' no longer supported"

        except Exception as e:
            error = str(e)
            logger.error("Job %s failed: %s", job.name, e)

        finished_at = datetime.now(timezone.utc)

        # Update consecutive_failures + auto-disable if applicable
        async with AsyncSession(engine, expire_on_commit=False) as session:
            job = await session.get(ScheduledJob, uuid.UUID(job_id))
            if job:
                if success:
                    if job.consecutive_failures > 0:
                        job.consecutive_failures = 0
                        session.add(job)
                        await session.commit()
                else:
                    job.consecutive_failures = (job.consecutive_failures or 0) + 1
                    if job.consecutive_failures >= 3:
                        job.enabled = False
                        logger.warning(
                            "Job %s auto-disabled after %d consecutive failures",
                            job.id,
                            job.consecutive_failures,
                        )
                    session.add(job)
                    await session.commit()

        # Finalize run record
        async with AsyncSession(engine, expire_on_commit=False) as session:
            run = await session.get(ScheduledJobRun, uuid.UUID(run_id))
            if run:
                run.finished_at = finished_at
                run.status = "success" if success else "failed"
                run.error = error
                run.detail = detail if detail else None
                session.add(run)

            # Update last_run_* on ScheduledJob (backward compat)
            job = await session.get(ScheduledJob, uuid.UUID(job_id))
            if job:
                job.last_run_at = finished_at
                job.last_run_status = "success" if success else "failed"
                job.last_run_error = error
                session.add(job)

            await session.commit()

        # Prune run history
        await self._prune_run_history(job_id)

        # Retry logic
        if not success and job.retry_max > 0 and retry_attempt < job.retry_max:
            await self._schedule_retry(job_id, retry_attempt + 1, job.retry_delay_minutes)

        # Failure notification
        if not success and job.notify_on_failure:
            await self._send_failure_notification(job, error)

        # Trigger dependent jobs if successful
        if success:
            await self._trigger_dependent_jobs(job_id)

        # SSE: job completed
        await broadcast(
            RedisKeys.schedule_events(),
            "job.completed",
            {
                "job_id": job_id,
                "run_id": run_id,
                "job_name": job.name,
                "status": "success" if success else "failed",
                "error": error,
            },
        )

        # Activity Feed
        async with AsyncSession(engine, expire_on_commit=False) as emit_session:
            await emit_event(
                emit_session,
                event_type="job.executed",
                title=(
                    f"Job: {job.name} — {'success' if success else 'failed'}"
                    + (f" ({error})" if error else "")
                ),
                severity="info" if success else "warning",
                detail={"job_id": job_id, "job_name": job.name, "run_id": run_id},
            )

        # Scheduler status → #dev-log (mc:discord:channel:jobs).
        # Previously a hardcoded job_channel_map = {Morning Briefing: briefing, ...}
        # posted "Erfolgreich ausgefuehrt." into the content channel and
        # blocked the channel for the actual job output
        # (the real briefing comes from the researcher itself). 2026-05-18.
        try:
            from app.services.discord_router import get_channel_id
            from app.services.discord import send_to_discord_channel
            ch_id = await get_channel_id("jobs")
            if ch_id:
                status_emoji = "✅" if success else "❌"
                desc = "Erfolgreich ausgefuehrt." if success else (
                    f"Fehlgeschlagen — {error or 'unbekannt'}"
                )
                await send_to_discord_channel(ch_id, embed={
                    "title": f"{status_emoji} Job: {job.name}",
                    "description": desc,
                    "color": 0x00CC88 if success else 0xEF4444,
                })
        except Exception:
            logger.warning("Scheduler Discord-Push fehlgeschlagen", exc_info=True)

        await self._update_next_run(job_id)

    async def _prune_run_history(self, job_id: str, max_runs: int = 50):
        """Delete old run records — max. 50 per job."""
        from sqlalchemy import delete as sa_delete
        from app.models.scheduled_job_run import ScheduledJobRun

        async with AsyncSession(engine, expire_on_commit=False) as session:
            result = await session.exec(
                select(ScheduledJobRun.id)
                .where(ScheduledJobRun.job_id == uuid.UUID(job_id))
                .order_by(ScheduledJobRun.started_at.desc())
            )
            all_ids = result.all()
            if len(all_ids) > max_runs:
                ids_to_delete = all_ids[max_runs:]
                await session.exec(
                    sa_delete(ScheduledJobRun).where(
                        ScheduledJobRun.id.in_(ids_to_delete)
                    )
                )
                await session.commit()

    async def _schedule_retry(self, job_id: str, attempt: int, delay_minutes: int):
        """One-off retry job after delay_minutes."""
        from apscheduler.triggers.date import DateTrigger

        run_at = datetime.now(timezone.utc) + timedelta(minutes=delay_minutes)
        retry_id = f"{job_id}:retry:{attempt}:{int(run_at.timestamp())}"
        self._scheduler.add_job(
            self._execute_job,
            trigger=DateTrigger(run_date=run_at),
            id=retry_id,
            args=[job_id, attempt],
            replace_existing=True,
        )
        logger.info("Scheduled retry %d for job %s at %s", attempt, job_id, run_at)

    async def _trigger_dependent_jobs(self, completed_job_id: str):
        """Trigger all jobs that depend on this job."""
        async with AsyncSession(engine, expire_on_commit=False) as session:
            result = await session.exec(
                select(ScheduledJob).where(
                    ScheduledJob.depends_on_job_id == uuid.UUID(completed_job_id),
                    ScheduledJob.enabled == True,  # noqa: E712
                )
            )
            dependent_jobs = result.all()
        for dep in dependent_jobs:
            logger.info("Triggering dependent job: %s", dep.name)
            create_tracked_task(self._execute_job(str(dep.id)))

    async def _send_failure_notification(self, job: ScheduledJob, error: str | None):
        """Operator notification on job failure (reports adapter: Telegram + Slack)."""
        try:
            from app.services.operator_reports import send_report
            await send_report(
                f"<b>Job fehlgeschlagen: {job.name}</b>\n"
                f"Error: {error or 'unbekannt'}"
            )
        except Exception as e:
            logger.warning("Failure notification failed: %s", e)

    async def _do_create_task(
        self, session: AsyncSession, job: ScheduledJob
    ) -> tuple[bool, str | None, dict]:
        """Create a task via create_task_internal + active dispatch."""
        from app.services.task_create import create_task_internal

        # Payload from task_payload (new), with fallback to legacy fields
        payload = job.task_payload or {}
        board_id = payload.get("board_id") or job.task_board_id
        title = payload.get("title") or job.task_title or job.name
        priority = payload.get("priority") or job.task_priority or "medium"
        skip_review = (
            payload["skip_review"]
            if "skip_review" in payload
            else job.task_skip_review
        )
        description = payload.get("description")
        assigned_agent_id_raw = payload.get("assigned_agent_id")

        # Fallback: agent_id from the job field (for legacy jobs)
        if not assigned_agent_id_raw and job.agent_id:
            assigned_agent_id_raw = str(job.agent_id)

        # Add Discord note to description (backward compat)
        if job.discord_channel_id:
            channel_label = job.discord_channel_name or job.discord_channel_id
            discord_note = (
                f"\n\n📤 Discord Delivery: Sende das Ergebnis an Discord Channel "
                f"**#{channel_label}** (ID: `{job.discord_channel_id}`)"
            )
            description = (description or job.message or title) + discord_note

        if not board_id:
            return False, f"Job {job.id} has no board_id in task_payload or task_board_id", {}

        try:
            assigned_agent_id = (
                uuid.UUID(str(assigned_agent_id_raw)) if assigned_agent_id_raw else None
            )
            # ADR-052: the job form shares TaskFormFields with the task form —
            # project_id/repo_id from the template must not be silently
            # dropped at run time (the repo determines clone + working rules).
            # The UI stores the template as camelCase, older payloads possibly
            # as snake_case — read both.
            project_id_raw = payload.get("project_id") or payload.get("projectId")
            repo_id_raw = payload.get("repo_id") or payload.get("repoId")
            extra_fields = {}
            if repo_id_raw:
                extra_fields["repo_id"] = uuid.UUID(str(repo_id_raw))
            task = await create_task_internal(
                session,
                board_id=uuid.UUID(str(board_id)),
                title=title,
                description=description,
                priority=priority,
                skip_review=bool(skip_review),
                is_auto_created=True,
                auto_reason=f"scheduled:{job.name}",
                assigned_agent_id=assigned_agent_id,
                project_id=uuid.UUID(str(project_id_raw)) if project_id_raw else None,
                report_back_enabled=bool(job.discord_channel_id),
                report_back_channel="discord" if job.discord_channel_id else None,
                extra_fields=extra_fields or None,
                dispatch=True,
            )
            return True, None, {"task_id": str(task.id), "task_title": task.title}
        except Exception as e:
            return False, str(e), {}

    async def _do_start_loop(
        self, session: AsyncSession, job: ScheduledJob
    ) -> tuple[bool, str | None, dict]:
        """Starts a Loop (ADR-051 L2) via the shared start service — same
        code path as the operator's /loops/{id}/start endpoint. A loop
        that's already running is a no-op (not an error): the schedule may
        simply fire again while a previous run is still in progress."""
        from app.models.loop import Loop, TERMINAL_LOOP_STATUSES
        from app.services.loop_runner import LoopAlreadyActiveError, start_loop

        payload = job.task_payload or {}
        # Tolerant camelCase/snake_case like project_id/repo_id above (ADR-052 lesson).
        loop_id_raw = payload.get("loop_id") or payload.get("loopId")
        if not loop_id_raw:
            return False, f"Job {job.id} (start_loop) has no loop_id in task_payload", {}
        try:
            loop_id = uuid.UUID(str(loop_id_raw))
        except (ValueError, TypeError):
            return False, f"Invalid loop_id: {loop_id_raw!r}", {}

        loop = await session.get(Loop, loop_id)
        if not loop:
            return False, f"Loop {loop_id} not found", {}

        if loop.status == "running":
            logger.info("Scheduler start_loop: loop %s is already running — no-op", loop.id)
            return True, None, {"loop_id": str(loop.id), "action": "noop_already_running"}
        if loop.status in TERMINAL_LOOP_STATUSES:
            return False, (
                f"Loop '{loop.name}' is finished ({loop.status}) — "
                "cannot be started"
            ), {}

        try:
            await start_loop(session, loop)
        except (LoopAlreadyActiveError, ValueError) as e:
            return False, str(e), {}
        return True, None, {"loop_id": str(loop.id), "action": "started"}

    async def _resolve_agent_id(self, session: AsyncSession, job: ScheduledJob) -> str | None:
        """Get agent_id from the job, or look it up by name."""
        if job.agent_id:
            return str(job.agent_id)
        if job.agent_name:
            from app.models.agent import Agent
            result = await session.exec(
                select(Agent).where(Agent.name == job.agent_name)
            )
            agent = result.first()
            return str(agent.id) if agent else None
        return None

    # ── Public API ─────────────────────────────────────────────────────────

    async def add_job(self, job: ScheduledJob):
        if job.enabled:
            self._register_job(job)

    async def update_job(self, job: ScheduledJob):
        self._unregister_job(str(job.id))
        if job.enabled:
            self._register_job(job)

    async def remove_job(self, job_id: str):
        self._unregister_job(job_id)

    async def trigger_now(self, job_id: str):
        create_tracked_task(self._execute_job(job_id))

    async def execute_deferred(self, job_id: str, retry_attempt: int = 0) -> None:
        """Run a job the update drain held back (update_drain.catch_up).
        Goes through the normal path, so a drain that came back in the
        meantime defers it again; a held-back retry keeps its attempt number."""
        await self._execute_job(job_id, retry_attempt)


scheduler = SchedulerService()
