"""Hook registry — the ONLY coupling direction Vertical → Core.

Core code calls the hook lists without knowing whether a vertical has
populated them. Verticals register their callables in ``register(app)``.
Empty lists = no-op (stripped public release).

This module deliberately lives in core (never stripped) and imports
NOTHING from vertical packages itself.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable

# Async hooks, called after a task transitions to status=done.
# Signature: async (session, task) -> None. Errors are logged and
# swallowed by the caller (vertical sync must never break the task flow).
task_done_hooks: list[Callable[..., Awaitable[None]]] = []

# TOOLS.md extra sections: (scope_string, builder) — builder(ctx) -> str.
# tools_md_builder only renders the section if the agent has the scope.
tools_md_sections: list[tuple[str, Callable[[dict], str]]] = []


async def run_task_done_hooks(session: Any, task: Any) -> None:
    """Run all task_done_hooks; log errors, never propagate."""
    import logging

    logger = logging.getLogger("mc.verticals.hooks")
    for hook in task_done_hooks:
        try:
            await hook(session, task)
        except Exception:
            logger.exception("task_done hook %s failed", getattr(hook, "__name__", hook))


# Async predicates, asked before the generic completion callback to the board
# lead (task_lifecycle._notify_lead_on_completion: system_notify comment, DM to
# the lead, optional Telegram notice). Signature: async (session, task) -> bool.
# True = the vertical owns the follow-up of this task itself, so the lead is
# NOT woken (e.g. bench_studio: the operator judges bench results in the
# Bench Studio; a lead callback only burns cloud tokens — W0.11, 22.10.2026).
# Self-filtering: return False for tasks that are not yours. A raising
# predicate counts as False — the callback then runs exactly as before
# (fail-open to the old behaviour, a broken vertical never swallows it).
# The caller passes a session used only for the predicates (read-only use
# expected), so a database error in a predicate cannot break the callback.
completion_callback_skip_hooks: list[Callable[..., Awaitable[bool]]] = []


async def completion_callback_skipped_by(session: Any, task: Any) -> str | None:
    """Name of the first skip hook that claims `task`, or None (callback runs)."""
    import logging

    logger = logging.getLogger("mc.verticals.hooks")
    for hook in completion_callback_skip_hooks:
        try:
            if await hook(session, task):
                return getattr(hook, "__name__", repr(hook))
        except Exception:
            logger.exception(
                "completion_callback skip hook %s failed — callback runs as usual",
                getattr(hook, "__name__", hook),
            )
    return None


# Async providers asked before a task's workspace is prepared for dispatch
# (task_context_builder.setup_git_workspace_for_dispatch and its cli-bridge
# twin cli_bridge_runner._resolve_workspace). Signature:
#   async (session, task, agent) -> str | None
# A str = the HOST path of a folder the vertical prepared for this task; the
# core then uses it as task.workspace_path and skips its git/worktree setup.
# None = not mine (self-filtering), the normal path runs. Used by bench_studio
# so a benchmark starts in an empty folder instead of a worktree of the
# shared ad-hoc scratch repo (fairness, live finding 28.10.2026). A raising
# provider is logged and counts as None — the normal path runs.
task_workspace_providers: list[Callable[..., Awaitable[str | None]]] = []


async def provide_task_workspace(session: Any, task: Any, agent: Any) -> str | None:
    """First workspace a provider prepared for ``task``, or None."""
    import logging

    logger = logging.getLogger("mc.verticals.hooks")
    for provider in task_workspace_providers:
        try:
            path = await provider(session, task, agent)
        except Exception:
            logger.exception(
                "task_workspace provider %s failed — normal workspace setup runs",
                getattr(provider, "__name__", provider),
            )
            continue
        if path:
            return path
    return None


# Async hooks, called when a task lands in status=review, before the generic
# "wait for a human reviewer" flow runs (task_lifecycle.handle_human_review_
# handoff). Signature: async (session, task) -> bool. Return True when the
# hook fully handled/finalized the task itself (e.g. bench_studio finalizing
# a one-shot bench task straight to done) — the caller then skips its own
# default review-wait side effects. Return False for a no-op / self-filtered
# skip. Errors are logged and swallowed (treated as False, i.e. "not
# handled") — a broken hook falls back to the normal human-review flow
# instead of breaking the request.
task_review_hooks: list[Callable[..., Awaitable[bool]]] = []


async def run_task_review_hooks(session: Any, task: Any) -> bool:
    """Run all task_review_hooks; first True wins. Log errors, never propagate."""
    import logging

    from fastapi import HTTPException

    logger = logging.getLogger("mc.verticals.hooks")
    for hook in task_review_hooks:
        try:
            if await hook(session, task):
                return True
        except HTTPException as e:
            if e.status_code == 409:
                # A hook (e.g. system_finalize_task_done) lost a
                # lock_and_set() race — expected/retryable, not a hook bug
                # (PR #478 review, m9). logger.exception() below would make
                # this indistinguishable from a genuine broken hook; this
                # branch keeps the same "not handled, fall back to the
                # normal human-review flow" behavior but says honestly what
                # happened.
                logger.info(
                    "task_review hook %s lost a lock_and_set() race for "
                    "task %s (409) — falling back to normal review flow",
                    getattr(hook, "__name__", hook), getattr(task, "id", task),
                )
            else:
                logger.exception("task_review hook %s failed", getattr(hook, "__name__", hook))
        except Exception:
            logger.exception("task_review hook %s failed", getattr(hook, "__name__", hook))
    return False


# Async hooks, called after an x_post approval is resolved — approved AND
# rejected. Signature:
#   async (session, approval, resolution_status: str, result: dict | None) -> None
# `result` is the x_publisher result dict when the post was attempted
# (approve path), None on reject. Registered by verticals (e.g. bench_studio
# flips its challenge to `published`). Errors are logged and swallowed.
x_post_resolved_hooks: list[Callable[..., Awaitable[None]]] = []


async def run_x_post_resolved_hooks(
    session: Any, approval: Any, resolution_status: str, result: Any
) -> None:
    """Run all x_post_resolved_hooks; log errors, never propagate."""
    import logging

    logger = logging.getLogger("mc.verticals.hooks")
    for hook in x_post_resolved_hooks:
        try:
            await hook(session, approval, resolution_status, result)
        except Exception:
            logger.exception(
                "x_post_resolved hook %s failed", getattr(hook, "__name__", hook)
            )


# Async providers, called when a bench challenge's detail is fetched, that
# contribute extra action buttons to the operator UI. Signature:
#   async (session, challenge, entries) -> list[dict]
# Each dict is an action descriptor:
#   {
#     "id": str,               # stable key, used as the React list key
#     "label": str,            # button text
#     "style": "default" | "primary" | "danger",
#     "method": "POST",        # HTTP method for the click handler
#     "endpoint": str,         # absolute API path, e.g. "/api/v1/x/..."
#                               # — provider substitutes any {id}-style
#                               # placeholders itself before returning
#     "confirm": str | None,   # optional confirm-dialog text before firing
#     "disabled": bool,
#     "disabled_reason": str | None,
#     "busy": bool,             # show a spinner + force-disable (e.g. a
#                                # background job for this challenge is
#                                # already running)
#   }
# Registered by verticals (e.g. a private catalog_publisher overlay adding a
# "Publish" button). Empty providers list = no actions, nothing renders.
challenge_actions_providers: list[Callable[..., Awaitable[list[dict]]]] = []


async def collect_challenge_actions(session: Any, challenge: Any, entries: Any) -> list[dict]:
    """Run all challenge_actions_providers and concatenate their results.

    A raising provider is logged and skipped (its actions are simply
    omitted) — one broken vertical must never break the challenge detail
    endpoint for everyone else.
    """
    import logging

    logger = logging.getLogger("mc.verticals.hooks")
    actions: list[dict] = []
    for provider in challenge_actions_providers:
        try:
            actions.extend(await provider(session, challenge, entries))
        except Exception:
            logger.exception(
                "challenge_actions provider %s failed", getattr(provider, "__name__", provider)
            )
    return actions


# Async hooks, called after an Approval is resolved — approved, rejected,
# OR expired — whose action_type has NO dedicated core handler (x_post has
# its own hook call inside _handle_x_post_resolution — see approvals.py's
# is_core_handled() for the core-handled types; a registered kind of
# services/request_kinds never reaches these hooks, ADR-110 §8).
# Signature: async (session, approval, resolution_status: str) -> None,
# where resolution_status is one of "approved" | "rejected" | "expired".
# Fired from all three approval-resolution pathways that exist in core:
# the operator PATCH endpoint (resolve_approval), the Telegram quick-resolve
# link (quick_resolve_confirm), and the watchdog's silent auto-expiry
# (_check_expired_approvals) — a broken/missing call on any one of them
# means overlay verticals silently miss that resolution path (2026-07-16
# review finding: expiry originally fired no hook at all). Lets overlay
# verticals react to their own custom approval action_types (e.g. a
# "catalog_publish" approval) without core needing to know they exist.
# Errors are logged and swallowed.
approval_resolved_hooks: list[Callable[..., Awaitable[None]]] = []


async def run_approval_resolved_hooks(session: Any, approval: Any, resolution_status: str) -> None:
    """Run all approval_resolved_hooks; log errors, never propagate."""
    import logging

    logger = logging.getLogger("mc.verticals.hooks")
    for hook in approval_resolved_hooks:
        try:
            await hook(session, approval, resolution_status)
        except Exception:
            logger.exception(
                "approval_resolved hook %s failed", getattr(hook, "__name__", hook)
            )


# Async providers for the Home page alert strip ("something needs a look").
# Signature: async (session) -> list[dict]. Each dict is one alert:
#   {
#     "id": str,                          # stable key (React list key)
#     "severity": "info" | "warning" | "critical",
#     "title": str | {"de": str, "en": str},   # one line, operator language
#     "detail": str | {"de": str, "en": str} | None,  # optional hover text
#     "href": str | None,                 # optional in-app link, e.g. "/x"
#   }
# Pull-based on purpose: the alert is computed from live state on every
# Home load, so it disappears by itself once the cause is fixed — no
# "resolved" bookkeeping, no stale banner. Registered by verticals whose
# background feeds can go quiet without anyone noticing (e.g. a crawler
# that was switched off). A raising provider is logged and skipped, and a
# malformed alert is dropped — one broken vertical must never break Home.
home_alert_providers: list[Callable[..., Awaitable[list[dict]]]] = []

_HOME_ALERT_SEVERITIES = ("info", "warning", "critical")


def _normalize_home_alert(raw: Any) -> dict | None:
    """Return a clean alert dict, or None if the provider sent garbage."""
    if not isinstance(raw, dict):
        return None
    alert_id = raw.get("id")
    title = raw.get("title")
    if not isinstance(alert_id, str) or not alert_id:
        return None
    if not (isinstance(title, str) and title) and not (
        isinstance(title, dict) and any(isinstance(v, str) and v for v in title.values())
    ):
        return None
    severity = raw.get("severity")
    if severity not in _HOME_ALERT_SEVERITIES:
        severity = "warning"
    href = raw.get("href")
    # In-app links only: an alert must not become an off-site redirect.
    if not (isinstance(href, str) and href.startswith("/") and not href.startswith("//")):
        href = None
    detail = raw.get("detail")
    if not isinstance(detail, (str, dict)):
        detail = None
    return {"id": alert_id, "severity": severity, "title": title, "detail": detail, "href": href}


async def collect_home_alerts(session: Any) -> list[dict]:
    """Run all home_alert_providers; skip raising ones, drop malformed alerts."""
    import logging

    logger = logging.getLogger("mc.verticals.hooks")
    alerts: list[dict] = []
    for provider in home_alert_providers:
        try:
            raw_alerts = await provider(session)
        except Exception:
            logger.exception(
                "home_alert provider %s failed", getattr(provider, "__name__", provider)
            )
            continue
        for raw in raw_alerts or []:
            alert = _normalize_home_alert(raw)
            if alert is None:
                logger.warning(
                    "home_alert provider %s sent a malformed alert — dropped",
                    getattr(provider, "__name__", provider),
                )
                continue
            alerts.append(alert)
    return alerts


# Long-running background loops a vertical needs in the API process (e.g.
# bench_studio's orphan sweep). Signature: a zero-argument callable that
# returns a coroutine which runs until cancelled. The API lifespan starts
# every entry once (start_background_loops) and cancels them on shutdown
# (stop_background_loops). API process only: the mc-worker never runs the
# vertical discovery, and vertical state machines (render/compose fan-out)
# already live in the API process. A loop must handle its own errors; a
# factory that raises is logged and skipped so one broken vertical never
# blocks the boot.
background_loops: list[Callable[[], Awaitable[None]]] = []


def start_background_loops() -> list[Any]:
    """Start every registered background loop as a tracked task."""
    import logging

    from app.utils import create_tracked_task

    logger = logging.getLogger("mc.verticals.hooks")
    tasks: list[Any] = []
    for factory in background_loops:
        name = getattr(factory, "__name__", repr(factory))
        try:
            tasks.append(create_tracked_task(factory(), name=f"vertical:{name}"))
        except Exception:
            logger.exception("vertical background loop %s failed to start", name)
    return tasks


async def stop_background_loops(tasks: list[Any]) -> None:
    """Cancel the tasks start_background_loops returned and wait for them."""
    import asyncio

    for task in tasks:
        if not task.done():
            task.cancel()
    for task in tasks:
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
