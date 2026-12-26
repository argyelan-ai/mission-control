"""Command registry + handlers for `mc` CLI.

Each command mirrors an agent-scoped backend endpoint. The registry is also
introspected by `backend/tests/test_mc_cli_endpoints.py` — add a SPEC entry
whenever a new agent-scoped endpoint must be reachable from agents.
"""
from __future__ import annotations

import pathlib

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .client import Client
from .config import Config
from .errors import CLIError, ServerError, UsageError


@dataclass(frozen=True)
class CommandSpec:
    """Metadata for one `mc <sub>` command.

    `endpoints` is the set of backend routes this command can hit (some
    commands fan out across multiple — e.g. checklist add/done/list).
    """
    name: str
    help: str
    endpoints: tuple[str, ...]
    scope: str  # primary scope required on the backend
    handler: Callable[[argparse.Namespace, Client, Config], int]
    add_args: Callable[[argparse.ArgumentParser], None] = field(
        default=lambda p: None
    )


# ── Helpers ───────────────────────────────────────────────────────────────

def _emit(data) -> None:
    """Print JSON result to stdout (or a one-line summary if small)."""
    if data is None:
        return
    if isinstance(data, dict) and "id" in data:
        print(data.get("id"))
        return
    print(json.dumps(data, indent=2, default=str))


def _require_result(resp, *, verb: str) -> Any:
    """A writing verb must not end with 0 without proof.

    Second layer on top of `client._send` (see its docstring): `_send` already
    fails hard on an empty 2xx body. This holds the contract of the verbs
    themselves — `patch`/`review`/`delegate`/`group-doc` exist FOR the proof
    (new status, verdict, created card). If `None` arrives here anyway,
    the effect is unproven and an exit 0 would be a lie: exactly the shape
    in which an `mc delegate` without a card looked like a success (live incident).
    """
    if resp is None:
        raise ServerError(
            f"{verb}: server acknowledges the call but returns no result — "
            f"the effect is unproven. Check the state with `mc task` or "
            f"`mc detail` before you repeat the call."
        )
    return resp


def resolve_text_arg(value: str | None, *, verb: str) -> str:
    """Text from an argument, or from stdin when it is `-` (or absent).

    One convention for every verb that takes prose. It used to be three
    convention*s*: `mc telegram` read stdin on `-`, `mc pdf --file -` did too,
    and `mc msg`/`mc ask` did not — they took the dash literally. On
    2026-07-30 an agent answered the operator with a heredoc:

        mc msg - << 'EOF'
        <a long, carefully written reply>
        EOF

    …and MC stored a message whose entire body was "-". The API answered 201
    with a message id, so from the agent's side it looked like it had spoken.
    It had not. The operator saw a bare dash.

    The agent was not being careless — it had `mc msg --help` open and still
    trusted the convention it had seen work elsewhere in the same tool. An
    inconsistent CLI earns exactly that mistake, so the fix belongs here and
    not in anybody's instructions.

    A lone `-` with nothing piped in is a usage error, never an empty post:
    silently sending "" would repeat the original bug in a quieter voice.
    """
    if value not in (None, "", "-"):
        return value.strip()
    if sys.stdin.isatty():
        raise UsageError(
            f"No text. Use `mc {verb} \"<text>\"` or pipe/heredoc via `-`."
        )
    text = sys.stdin.read().strip()
    if not text:
        raise UsageError(
            f"Empty text from stdin. Use `mc {verb} \"<text>\"` or pipe/heredoc via `-`."
        )
    return text


def _local_git_head() -> tuple[str | None, str | None]:
    """(sha, branch) of the git checkout `mc` runs in — or (None, None).

    Evidence for the server's proof gate (Beweis-Tor): on review/done the
    backend compares this SHA with the PR head on GitHub ("did you push what
    you report?"). Only sent with a real branch name: the backend skips the
    comparison when the branch is not the PR's branch, so an unrelated
    checkout cannot raise a false alarm. Detached HEAD / no git → nothing.
    """
    import subprocess

    try:
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5,
        )
        if sha.returncode != 0:
            return None, None
        branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    name = branch.stdout.strip() if branch.returncode == 0 else ""
    if not name or name == "HEAD":
        return None, None
    return sha.stdout.strip() or None, name


def _patch_status(client: Client, cfg: Config, status: str, **extra) -> int:
    board_id, task_id = cfg.require_task_context()
    if status in ("review", "done") and "head_sha" not in extra:
        extra["head_sha"], extra["head_branch"] = _local_git_head()
    body = {"status": status, **{k: v for k, v in extra.items() if v is not None}}
    resp = client.request("PATCH", f"/api/v1/agent/boards/{board_id}/tasks/{task_id}", body=body)
    _emit(_require_result(resp, verb=f"status change to '{status}'"))
    return 0


# ── Status commands (ack / done / review / blocked / failed) ──────────────

def _cmd_ack(args, client, cfg):
    """Task-ACK — idempotent.

    If poll.sh already claimed the task via /me/poll, the status is
    already `in_progress` and the agent gets "Invalid status transition:
    In Progress -> In Progress". For the agent this is a confusing
    false negative — it HAS acked (poll.sh sets ack_at automatically),
    but the CLI reports an error. Therefore: treat 400 "In Progress -> In Progress" as
    success.

    Context update (W5-E, 2026-09-11): after the ACK the CLI writes
    TASK_ID/BOARD_ID/X_DISPATCH_ATTEMPT_ID of the ACKED card into the context
    file (MC_CONTEXT_ENV_PATH, legacy /tmp/mc-context.env). Without that, all
    following verbs
    (`mc patch`, `mc comment`, …) would work on the card from the OLD context —
    dangerous, because the backend's stale check does not fail
    as long as the old attempt ID is still valid, it hits the WRONG card
    instead. `mc ack <task-id>` with an explicit ID is the typical
    trigger: with_task_id only overrides cfg.task_id, BOARD_ID and
    attempt ID stayed with the predecessor.

    The PATCH itself carries the attempt ID of the TARGET task (header binding
    as in _cmd_park): the detail GET returns the dispatch_attempt_id of the
    acked card; if it differs from the local cfg, the
    client is bound to it — otherwise 409 "Stale dispatch_attempt_id".

    Case distinction heal/reject (W5-E follow-up, 2026-09-11):
    cfg.context_task_id is the card the currently HELD
    attempt header belongs to (Config.__post_init__ couples it with task_id;
    with_task_id leaves it untouched).
      Case (a) FOREIGN card  — context_task_id != target: my attempt ID
        never said anything about the target. Adopting is the cure
        (exactly the live bug PR #511 solves).
      Case (b) OWN card re-dispatched — context_task_id == target, but
        the attempt ID differs: _maybe_redispatch_orphaned_run
        (routers/agents.py) gives a card considered orphaned a
        FRESH attempt ID — status stays in_progress, same agent,
        run_control untouched. The attempt ID is the ONLY feature
        that separates the old run from the new one; adopting would mean the old run
        takes over the identity of the new one and keeps writing with a valid
        header for its entire remaining lifetime. Therefore reject LOUDLY
        here (UsageError), do not overwrite silently.

    Card assigned but never actively dispatched (dispatch_attempt_id=None,
    e.g. the lead assigned via UI without a dispatch cycle): the GET returns
    None, the CLI does NOT blindly ack with its old header but
    without an attempt header — the backend accepts the PATCH (missing-header
    path; phase B only enforces when task.dispatch_attempt_id is set) and
    stamps ack_at/current_task_id itself on the in_progress set. The
    context file then gets BOARD_ID + TASK_ID and an empty attempt ID,
    so that no stale value is left over for follow-up calls.
    """
    board_id, task_id = cfg.require_task_context()
    detail = client.request(
        "GET", f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/detail"
    )
    target_attempt = (
        detail.get("dispatch_attempt_id") if isinstance(detail, dict) else None
    )
    same_card = (
        cfg.context_task_id is not None and cfg.context_task_id == task_id
    )
    same_card_redispatched = (
        same_card
        and bool(cfg.dispatch_attempt_id)
        and bool(target_attempt)
        and target_attempt != cfg.dispatch_attempt_id
    )
    if not same_card_redispatched and target_attempt != cfg.dispatch_attempt_id and (
        target_attempt or cfg.dispatch_attempt_id
    ):
        # Case (a) + special cases: foreign card (my header says nothing
        # about the target) OR own card without a held header
        # (cfg.dispatch_attempt_id empty — no ownership claim, the
        # backend detail is the truth). Rebind in both directions:
        # target has a DIFFERENT attempt ID → set the header to the target ID;
        # target has NONE (assigned, never dispatched) → omit the header
        # entirely (backend only enforces the check when
        # task.dispatch_attempt_id is set, a stale header of a foreign card
        # would be noise at best, a 409 at worst).
        #
        # Case (b) stays EXCLUDED: the PATCH below goes out WITH the
        # own (old) header — the server 409 is the real
        # rejection and is translated into plain text below.
        from dataclasses import replace as _replace
        client = type(client)(_replace(
            cfg,
            dispatch_attempt_id=target_attempt,
            context_task_id=task_id,
        ))
        cfg = client.cfg
    already_in_progress = False
    try:
        _patch_status(client, cfg, "in_progress")
    except Exception as e:
        msg = str(e)
        if same_card_redispatched and (
            "409" in msg or "Stale" in msg or "dispatch_attempt" in msg
        ):
            # Case (b) REJECT: THIS card was re-dispatched under me
            # (e.g. poll_orphan_run rotates the attempt ID, status stays
            # in_progress, same agent, run_control untouched — the
            # server guard is the ONLY thing that separates the old run from the new one).
            # Plain text with both IDs instead of a raw 409.
            raise UsageError(
                f"Task {task_id} was re-dispatched since you started holding it: "
                f"your attempt ID is {cfg.dispatch_attempt_id!r}, currently "
                f"it is {target_attempt!r}. Your run is stale — do not keep working "
                "on this card; start a fresh run "
                "or contact the operator (`mc blocked`)."
            ) from e
        if "In Progress" in msg and "In Progress" in msg.replace("In Progress", "", 1):
            # Idempotent success: task was already in_progress.
            already_in_progress = True
        else:
            raise
    if already_in_progress:
        print(task_id)
    # Write the context file AFTER the successful ACK — with the
    # TARGET context (also in the idempotent case). board_id comes from the backend
    # detail, not from the old env: `mc ack <id>` with an explicit ID and
    # a wrong BOARD_ID env stays correct this way.
    _write_context_file(
        task_id=task_id,
        board_id=(detail.get("board_id") if isinstance(detail, dict) else None) or board_id,
        # Case (b) does not carry anything over from the target: the ACK with the own
        # header failed (in real operation) on the server 409 — the
        # context keeps the OWN state, nothing is adopted.
        attempt_id=(
            cfg.dispatch_attempt_id or "" if same_card_redispatched
            else target_attempt or ""
        ),
    )
    return 0


def _write_context_file(*, task_id: str, board_id: str, attempt_id: str) -> str:
    """Writes the context file (MC_CONTEXT_ENV_PATH, legacy
    /tmp/mc-context.env; poll.sh format). Returns the path.

    Errors are LOUD: if writing fails, the next `mc` call
    would silently keep working on the old context — exactly the W5-E bug.
    Hence UsageError (exit != 0) instead of a stderr warning.

    W5 (2026-09-13): per-agent paths (~/.mc/agents/<slug>/mc-context.env)
    are created 0600 — attempt IDs are not meant for the world. The
    legacy /tmp path stays as before (poll.sh chmod 644).
    """
    from .config import DEFAULT_CONTEXT_ENV_PATH, context_env_path

    path = context_env_path()
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"TASK_ID={task_id}\n")
            f.write(f"BOARD_ID={board_id}\n")
            f.write(f"X_DISPATCH_ATTEMPT_ID={attempt_id}\n")
        if path != DEFAULT_CONTEXT_ENV_PATH:
            os.chmod(path, 0o600)
    except OSError as e:
        raise UsageError(
            f"{path} not writable: {e}. "
            "Subsequent mc calls would otherwise work on the OLD task — "
            "fix write permissions first, then continue working."
        ) from e
    return path


def _force_close_open_checklist(client: Client, cfg: Config) -> int:
    """Closes all open checklist items (status not in done|skipped).

    Used by `mc done --force` and `mc finish --force` when the agent
    deliberately decides to mark items as done en bloc — e.g. because the
    contents are de facto done but it forgot to call `mc checklist done <id>`.
    Reversible: items can be reopened via the backend.

    Returns: count of items closed.
    """
    board_id, task_id = cfg.require_task_context()
    base = f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/checklist"
    items = client.request("GET", base) or []
    if isinstance(items, dict):
        items = items.get("items") or items.get("checklist") or []
    pending = [
        i for i in items
        if (i.get("status") or "").lower() not in ("done", "skipped")
    ]
    for item in pending:
        item_id = item.get("id")
        if not item_id:
            continue
        client.request("PATCH", f"{base}/{item_id}", body={"status": "done"})
    return len(pending)


def _warn_report_gate_if_unmet(task: dict, target_status: str) -> None:
    """Early notice of the report requirement — mirror of the backend gate in
    agent_task_status.py (report-back hard gate): PATCH to 'done' is rejected
    with 422 as long as the operator report on a root task with
    `report_back_required=true` and an operator channel has not been sent.

    Field double life: the backend used to call the flag
    `report_sent_to_telegram`, now it is channel-neutral:
    `report_sent_to_operator`. A new backend returns only the
    new name in the task GET, an old one only the old name — we check BOTH (new name
    wins), otherwise the warning is silent after a backend deploy or
    never warns against an old backend.

    The channel set mirrors `is_operator_report_channel` in the backend: NULL,
    "telegram" (historical), "report"/"operator" (neutral) means
    operator delivery; anything else (e.g. "discord") is an explicitly
    different route and exempt from the gate.

    Only a stderr notice, NO abort: the backend stays the authority
    (the local task copy may be stale, e.g. report just sent).
    `is False` instead of a falsy check: if both fields are missing (backend without gate),
    we stay silent instead of warning wrongly.
    """
    sent = task.get("report_sent_to_operator")
    if sent is None:
        sent = task.get("report_sent_to_telegram")
    if (
        target_status == "done"
        and task.get("report_back_required")
        and not task.get("parent_task_id")
        and (task.get("report_back_channel") or "operator")
        in ("operator", "report", "telegram")
        and sent is False
    ):
        print(
            "# Note: report required — send `mc report \"…\"` first, "
            "otherwise the backend rejects with 422.",
            file=sys.stderr,
        )


def _cmd_done(args, client, cfg):
    if getattr(args, "force", False):
        closed = _force_close_open_checklist(client, cfg)
        if closed:
            import sys as _sys
            print(f"# --force: {closed} open checklist item(s) set to done", file=_sys.stderr)

    # Human-review gate: same downgrade as in `_preflight_finish` — the
    # task flag `human_review_required` is the operator's sign-off gate, the backend
    # otherwise rejects PATCH 'done' with 400 (bench studio incident 2026-07-12).
    _, _, base = _agent_base(cfg)
    task = client.request("GET", f"{base}/detail")
    if task.get("human_review_required"):
        if task.get("status") == "review":
            print(
                "# Task is already waiting for human review (operator) — status is already 'review', nothing to do",
                file=sys.stderr,
            )
            return 0
        print(
            "# Task requires human review (operator) — status is set to 'review' instead of 'done'",
            file=sys.stderr,
        )
        return _patch_status(client, cfg, "review")

    _warn_report_gate_if_unmet(task, "done")
    return _patch_status(client, cfg, "done", reviewer=getattr(args, "reviewer", None))


_FORCE_PROOF_GATE_NOTE = (
    " --force does NOT affect the server's proof gate (PR real, state "
    "pushed, CI green, commit after change, reviewer has commented)."
)

_REVIEWER_HELP = (
    "Reviewer whose verdict you rely on (MC agent name or "
    "GitHub login). The proof gate checks that they are not you and "
    "commented themselves (the PR author on GitHub does not count). Optional: "
    "the server determines the review evidence even without this."
)


def _add_done_args(p):
    _add_optional_task_id(p)
    p.add_argument(
        "--force",
        action="store_true",
        help=(
            "Automatically set open checklist items to done before the task "
            "is closed. Without --force the backend blocks with 422 until all "
            "items are closed via `mc checklist done <id>`."
            + _FORCE_PROOF_GATE_NOTE
        ),
    )
    p.add_argument("--reviewer", metavar="NAME", help=_REVIEWER_HELP)


def _cmd_patch(args, client, cfg):
    """mc patch --status <status> — generic status setter (alias for the respective commands).

    Accepts all status values: done, review, in_progress, blocked, failed,
    waiting, inbox. For blocked/failed the dedicated commands
    (mc blocked, mc failed) are preferred; for inbox `mc park`.

    `waiting` (2026-09-08): deliberately set aside your own task — e.g. on
    operator instruction "first X, then this". NOT `blocked`: blocked is
    a real question to the operator and creates an approval after 15 min.
    """
    valid_statuses = ("done", "review", "in_progress", "blocked", "failed", "waiting", "inbox")
    if args.status not in valid_statuses:
        raise UsageError(f"--status must be one of: {', '.join(valid_statuses)}")
    if (args.pr is not None or args.pr_url is not None) and args.status != "review":
        raise UsageError("--pr/--pr-url only together with --status review")
    return _patch_status(client, cfg, args.status, pr_number=args.pr, pr_url=args.pr_url)


def _add_patch_args(p):
    _add_optional_task_id(p)
    p.add_argument("--status", required=True, help="New status: done | review | in_progress | blocked | failed | waiting | inbox")
    _add_pr_args(p)


def _cmd_task_get(args, client, cfg):
    """mc task-get [<task-id>] — fetch task status and details.

    Without BOARD_ID in the env (an agent's chat session: the run's context
    is not its own) the board comes from the caller's `/agent/me`, like
    `mc delegate` does — the run-context block and the chat guard's 409 tell
    the chat to read with `mc task-get <id>` (round-2 review r1 S1)."""
    task_id = getattr(cfg, "task_id", None)
    if task_id and not getattr(cfg, "board_id", None):
        me = client.request("GET", "/api/v1/agent/me")
        board_id = me.get("board_id") if isinstance(me, dict) else None
        if not board_id:
            raise UsageError(
                "BOARD_ID is not set and /api/v1/agent/me returns no "
                "board — `mc task-get` needs the task's board. Set "
                "BOARD_ID in the env."
            )
    else:
        board_id, task_id = cfg.require_task_context()
    resp = client.request("GET", f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/detail")
    # NOT through _emit(): its dict-with-"id" short form printed only the task
    # UUID, so `mc task-get` never showed the status/description it promises
    # (task_context_builder points agents here for the "rest" of a cut
    # description) and the omp-bridge ownership check / end-of-run safety net
    # (bridge.py McCliLifecycle.task_state) parsed nothing (review 19.10.2026).
    # Same rule as `mc me`. Contract: docker/omp-bridge/tests/test_task_get_cli_contract.py.
    if resp is not None:
        print(json.dumps(resp, indent=2, default=str))
    return 0


def _add_vault_search_args(p):
    p.add_argument("query", help="Search term (FTS5 — tokens are quoted, dashes/digits OK)")
    p.add_argument("--type", default=None, help="Filter: knowledge | decision | lesson | reference | concept | journal | deliverable")
    p.add_argument("--agent", default=None, help="Filter: agent slug (e.g. 'researcher')")
    p.add_argument("--limit", type=int, default=20, help="Max hits (default 20, le=50)")


def _cmd_vault_search(args, client, cfg):
    """mc vault-search — FTS5 search over vault notes + deliverable wrappers."""
    query = {"q": args.query, "limit": args.limit}
    if args.type:
        query["type"] = args.type
    if args.agent:
        query["agent"] = args.agent
    resp = client.request("GET", "/api/v1/agent/vault/search", query=query)
    _emit(resp)
    return 0


def _add_vault_related_args(p):
    p.add_argument("task_id", help="Task UUID (e.g. from mc me .current_task.id)")


def _cmd_vault_related(args, client, cfg):
    """mc vault-related — all notes + wrappers + lessons for a task."""
    resp = client.request("GET", f"/api/v1/agent/vault/related/{args.task_id}")
    _emit(resp)
    return 0


def _add_vault_write_args(p):
    p.add_argument("title", help="Note title (3-80 characters)")
    p.add_argument(
        "--content",
        default=None,
        help="Markdown body. If not set: stdin is read.",
    )
    p.add_argument(
        "--type",
        default="lesson",
        help="knowledge | decision | lesson | reference | concept | journal (default lesson)",
    )
    p.add_argument(
        "--tags",
        default=None,
        help="Comma-separated tags (e.g. 'auth,security,oauth')",
    )
    p.add_argument(
        "--target",
        default=None,
        help=(
            "Optional target path (e.g. 'global/decisions/foo.md'). "
            "Default: agents/<slug>/<type>s/<title-slug>.md"
        ),
    )
    p.add_argument(
        "--task-id",
        dest="task_id",
        default=None,
        help=(
            "Phase E task bracket. UUID of the active task — links the "
            "note with all other notes/files of the same task. "
            "Tip: $(mc me | jq -r .current_task.id) in subagent mode."
        ),
    )
    p.add_argument(
        "--related",
        default=None,
        help=(
            "Comma-separated [[note-slug]] wikilinks (max 8). Recommended: "
            "run 'mc vault-search' first and link the 2-4 topically closest hits."
        ),
    )
    p.add_argument(
        "--idempotency-key",
        dest="idempotency_key",
        default=None,
        help="Optional — prevents duplicate writes on timeout retry.",
    )


def _cmd_vault_write(args, client, cfg):
    """mc vault-write — write a note via the inbox envelope API.

    For notes that should land outside the agent's own folder
    (`global/`, `projects/{slug}/`) — the watcher rejects direct FS writes
    there. The agent can write its own lessons under `$AGENT_VAULT_PATH/lessons/`
    directly with `cat > ...`.
    """
    import sys
    content = args.content
    if content is None:
        if sys.stdin.isatty():
            print(
                "Error: no --content given and no stdin. "
                "Example: echo '# Body' | mc vault-write 'Title' --type lesson",
                file=sys.stderr,
            )
            return 2
        content = sys.stdin.read()

    body: dict = {
        "title": args.title,
        "content": content,
        "type": args.type,
    }
    if args.tags:
        body["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]
    if args.target:
        body["target"] = args.target
    if args.task_id:
        body["task_id"] = args.task_id
    if args.related:
        body["related_notes"] = [r.strip() for r in args.related.split(",") if r.strip()]
    if args.idempotency_key:
        body["idempotency_key"] = args.idempotency_key

    resp = client.request("POST", "/api/v1/agent/vault/note", body=body)
    _emit(resp)
    return 0


def _add_review_args(p):
    _add_optional_task_id(p)
    _add_pr_args(p)


def _add_pr_args(p):
    # Task 27ab2ef9: registry-repo cards (task.repo_id) must send the PR number
    # along on the transition to review — the backend does not create a
    # PR automatically there and otherwise blocks the dispatch with 400.
    p.add_argument("--pr", dest="pr", type=int, default=None, help="PR number (review only) — ends up in task.pr_number")
    p.add_argument("--pr-url", dest="pr_url", default=None, help="PR URL (optional, review only)")


def _cmd_review(args, client, cfg):
    return _patch_status(client, cfg, "review", pr_number=args.pr, pr_url=args.pr_url)


# ── Reviewer verdicts (approve / reject) ──────────────────────────────────
#
# Thin wrappers over POST /boards/{board_id}/tasks/{task_id}/review
# (backend agent_task_status.agent_review_decision). Give a reviewer agent an
# explicit verb for the two everyday verdicts instead of forcing a raw status
# PATCH: `mc approve` (decision=approve) and `mc reject` (decision=request_changes).
# The backend body requires a non-empty `comment`, so approve supplies a default
# when no --feedback is given; reject hard-requires --feedback locally so the
# author always gets an actionable reason.

_VERB_FEEDBACK_HINT = {
    "reject": ' --feedback "..."',
    "review-note": ' --decision ... --feedback "..."',
}


def _resolve_review_target(args, client, cfg, *, verb: str) -> tuple[str, str]:
    """Return (board_id, task_id) for a review verb — explicitly, never guessed.

    A review verb decides SOMEONE ELSE'S card. The env TASK_ID that poll.sh
    injects is YOUR card, which makes it the wrong default here far more often
    than the right one: a reviewer ran `mc reject` with no argument and hit its
    own round-1 review card — the only card sitting in `review` — which then
    fell `review` -> `inbox` carrying review_decision=changes_requested and
    triggered a pointless correction re-dispatch.

    So: an explicit task-id is taken as given, no questions asked. Without one
    we look at the card the env actually points to and decide whether it can
    possibly be a review target:

      * it carries `source_task_id` -> it IS a review card (delegation_type
        "review"), i.e. the card you are reviewing FROM. Never the target. We
        refuse and name the id it points at, so the next command is a copy-paste
        away — naming a structural reference is not the same as guessing one.
      * it is not in `review` -> a review decision has nothing to act on. Refuse
        and ask for the id.
      * otherwise -> the review-handoff case: handle_review_handoff assigned the
        AUTHOR's card to you and dispatched you on it. The env id is correct and
        this path stays exactly as it was.
    """
    explicit = (getattr(args, "task_id", None) or "").strip()
    board_id, task_id = cfg.require_task_context()
    if explicit:
        return board_id, task_id  # __main__ already folded it into cfg.task_id

    detail = client.request(
        "GET", f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/detail"
    )
    task = detail.get("task") if isinstance(detail, dict) else None
    if not isinstance(task, dict):
        task = detail if isinstance(detail, dict) else {}

    source_task_id = task.get("source_task_id")
    status = task.get("status")

    if source_task_id:
        raise UsageError(
            f"mc {verb} needs the task ID of the card you are reviewing.\n"
            f"Your own card ({task_id}) is a review card — it points "
            f"to the review target via source_task_id.\n"
            f"Run:\n"
            f"  mc {verb} {source_task_id}{_VERB_FEEDBACK_HINT.get(verb, '')}"
        )

    if status != "review":
        raise UsageError(
            f"mc {verb} needs the task ID of the card you are reviewing.\n"
            f"Your own card ({task_id}) is in '{status}' — there is nothing "
            f"to decide on it, and nothing is guessed here.\n"
            f"Run:\n"
            f"  mc {verb} <task-id>{_VERB_FEEDBACK_HINT.get(verb, '')}\n"
            f"If the author card is already closed, record your verdict with "
            f"`mc review-note <task-id> --decision ... --feedback \"...\"`."
        )

    return board_id, task_id


def _review_decision(args, client, cfg, *, decision: str, comment: str, verb: str):
    board_id, task_id = _resolve_review_target(args, client, cfg, verb=verb)
    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/review",
        body={"decision": decision, "comment": comment},
    )
    _emit(_require_result(resp, verb=f"mc {verb}"))
    return 0


def _add_review_target_task_id(p):
    """Positional task-id for the review verbs.

    Deliberately NOT _add_optional_task_id: there the env TASK_ID is the right
    default, because those verbs act on your own card. A review verb acts on
    someone else's, so the env id is a fallback only in the one shape where it
    provably is the author's card — see _resolve_review_target.
    """
    p.add_argument(
        "task_id", nargs="?", default=None,
        help=(
            "Task UUID of the card you are reviewing (the AUTHOR's). Without it "
            "only valid if you were dispatched directly on this card via review "
            "handoff — otherwise the call aborts with the required ID."
        ),
    )


def _cmd_approve(args, client, cfg):
    """mc approve [--feedback ...] — approve a review (decision=approve)."""
    comment = (getattr(args, "feedback", None) or "").strip() or "Approved."
    return _review_decision(
        args, client, cfg, decision="approve", comment=comment, verb="approve",
    )


def _add_approve_args(p):
    _add_review_target_task_id(p)
    p.add_argument(
        "--feedback",
        default=None,
        help="Optional rationale/note for the approve (stored as review comment).",
    )


def _cmd_reject(args, client, cfg):
    """mc reject --feedback ... — request changes (decision=request_changes)."""
    feedback = (getattr(args, "feedback", None) or "").strip()
    if not feedback:
        raise UsageError(
            "mc reject: --feedback is required — the author needs a "
            "concrete reason for what should change."
        )
    return _review_decision(
        args, client, cfg, decision="request_changes", comment=feedback, verb="reject",
    )


def _add_reject_args(p):
    _add_review_target_task_id(p)
    p.add_argument(
        "--feedback",
        required=True,
        help="Required — what must the author change? Stored as review comment.",
    )


def _cmd_review_note(args, client, cfg):
    """mc review-note <task-id> --decision ... --feedback ... — late review.

    For the case the normal verbs cannot serve: the author's card has already
    left `review` (it is `done`), so POST /review answers 409 and the verdict
    has nowhere formal to go. Seen on PR #500, where a well-argued
    request_changes survived only as a feedback comment because both author
    cards were closed.

    Records the verdict on the author's card — review comment +
    review_decision — and changes NO status. Reopening a closed card stays a
    separate, deliberate act; a late note must not do it by surprise.
    """
    feedback = (getattr(args, "feedback", None) or "").strip()
    if not feedback:
        raise UsageError(
            "mc review-note: --feedback is required — a late note without "
            "a rationale is not a verdict."
        )
    if not (getattr(args, "task_id", None) or "").strip():
        raise UsageError(
            "mc review-note: the task ID of the reviewed card is required.\n"
            "  mc review-note <task-id> --decision request_changes --feedback \"...\"\n"
            "The env TASK_ID is your OWN card and is not guessed here."
        )

    board_id, task_id = cfg.require_task_context()
    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/review-note",
        body={"decision": args.decision, "comment": feedback},
    )
    _emit(_require_result(resp, verb="mc review-note"))
    return 0


def _add_review_note_args(p):
    p.add_argument(
        "task_id", nargs="?", default=None,
        help="Required — task UUID of the reviewed card (NOT your own).",
    )
    p.add_argument(
        "--decision",
        default="request_changes",
        choices=["approve", "request_changes", "hold"],
        help="Verdict (default: request_changes).",
    )
    p.add_argument(
        "--feedback",
        required=True,
        help="Required — the rationale of the late verdict.",
    )


def _cmd_blocked(args, client, cfg):
    if not args.question and not args.description:
        raise UsageError("--question or --description is required for `mc blocked`.")
    return _patch_status(
        client, cfg, "blocked",
        blocker_type=args.blocker_type,
        blocker_description=args.description,
        blocker_question=args.question,
    )


def _cmd_park(args, client, cfg):
    """mc park <task-id> --note "..." — park a task (lead tool, 2026-09-08).

    Sets the task to `inbox`: the backend clears dispatched_at/ack_at/
    attempt-id and frees the worker; the task is later redelivered
    normally (queue drain / watchdog). Beforehand the note is stored as a
    `handoff` comment, so that the worker sees at the next poll
    why it was interrupted.

    Why not `mc blocked`: blocked = real operator question → after 15 min
    blocker approval at the operator. A reordering ("first fix 3b, then
    ACP") is not a question — on 2026-09-08 it created three approvals at once.
    For the lead's OWN task: `mc patch --status waiting`.

    Idempotent (2026-09-08): if the task is already `inbox` (queue drain or
    an earlier `mc park`), the backend answers the PATCH with 400 "Inbox →
    Inbox" — not a real error, the goal is already reached.
    Same pattern as `_cmd_ack`: the note is still posted as a comment
    (that is the actual purpose of `mc park`), the PATCH error
    is treated as success.
    """
    board_id, task_id = cfg.require_task_context()
    # The status PATCH is guarded by X-Dispatch-Attempt-Id — the header must
    # carry the TARGET task's attempt id, not the lead's own (env). Read it
    # from the task detail and send the requests through a client bound to it.
    detail = client.request("GET", f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/detail")
    target_attempt = (detail or {}).get("dispatch_attempt_id") if isinstance(detail, dict) else None
    if target_attempt and target_attempt != cfg.dispatch_attempt_id:
        from dataclasses import replace as _replace
        client = type(client)(_replace(cfg, dispatch_attempt_id=target_attempt))
        cfg = client.cfg
    already_inbox = isinstance(detail, dict) and detail.get("status") == "inbox"
    client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/comments",
        body={"content": f"Parked: {args.note}", "comment_type": "handoff"},
    )
    if already_inbox:
        _emit({"ok": True, "status": "inbox", "note": "already parked"})
        return 0
    try:
        return _patch_status(client, cfg, "inbox")
    except Exception as e:
        msg = str(e)
        if "Inbox" in msg and "Inbox" in msg.replace("Inbox", "", 1):
            # Idempotent success: task was already inbox (race with queue drain).
            _emit({"ok": True, "status": "inbox", "note": "already parked"})
            return 0
        raise


def _add_park_args(p):
    _add_optional_task_id(p)
    p.add_argument("--note", required=True, help="Required — why/how long parked (stored as handoff comment)")


def _cmd_failed(args, client, cfg):
    board_id, task_id = cfg.require_task_context()
    # Post a comment first so the failure reason is persisted, then flip status.
    client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/comments",
        body={"content": args.reason, "comment_type": "blocker"},
    )
    return _patch_status(client, cfg, "failed")


# ── Finish (Reflection + Status atomic) ───────────────────────────────────
#
# Local-model agent 2026-05-12 ('race test'): after 'mc done --reason ...' (argparse error)
# he built Python urllib, 3x 409 (no X-Dispatch-Attempt-Id header) + 2x
# 400 (mandatory reflection missing) — 4:34 min of struggle. Main reason: he did not know
# `mc comment reflection` and the dispatch prompt did not mention the
# mandatory reflection.
#
# `mc finish` does both atomically: reflection + status change. Validates
# the 4 mandatory fields and min length locally BEFORE any HTTP call happens,
# so that agents do not have to wait for 400 responses first.

# Canonical reflection contract — sourced from the SINGLE in-container source of
# truth (mc_cli/reflection.py), which itself is drift-guarded against
# backend/app/constants.py REFLECTION_REQUIRED_FIELDS. Re-exported here as
# module-level names so existing callers/tests (e.g. monkeypatching
# commands.REFLECTION_MIN_CHARS) keep working.
from . import reflection as _reflection  # noqa: E402
REFLECTION_REQUIRED_FIELDS = _reflection.REFLECTION_REQUIRED_FIELDS
REFLECTION_MIN_CHARS = _reflection.REFLECTION_MIN_CHARS


def _validate_reflection(text: str) -> None:
    """Local validation matching backend/app/services/work_context.enforce_reflection.

    Forgiving (B1): the header check is tolerant via mc_cli.reflection —
    #/##/### level, case-insensitive, optional trailing colon, umlaut↔ue, and
    English aliases ("What was done", ...) all count. Strict canonical input is
    unaffected. This only additively rescues trivial local-model variance that
    the backend gate (existence + length, no header check) accepts anyway.

    Raises UsageError with a clear hint before the HTTP call happens.
    """
    if not text or not text.strip():
        raise UsageError(
            "Reflection text is empty. Expected: all 4 mandatory fields as `## <field>` headers, "
            f"at least {REFLECTION_MIN_CHARS} characters in total."
        )
    # Detect the literal `\n` shell-escape pitfall FIRST: if the text was passed
    # via `mc finish "## … \n## …"` (no $'…' quoting) bash hands us the two-char
    # sequence `\\n` instead of an actual newline. Backend stores it 1:1 and the
    # comment renders as one unbroken line. Must run BEFORE the field check —
    # with everything on one line the tolerant header matcher can't recognise
    # the headers, so it would otherwise mis-report "fields missing". Heuristic:
    # backslash-n appears AND no real newlines split the required headers.
    has_real_newlines = "\n" in text
    has_literal_escape = "\\n" in text
    if has_literal_escape and not has_real_newlines:
        raise UsageError(
            "Reflection contains a literal `\\n` instead of real newlines (shell escape bug). "
            "Bash does not interpret `\"...\\n...\"` — use instead:\n"
            "  $'## Was wurde gemacht\\n...\\n## Was hat funktioniert\\n...'\n"  # lang-de-ok
            "or a heredoc:\n"
            "  mc finish \"$(cat <<'EOF'\n"
            "  ## Was wurde gemacht\n  ...\n  EOF\n  )\""  # lang-de-ok
        )
    missing = _reflection.missing_fields(text)
    if missing:
        raise UsageError(
            f"Reflection incomplete — missing mandatory fields: {', '.join(missing)}. "
            f"Expected: all 4 headers '## <field>' in the text."
        )
    if len(text) < REFLECTION_MIN_CHARS:
        raise UsageError(
            f"Reflection too short ({len(text)} characters, at least {REFLECTION_MIN_CHARS}). "
            f"Describe the content of each field in more detail."
        )


# Status sets from backend/app/routers/tasks.py VALID_TRANSITIONS — if the
# backend values change, change them here too. _cmd_finish uses this for
# the preflight validation so agents do not have to wait for 4xx responses first.
_FINISH_ALLOWED_FROM = frozenset({"in_progress", "review"})

# If the last reflection by the same agent is within this window, we
# treat the `mc finish` call as an idempotent retry (no second
# comment) — typical symptom of the 2026-05-16 DNA-PDF incident, where the
# researcher posted a reflection 3x because `mc finish` failed behind a PATCH 422
# and the agent retried each time.
_REFLECTION_DEDUP_WINDOW_S = 300


def _agent_base(cfg) -> tuple[str, str, str]:
    """Convenience: (board_id, task_id, agent-scoped task base path)."""
    board_id, task_id = cfg.require_task_context()
    return board_id, task_id, f"/api/v1/agent/boards/{board_id}/tasks/{task_id}"


def _preflight_finish(client: Client, cfg, target_status: str) -> dict:
    """Check everything the backend PATCH would check afterwards — BEFORE the
    POST so that a failed attempt does not leave a junk comment behind.

    Returns:
        dict with `should_post_comment` (bool) and `task` (current task data).
        - should_post_comment=False means: the task is already in the target status
          OR a recent reflection by the same agent exists. The PATCH is
          still attempted if the status is not final yet.

    Raises:
        UsageError with a clear hint on pre-fail (open checklist, wrong
        status, open children). Backend responses are quoted as the source.
    """
    _, _, base = _agent_base(cfg)

    # 1. Check task status — fail if the transition is impossible.
    task = client.request("GET", f"{base}/detail")
    current = task.get("status")

    # Human-review gate: the backend rejects PATCH to 'done' with 400 if the
    # task carries `human_review_required` (the operator must sign off themselves). The bridge
    # only knows the board-wide flag, not this per-task flag — hence downgrade
    # here BEFORE the PATCH is attempted, instead of letting the agent run
    # into the 400 (bench studio incident 2026-07-12).
    if target_status == "done" and task.get("human_review_required"):
        target_status = "review"
        print(
            "# Task requires human review (operator) — status is set to 'review' instead of 'done'",
            file=sys.stderr,
        )

    # Idempotency: if the task is already in the target status, do NOT post again.
    # Saves junk reflections when the agent calls `mc finish` twice.
    if current == target_status:
        return {"should_post_comment": False, "task": task, "skip_patch": True, "target_status": target_status}

    if current not in _FINISH_ALLOWED_FROM:
        raise UsageError(
            # Contract: the omp bridge matches "Task-Status ist '<status>'" (_PARKED_STATUS_RE
            # in docker/omp-bridge/bridge.py) and mc-mcp keys a hint on it.
            f"Task-Status ist '{current}' — `mc finish` erwartet 'in_progress' oder 'review'. "  # lang-de-ok
            f"The task was probably already completed, stopped or is waiting for approval."
        )

    # Report gate pre-check: clear notice BEFORE the status change instead of
    # a cryptic 422 afterwards. Non-blocking — the backend decides.
    _warn_report_gate_if_unmet(task, target_status)

    # 2. Checklist items: every open item blocks the PATCH with 422.
    items = client.request("GET", f"{base}/checklist") or []
    if isinstance(items, dict):
        items = items.get("items") or items.get("checklist") or []
    pending = [
        i for i in items
        if (i.get("status") or "").lower() not in ("done", "skipped")
    ]
    if pending:
        preview = ", ".join(
            f"{(i.get('id') or '')[:8]} ({i.get('title') or i.get('label') or '?'})"
            for i in pending[:3]
        )
        # The German wording is a contract: the omp bridge matches the marker
        # "Checklist-Item(s) noch offen" in this message (docker/omp-bridge/bridge.py,
        # _CHECKLIST_OPEN_MARKER) and mc-mcp keys its hint on "Checklist-Item".
        # Translate it together with those readers, not here alone.
        more = f" + {len(pending) - 3} weitere" if len(pending) > 3 else ""  # lang-de-ok
        raise UsageError(
            f"{len(pending)} Checklist-Item(s) noch offen: {preview}{more}. "  # lang-de-ok
            f"Erst alle mit `mc checklist done <id>` schliessen, dann `mc finish` erneut."  # lang-de-ok
        )

    # 3. Children integrity: the backend's check_children_complete() would reject with
    # 400. We cannot call a cheap agent-side endpoint for it
    # (no agent-scoped /tasks/{id}/children) — it cannot be checked
    # without a backend change. Handling then happens in the PATCH
    # fail path in _cmd_finish (clear message instead of a generic exit 1).

    # 4. Idempotency: recent reflection by the same agent → skip POST.
    # Prevents duplicate comments when the agent ends up in a retry loop.
    comments = _fetch_task_comments(client, base)
    own_recent_reflection = _has_recent_self_reflection(
        comments, agent_id=task.get("assigned_agent_id"),
        window_s=_REFLECTION_DEDUP_WINDOW_S,
    )
    return {
        "should_post_comment": not own_recent_reflection,
        "task": task,
        "skip_patch": False,
        "recent_reflection": own_recent_reflection,
        "target_status": target_status,
        "comments": comments,
    }


def _fetch_task_comments(client: Client, base: str) -> list:
    """GET {base}/comments, tolerant of read errors — a failed
    read must not abort a preflight with an exception (see the
    original comment idempotency above: better an occasional
    duplicate than a blocked completion)."""
    try:
        comments = client.request("GET", f"{base}/comments") or []
        if isinstance(comments, dict):
            comments = comments.get("comments") or []
    except Exception:
        comments = []
    return comments


def _has_recent_self_reflection(comments, agent_id, window_s) -> bool:
    """Return True if the same agent has already posted a reflection
    within the last window_s seconds. Used so that `mc finish` retries
    do not turn into junk comments.

    Deliberately tolerant: an unparseable timestamp counts as 'old' (False),
    a missing agent_id match disqualifies. We would rather have an occasional
    duplicate than a false-positive skip that swallows an honest retry.
    """
    if not agent_id:
        return False
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    for c in comments:
        if c.get("comment_type") != "reflection":
            continue
        if (c.get("author_type") or "").lower() != "agent":
            continue
        if str(c.get("author_agent_id") or "") != str(agent_id):
            continue
        ts_raw = c.get("created_at")
        if not ts_raw:
            continue
        try:
            ts = _dt.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if (now - ts).total_seconds() <= window_s:
            return True
    return False


# `mc finish --needs-decision` — finished card, open human decision.
#
# Incident 2026-09-11: a card was done at 05:40 (CI green, proof run
# passed, reflection written) and at 08:30 was still in
# `in_progress` — the worker had posted a comment
# "Parked, waiting for rollout decision" instead of `mc finish`. Through
# `blocked_by_task_id` the parent card hung in `blocked` because of it, and it was a human
# who noticed: there is no watchdog for `in_progress`, because the
# system assumes someone is working on it.
#
# The worker did not misbehave — it lacked the way. "Done,
# but someone has to decide" was not a state the CLI could express.
# Deliberately NO new status for it: the card closes normally, the
# parent card is freed, and the question goes two ways at once —
#
#   1. as an open thread question to the operator (POST /tasks/current/ask, the
#      path hardened in #496: an open question survives an already
#      finished card there and keeps being delivered),
#   2. as a `needs_decision` comment ON the card, so that the question stays
#      findable on it instead of just vanishing as a message.
#
# The ask endpoint resolves the task via `agent.current_task_id`. After the
# PATCH to `done` that is a 409 for an ordinary worker — so the question
# must go out BEFORE the status change. The order is a contract, see
# tests/test_finish_needs_decision.py.
_NEEDS_DECISION_TO = "mark"
_NEEDS_DECISION_PRIORITY = "high"


def _validate_decision_question(raw: str) -> str:
    """Normalise the question — empty is worse than not asking at all.

    An empty `--needs-decision` question would leave a closed card with
    a contentless waiting sign: the operator sees that something
    should be decided, but not what. Hence a hard abort,
    locally and before any HTTP call.
    """
    question = (raw or "").strip()
    if not question:
        raise UsageError(
            "--needs-decision needs a concrete question. An empty question is "
            "worse than none — the operator would see a waiting sign without "
            "content. Example:\n"
            '  mc finish --needs-decision "Roll out tonight or only after '
            'the release?" "<reflection>"'
        )
    return question


def _needs_decision_already_posted(comments, question: str) -> bool:
    """The reliable marker for 'question is already out': a
    `needs_decision` comment ON THE CARD that contains exactly this question.

    Review finding PR #528: sending used to hang on `should_post_comment`
    (the reflection dedup) or on the `skip_patch` short circuit (card already in
    the target status) — neither says anything about whether THIS question was ever asked.
    A foreign/separate reflection in the 300s window let the question
    vanish silently; the thing itself (the comment) is the only
    marker that does not deceive.
    """
    for c in comments:
        if c.get("comment_type") != "needs_decision":
            continue
        if question in (c.get("content") or ""):
            return True
    return False


def _send_decision_question_if_new(client: Client, cfg, comments, question: str) -> bool:
    """Sends the question only if no matching `needs_decision`
    comment is attached to the card yet. Returns whether it was actually
    sent in THIS call (for the PATCH-fail error message below)."""
    if _needs_decision_already_posted(comments, question):
        return False
    _post_decision_question(client, cfg, question)
    return True


def _post_decision_question(client: Client, cfg, question: str) -> None:
    """Put the question on both paths: operator thread and card.

    Order is deliberate: first the ask endpoint (the call that CAN fail —
    409 without an active task, 403 without chat:write), then the comment.
    If the first one falls over, `mc finish` aborts before anything was
    written — the card stays open instead of silently closing with a swallowed
    question.
    """
    board_id, task_id = cfg.require_task_context()
    client.request(
        "POST",
        "/api/v1/agent/tasks/current/ask",
        body={
            "question": question,
            "blocking": False,  # the card closes — nothing is parked here
            "to": _NEEDS_DECISION_TO,
            "priority": _NEEDS_DECISION_PRIORITY,
            "options": None,
            "default": None,
            "deadline": None,
        },
    )
    client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/comments",
        body={
            "comment_type": "needs_decision",
            "content": (
                "**Decision open** — the work on this card is done, "
                "the card is being closed. Only a "
                "human decision is still open.\n\n"
                f"**Question to the operator**\n{question}\n\n"
                "The question is also an open question in this card's "
                "thread. An answer there closes it; whatever follows from the "
                "decision belongs on a new card."
            ),
        },
    )


def _cmd_finish(args, client, cfg):
    """Post the reflection + set the status to done (or review with --review).

    Unlike the old implementation we now do EXPLICIT preflight
    checks (status, checklist) BEFORE the POST happens — a 422 from the backend
    used to mean that the reflection was posted, the status was not
    changed, the agent saw exit 1, retried and produced a DUPLICATE comment
    (see 2026-05-16 DNA-PDF incident: 3 reflections in 53 s).

    Idempotency: if a reflection by the same agent exists within the last 5 min,
    we skip the POST and only try the PATCH — the retry
    path adds no new comments.

    PATCH fail after a successful POST: clear hint message (instead of a bare
    HTTP stack trace), so that the agent knows it can retry separately with `mc done` /
    `mc review`.
    """
    _validate_reflection(args.message)
    needs_decision = getattr(args, "needs_decision", None)
    decision_question = (
        _validate_decision_question(needs_decision) if needs_decision is not None else None
    )
    # Normalize recognised headers to canonical German (idempotent on canonical
    # input) so the POSTed reflection — and thus the memory pipeline's lesson
    # extraction — always sees the canonical `## <German>` headers even when the
    # model wrote English/###/umlaut variants (B1).
    reflection_content = _reflection.normalize_reflection(args.message)
    target_status = "review" if args.review else "done"
    # --force: first close all open checklist items, then the normal
    # preflight (status + children). _preflight_finish would otherwise abort with
    # UsageError "checklist item(s) still open".
    if getattr(args, "force", False):
        closed = _force_close_open_checklist(client, cfg)
        if closed:
            print(f"# --force: {closed} open checklist item(s) set to done", file=sys.stderr)
    pre = _preflight_finish(client, cfg, target_status)
    # Preflight may downgrade the target status (done -> review on
    # human_review_required) — from here on ALWAYS use the adjusted value.
    target_status = pre.get("target_status", target_status)

    # The question hangs on its OWN condition (does a
    # `needs_decision` comment with exactly this question already exist?), not on the
    # reflection dedup and not on the `skip_patch` short circuit — review finding
    # PR #528: both earlier gates could silently swallow the question
    # while the card closes anyway. Runs BEFORE the skip_patch return
    # and BEFORE the reflection, so that the order (ask → card comment →
    # reflection → PATCH) is preserved for the case where both are still
    # pending.
    if decision_question:
        if pre.get("skip_patch"):
            # Preflight returned early here (no PATCH needed) and
            # therefore has not fetched any comments yet — extra read, ONLY if
            # a question is actually in play (otherwise the pure
            # no-op path stays unchanged: one GET, nothing else).
            _, _, base = _agent_base(cfg)
            comments_for_question = _fetch_task_comments(client, base)
        else:
            comments_for_question = pre.get("comments", [])
        _send_decision_question_if_new(client, cfg, comments_for_question, decision_question)

    if pre.get("skip_patch"):
        # Task is already in the target status — PATCH and reflection are skipped,
        # clear signal. The question (if needed) has already gone out above.
        print(f"# Task is already in status '{target_status}', nothing to do")
        return 0

    if pre["should_post_comment"]:
        board_id, task_id = cfg.require_task_context()
        client.request(
            "POST",
            f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/comments",
            body={"comment_type": "reflection", "content": reflection_content},
        )
    else:
        # A recent reflection by the same agent already exists — we are
        # probably in the retry path. No second comment, only the status PATCH.
        print(
            "# recent reflection by the same agent found "
            f"(< {_REFLECTION_DEDUP_WINDOW_S}s) — skip POST, status PATCH only"
        )

    try:
        return _patch_status(
            client, cfg, target_status, reviewer=getattr(args, "reviewer", None),
        )
    except Exception as exc:
        # The comment may already be in the audit trail. Clear recovery message
        # instead of a bare HTTP stack trace, so the agent knows what to do.
        extra = (
            "\n# The question has already been asked (thread + card comment) — "
            "do NOT call `--needs-decision` again."
            if decision_question else ""
        )
        if pre["should_post_comment"]:
            print(
                f"# Reflection was posted, but the status PATCH failed: {exc}\n"
                f"# Retry ONLY the status (no new comment) with:\n"
                f"#   mc {'review' if target_status == 'review' else 'done'}{extra}",
                file=sys.stderr,
            )
        elif decision_question:
            print(
                f"# Status PATCH failed: {exc}\n"
                f"# Retry ONLY the status with:\n"
                f"#   mc {'review' if target_status == 'review' else 'done'}{extra}",
                file=sys.stderr,
            )
        raise


def _add_finish_args(p):
    _add_optional_task_id(p)
    p.add_argument(
        "message",
        help=(
            "Reflection text with 4 mandatory headers: '## Was wurde gemacht\\n...\\n"  # lang-de-ok
            "## Was hat funktioniert\\n...\\n## Was war unklar\\n...\\n"  # lang-de-ok
            "## Lesson für Agent-Memory\\n...'"  # lang-de-ok
        ),
    )
    p.add_argument(
        "--review",
        action="store_true",
        help="Set the status to 'review' instead of 'done' (code/API/security tasks).",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help=(
            "Automatically set open checklist items to done before `mc finish` "
            "closes the task. Without --force the preflight aborts with UsageError "
            "if items are open."
            + _FORCE_PROOF_GATE_NOTE
        ),
    )
    p.add_argument("--reviewer", metavar="NAME", help=_REVIEWER_HELP)
    p.add_argument(
        "--needs-decision",
        dest="needs_decision",
        metavar="QUESTION",
        help=(
            "The work is done, only a human decision is still open: "
            "closes the card AS USUAL (reflection requirement "
            "unchanged) and puts the question to the operator — as an open question "
            "in the card's thread and as a comment on the card. No new "
            "status, no leaving it lying around. An empty question is rejected."
        ),
    )


def _add_optional_task_id(p):
    """Optional positional task-id for status commands. poll.sh injects
    TASK_ID via env, but `mc ack <task-id>` is a common
    usage pattern (boss live bug 2026-04-25: 'unrecognized arguments').
    If given: __main__ overrides cfg.task_id with this value.
    """
    p.add_argument(
        "task_id", nargs="?", default=None,
        help="Optional: task UUID (default: TASK_ID env var from poll.sh)",
    )


def _add_blocked_args(p):
    _add_optional_task_id(p)
    p.add_argument("--question", help="Concrete question to the operator")
    p.add_argument("--description", help="What is the problem?")
    p.add_argument(
        "--blocker-type",
        dest="blocker_type",
        choices=[
            "missing_info", "technical_problem", "decision_needed",
            "permission_needed", "dependency_blocked", "other",
        ],
        default="other",
    )


def _add_failed_args(p):
    _add_optional_task_id(p)
    p.add_argument("--reason", required=True, help="Short cause of the failure")


# ── Comments ──────────────────────────────────────────────────────────────

# Delivered comment_types — go to the assigned worker via /me/poll (see
# backend/app/comment_types.py DELIVERABLE_SYSTEM_TYPES). Routine types
# (message/progress/checkpoint) stay audit-only.
DELIVERED_COMMENT_TYPES = frozenset({
    "blocker", "feedback", "handoff", "resolution",
    "subtask_completed", "install_completed", "install_failed",
})

COMMENT_TYPES = [
    # delivered → the assigned worker wakes up via /me/poll
    "handoff", "blocker", "feedback", "resolution",
    # silent / audit-only
    "message", "progress", "evidence", "next", "reflection", "report_back",
]


def _cmd_comment(args, client, cfg):
    # Guard against the 2026-05-17 Researcher-Bug: agents sometimes wrap their
    # content in {"content": "..."} JSON because they imagine the CLI needs an
    # envelope. The CLI takes plain text. Detect + refuse early with a useful
    # hint so the agent retries with the real text on the next turn.
    stripped = args.message.strip()
    if stripped.startswith("{") and stripped.endswith("}") and '"content"' in stripped:
        try:
            import json as _json
            payload = _json.loads(stripped)
            if isinstance(payload, dict) and "content" in payload:
                raise UsageError(
                    "mc comment: content looks like a JSON envelope "
                    '({"content": "..."}). Send the markdown directly: '
                    '`mc comment ' + args.type + ' "<text>"`. Do not wrap it in json.dumps.'
                )
        except _json.JSONDecodeError:
            pass  # not valid JSON → let it through, no false positive

    # --task-id (W5-C): board-agnostic path, for board leads/orchestrators
    # (scope tasks:manage) WITHOUT an active task — poll.sh clears TASK_ID/BOARD_ID
    # from the env as soon as the last task ends, so `cfg.require_task_context()`
    # would be blind here. The task itself carries board_id server-side;
    # the backend checks Agent.board_id == Task.board_id there (403 instead of
    # silently writing elsewhere if the card does not belong to the own board
    # — and 403 "Missing scopes" if the scope is missing).
    if getattr(args, "task_id", None):
        resp = client.request(
            "POST",
            f"/api/v1/agent/tasks/{args.task_id}/comments",
            body={"comment_type": args.type, "content": args.message},
        )
    else:
        board_id, task_id = cfg.require_task_context()
        resp = client.request(
            "POST",
            f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/comments",
            body={"comment_type": args.type, "content": args.message},
        )
    # Bug 9 (2026-05-13): the backend returns `delivery_hint` when a
    # `message` comment was posted on a foreign assigned task
    # (silent-fail warning). _emit prints only the id to stdout for id responses
    # → we must log the hint separately to stderr here, otherwise
    # the agent overlooks it.
    if isinstance(resp, dict) and resp.get("delivery_hint"):
        import sys as _sys
        print(f"⚠ delivery_hint: {resp['delivery_hint']}", file=_sys.stderr)
    _emit(resp)
    return 0


def _add_comment_args(p):
    type_help = (
        "Comment type. DELIVERED (worker wakes up): handoff, blocker, "
        "feedback, resolution. AUDIT-only (silent): message, progress, "
        "evidence, next, reflection, report_back."
    )
    p.add_argument("type", choices=COMMENT_TYPES, help=type_help)
    p.add_argument("message", help="Content")
    p.add_argument(
        "--task-id", dest="task_id", default=None,
        help="Comment on a foreign card, even without an own active task "
             "(board lead/orchestrator, scope tasks:manage). From the chat "
             "a reply (`message`) works with tasks:write; it does not count "
             "as activity of the run. Without --task-id it goes to "
             "the active task as before.",
    )


# ── Checklist ─────────────────────────────────────────────────────────────

def _resolve_checklist_item_id(client: Client, base: str, item_id: str) -> str:
    """Resolve a full or prefix UUID for a checklist item.

    Verifies the item exists in the current task's checklist before returning
    (catches the 2026-05-17 case where the model hallucinates a UUID — instead
    of a generic backend-404 the agent gets a useful list of real open IDs).
    Raises UsageError on zero or ambiguous matches.
    """
    items = client.request("GET", base) or []
    if isinstance(items, dict):
        items = items.get("items") or items.get("checklist") or []
    matches = [i for i in items if str(i.get("id", "")).startswith(item_id)]
    if not matches:
        # Provide a list of OPEN items so the agent can self-recover.
        open_items = [
            f"{str(i.get('id', ''))[:8]}…  {i.get('title') or i.get('label') or '?'}"
            for i in items
            if (i.get("status") or "").lower() not in ("done", "skipped")
        ]
        listing = ("\n  - " + "\n  - ".join(open_items[:8])) if open_items else " (no open items)"
        raise UsageError(
            f"No checklist item with ID '{item_id}' found. "
            f"Open items:{listing}\n"
            f"Tip: use `mc checklist list` for all IDs, then "
            f"`mc checklist done <id-prefix>` with the first 8 hex characters."
        )
    if len(matches) > 1:
        ids = ", ".join(str(m["id"])[:12] for m in matches)
        raise UsageError(f"Prefix '{item_id}' is ambiguous — matches: {ids}")
    return str(matches[0]["id"])


def _cmd_checklist(args, client, cfg):
    board_id, task_id = cfg.require_task_context()
    base = f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/checklist"

    # Default to "list" if no subcommand is given — prevents the
    # 2026-05-17 pattern where the agent calls `mc checklist` without args as a
    # recovery attempt and argparse throws exit 2 (cryptic).
    action = args.action or "list"

    if action == "add":
        # Several titles in one call (`mc checklist add "A" "B"`) go out as
        # ONE bulk request, in order; one title is unchanged.
        titles = args.title if isinstance(args.title, list) else [args.title]
        body = {"items": [{"title": t, "sort_order": args.order + i} for i, t in enumerate(titles)]}
        resp = client.request("POST", base, body=body)
        _emit(resp)
    elif action == "done":
        item_id = _resolve_checklist_item_id(client, base, args.item_id)
        resp = client.request("PATCH", f"{base}/{item_id}", body={"status": "done"})
        _emit(resp)
    elif action == "skip":
        # 2026-07-08: an agent can hit a checklist item it physically cannot
        # do (a live Vercel deploy needing npm/node = a Deployer's job, not
        # an omp agent's). Before this the only options were `done` (a lie)
        # or leaving `mc finish` blocked forever. Reuses the existing
        # `skipped` status — `_preflight_finish` already treats it as
        # non-blocking, no backend change needed.
        item_id = _resolve_checklist_item_id(client, base, args.item_id)
        resp = client.request("PATCH", f"{base}/{item_id}", body={"status": "skipped"})
        _emit(resp)
        if getattr(args, "reason", None):
            board_id, task_id = cfg.require_task_context()
            client.request(
                "POST",
                f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/comments",
                body={
                    "comment_type": "progress",
                    "content": f"Checklist-Item {item_id} skipped: {args.reason}",
                },
            )
    elif action == "list":
        resp = client.request("GET", base)
        _emit(resp)
    else:
        raise UsageError(f"Unknown checklist action: {action}")
    return 0


def _add_checklist_args(p):
    sub = p.add_subparsers(dest="action", required=False)
    p_add = sub.add_parser("add", help="Add item(s) — several titles = several items")
    p_add.add_argument("title", nargs="+")
    p_add.add_argument("--order", type=int, default=0)
    p_done = sub.add_parser("done", help="Mark item as done")
    p_done.add_argument("item_id")
    p_skip = sub.add_parser(
        "skip", help="Skip item (e.g. out-of-role, cannot be completed by this agent)"
    )
    p_skip.add_argument("item_id")
    p_skip.add_argument("--reason", default=None, help="Reason, posted as a comment")
    sub.add_parser("list", help="Show the current checklist")


# ── Clarification / Help / Deliverable / Memory ──────────────────────────

def _cmd_question(args, client, cfg):
    if not cfg.board_id or not cfg.task_id:
        # `mc question` ALWAYS blocks the active card (approval flow) —
        # without one there is nothing to block, and that stays (W5-C: no
        # rework of the delivery). But instead of the generic "TASK_ID/BOARD_ID
        # missing" error (which only confuses a board lead between two cards)
        # the error here shows the way that actually works
        # without an active task.
        raise UsageError(
            "mc question needs an active card to block — without an "
            "active task use `mc ask \"<question>\"` instead (reaches "
            "the operator even without an active task, scope tasks:manage)."
        )
    board_id, _ = cfg.require_task_context()
    options = [o.strip() for o in args.options.split(",")] if args.options else None
    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/clarification",
        body={"question": args.question, "options": options},
    )
    _emit(resp)
    return 0


def _add_question_args(p):
    p.add_argument("question")
    p.add_argument("--options", help="Comma-separated answer options")


def _cmd_ask(args, client, cfg):
    """mc ask — thread-native question (Task 7, Interaction Model 2.0).

    Non-blocking (default): posts the question on the task thread, the agent
    keeps working. --blocking: additionally status -> waiting (session
    stays alive, pauses until answered) — see `mc patch`/task 6.
    No board_id needed: attaches to the agent's current task.
    """
    options = [o.strip() for o in args.options.split(",")] if args.options else None
    question = resolve_text_arg(args.question, verb="ask")
    resp = client.request(
        "POST",
        "/api/v1/agent/tasks/current/ask",
        body={
            "question": question,
            "blocking": args.blocking,
            "to": args.to,
            "priority": args.priority,
            "options": options,
            "default": args.default,
            "deadline": args.deadline,
        },
    )
    _emit(resp)
    return 0


def _cmd_msg(args, client, cfg):
    """mc msg — plain non-question message on a thread (Task 8).

    Posts status/decision/progress notes. Questions carry awaiting-semantics
    and go through `mc ask` instead — both endpoints reject
    message_type="question".

    Without `--thread` this posts on the current task's thread; with no active
    task the backend falls back to the agent's DM thread (the general chat), so
    a message addressed there can be answered. `--thread <id>` — the id printed
    in every `mc inbox` footer — targets one conversation explicitly, which is
    what to use when a reply must land in a thread other than the current task.
    """
    text = resolve_text_arg(args.text, verb="msg")
    attach = getattr(args, "attach", None)
    if attach:
        # File attachment directly into the thread (group chat, DM, task) — the
        # way for screenshots/mockups. Live finding 2026-09-07: in groups
        # there was no file channel (no Slack mirror, references read-only).
        # Upload first, then the message with the `[Anhang: <path>]` line,
        # which the frontend shows as an image/file tile (as for the operator).
        if getattr(args, "vault_path", None):
            raise UsageError("--attach and --vault-path are mutually exclusive.")
        if not getattr(args, "thread", None):
            raise UsageError(
                "--attach needs --thread <id> (the ID is in the `mc inbox` footer)."
            )
        if not os.path.isfile(attach):
            raise UsageError(f"Attachment not found: {attach}")
        uploaded = client.upload(
            f"/api/v1/agent/threads/{args.thread}/attachment", attach
        )
        text = f"{text}\n[Anhang: {uploaded['path']}]"  # lang-de-ok
    if getattr(args, "thread", None):
        path = f"/api/v1/agent/threads/{args.thread}/messages"
    else:
        path = "/api/v1/agent/tasks/current/messages"
    body = {"body": text, "message_type": args.type}
    if getattr(args, "vault_path", None):
        # File attachment via vault wrapper (from `mc vault-search`). The attachment
        # travels through the chat mirror (Slack upload/Telegram sendDocument);
        # the thread history gets a visible 📎 line.
        body["vault_path"] = args.vault_path
    resp = client.request("POST", path, body=body)
    _emit(resp)
    return 0


def _cmd_group_doc(args, client, cfg):
    """mc group-doc — write a group's living result document.

    Only the group's lead may do this (the backend answers everyone else with
    403). The route deliberately goes through the API and not through the file: the
    references mount is read-only in the agent containers — the lead can
    read the document but not write it (proven live 2026-08-21).

    The text comes from a file (--file) or from stdin ('-'), because a
    result document is regularly longer than a command line can carry.
    What is written is always the COMPLETE new state; the file is replaced.
    """
    if getattr(args, "file", None):
        content = pathlib.Path(args.file).read_text(encoding="utf-8")
    else:
        content = resolve_text_arg(args.text, verb="group-doc")
    resp = client.request(
        "PUT",
        f"/api/v1/agent/groups/{args.group_id}/document",
        body={"content": content},
    )
    _emit(_require_result(resp, verb="mc group-doc"))
    return 0


def _add_group_doc_args(p):
    p.add_argument("group_id", help="ID of the group (stated in the synthesis assignment)")
    p.add_argument(
        "text", nargs="?", default="-",
        help="Document text, or '-' for stdin (heredoc/pipe). Alternatively --file.",
    )
    p.add_argument(
        "--file", dest="file", default=None,
        help="File whose content is written as the new result document.",
    )


def _add_msg_args(p):
    p.add_argument(
        "text",
        help="Message text, or '-' to read it from stdin "
             "(heredoc/pipe — for long or multi-line texts).",
    )
    p.add_argument(
        "--type", dest="type", default="message",
        choices=("message", "status", "decision"),
        help="Message type (default: message). Questions -> `mc ask` instead of `mc msg`.",
    )
    p.add_argument(
        "--thread", dest="thread", default=None,
        help="Thread ID (from the `mc inbox` footer) — the reply goes into exactly "
             "this thread instead of the current task's.",
    )
    p.add_argument(
        "--vault-path", dest="vault_path", default=None, metavar="WRAPPER_PATH",
        help="Optional: attach a file — vault wrapper path from "
             "`mc vault-search` (e.g. 'wrappers/files/x.md'). The file goes "
             "along into the chat thread (Slack/Telegram).",
    )
    p.add_argument(
        "--attach", dest="attach", default=None, metavar="FILE",
        help="Optional: attach a file (screenshot, mockup, PDF …) directly to the thread "
             "— e.g. from /workspace. Needs --thread; the chat shows "
             "an image/file tile. Not together with --vault-path.",
    )


def _session_mode(cfg) -> bool:
    return isinstance(getattr(cfg, "comms_session_file", None), str)


def _session_inbox(client, *, peek: bool = False) -> int:
    """`mc inbox` for a terminal session (ADR-100): its own inbox, then ack.
    `--peek` shows without acking (the hook counts what waits this way)."""
    resp = client.request("GET", "/api/v1/agent/comms/inbox") or {}
    messages = resp.get("messages") or []
    if not messages:
        print("No new messages.")
        return 0
    blocks = []
    for m in messages:
        sender = m.get("from") or "?"
        blocks.append(
            f"{m.get('body') or ''}\n\n[thread {m.get('thread_id')} · seq {m.get('seq')} · from {sender}"
            f" · reply: mc send {sender} \"…\"]"
        )
    print("\n\n---\n\n".join(blocks))
    if peek:
        return 0
    for tid, max_seq in (resp.get("threads") or {}).items():
        try:
            client.request("POST", "/api/v1/agent/comms/inbox/ack", body={"thread_id": tid, "seq": max_seq})
        except Exception as e:  # noqa: BLE001 — best-effort ack, next pull redelivers
            print(f"mc inbox: ack for thread {tid} failed: {e}", file=sys.stderr)
    return 0


_SESSION_FRAME_RE = re.compile(r"^\[Message from (\S+) \(")


def _session_sender_address(body: str) -> str:
    """The sender's address from the comms frame line, else a placeholder."""
    m = _SESSION_FRAME_RE.match(body.splitlines()[0] if body else "")
    return m.group(1) if m else "<address>"


def _cmd_inbox(args, client, cfg):
    """mc inbox — nudge+pull: fetch new thread messages + ack them (W2.1).

    Pull delivery: the API call IS the delivery. In nudge mode poll.sh only
    pastes a wake-up call (📬); the agent fetches the content itself with this. Prints each message in the same format poll.sh used to
    paste (incl. `[thread … · seq …]` footer) and then acks per thread the
    highest delivered seq — only the POST /me/inbox/ack consumes the
    message server-side (no more screen-heuristic ack).
    """
    if _session_mode(cfg):
        return _session_inbox(client, peek=bool(getattr(args, "peek", False)))
    resp = client.request("GET", "/api/v1/agent/me/inbox") or {}
    messages = resp.get("messages") or []
    threads = resp.get("threads") or {}
    if not messages:
        print("No new messages.")
        return 0

    blocks = []
    for m in messages:
        footer = (
            f"[thread {m.get('thread_id')} · seq {m.get('seq')} · "
            f"von {m.get('sender', '?')} · typ {m.get('message_type', '?')}]"  # lang-de-ok (footer format shared with poll.sh and the omp bridge)
        )
        block = f"# Neue Nachricht (Interaction 2.0)\n\n{m.get('body') or ''}\n\n{footer}"  # lang-de-ok (shared with poll.sh and the omp bridge)
        if m.get("thread_kind") == "session":
            # Session conversation (ADR-100): written only through the send
            # path (brake, limits). `mc msg --thread` into it is refused with
            # 409 — live finding 2026-11-22, an agent tried exactly that.
            sender_addr = _session_sender_address(m.get("body") or "")
            block += (
                "\n\nSession conversation with another agent — reply: "
                f"`mc send {sender_addr} \"…\"` (not `mc msg --thread`)."
            )
        elif m.get("thread_kind") == "group":
            # Group thread without a round brief (operator @-mention): the
            # room rules live in the reference doc, not in the SOUL.
            block += (
                "\n\nGroup chat — rules: `mc docs groupchat` (short and "
                "clear in the room, details as a document: "
                f"`mc msg --thread {m.get('thread_id')} --attach <file> \"…\"`)."
            )
        blocks.append(block)
    print("\n\n---\n\n".join(blocks))

    # Ack per thread the highest delivered seq (pull = delivery). A failure
    # on one thread must not block the others — idempotent, the
    # next `mc inbox` redelivers anything not acked anyway.
    for tid, max_seq in threads.items():
        try:
            client.request(
                "POST", "/api/v1/agent/me/inbox/ack",
                body={"thread_id": tid, "seq": max_seq},
            )
        except Exception as e:  # noqa: BLE001 — best-effort ack, report + continue
            print(f"mc inbox: ack for thread {tid} failed: {e}", file=sys.stderr)
    return 0


def _cmd_box(args, client, cfg):
    """mc box status — box facts, read-only (ADR-100).

    Answers "is box X free?" from MC itself: per GPU box a verdict
    (free / busy / not_serving / unknown) with its reasons, then each engine
    with model, running requests and switch lock. `not_serving` is never
    "free": during a hand test the engine is stopped by hand.

      mc box status            # all boxes
      mc box status <slug>     # one box
      mc box status --json     # the raw answer
    """
    resp = client.request("GET", "/api/v1/agent/boxes/status") or {}
    boxes = resp.get("boxes") or []
    slug = getattr(args, "slug", None)
    if slug:
        boxes = [b for b in boxes if b.get("slug") == slug]
        if not boxes:
            print(f"mc box status: no box '{slug}' (see `mc box status` for all boxes)")
            return 1
    if getattr(args, "json", False):
        print(json.dumps(resp if not slug else {**resp, "boxes": boxes}, indent=2, default=str))
        return 0
    if not boxes:
        print("No GPU box with an engine is registered in MC.")
        return 0

    blocks = []
    for b in boxes:
        reasons = ", ".join(b.get("reasons") or []) or "-"
        recovery = "auto-recovery on" if b.get("auto_recovery") else "auto-recovery off"
        lines = [f"{b.get('slug')} ({b.get('display_name')}): {b.get('verdict')} — {reasons} · {recovery}"]
        head = b.get("head")
        if head:
            lines.append(f"  head working: run {head.get('run_id')} · {head.get('harness')} · task {head.get('task_id')}")
        for rt in b.get("runtimes") or []:
            running = rt.get("running_requests")
            running_txt = "running ?" if running is None else f"running {running}"
            lock = f"switch lock {rt.get('switch_lock')}"
            if rt.get("load_unknown_reason"):
                lock += f" ({rt['load_unknown_reason']})"
            line = (
                f"  - {rt.get('slug')} [{rt.get('role')}] model {rt.get('model') or '-'} · "
                f"engine {rt.get('engine')} · {running_txt} · {lock}"
            )
            served = rt.get("served_model")
            if served and served != rt.get("model"):
                line += f" · serves {served}"
            switching = rt.get("switching")
            if switching:
                line += f" · switching ({switching.get('phase')}, {switching.get('source')})"
            if rt.get("checked_at"):
                line += f" · checked {rt['checked_at']}"
            lines.append(line)
        blocks.append("\n".join(lines))
    print("\n\n".join(blocks))
    return 0


def _add_box_args(p):
    sub = p.add_subparsers(dest="action", required=False)
    p_status = sub.add_parser("status", help="Box facts: engine, model, running requests, switch lock (read-only)")
    p_status.add_argument("slug", nargs="?", default=None, help="Only this box (host slug)")
    p_status.add_argument("--json", action="store_true", help="Print the raw answer")


# ── Web search (SearXNG via MC) ───────────────────────────────────────────

SEARCH_MAX_RESULTS = 20  # same cap as routers/search.py MAX_RESULTS


def _search_n(raw: str) -> int:
    try:
        n = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--n must be a number, got {raw!r}")
    if not 1 <= n <= SEARCH_MAX_RESULTS:
        raise argparse.ArgumentTypeError(f"--n must be 1-{SEARCH_MAX_RESULTS}, got {n}")
    return n


def _add_search_args(p):
    p.add_argument("words", nargs="+", help="What to search for (no private data)")
    p.add_argument("--lang", default=None, help="Result language, e.g. de or en (default: engine decides)")
    p.add_argument("--n", type=_search_n, default=8, help=f"Number of results, 1-{SEARCH_MAX_RESULTS} (default 8)")
    p.add_argument("--json", action="store_true", help="Print the raw answer")


def _cmd_search(args, client, cfg):
    """mc search — web search through MC (GET /api/v1/search -> SEARCH_URL).

    The agent needs no route to the engine; MC holds its address.
    """
    words = " ".join(" ".join(args.words).split())
    if not words:
        raise UsageError("the search text is empty")
    query = {"q": words, "n": args.n}
    if args.lang:
        query["lang"] = args.lang
    resp = client.request("GET", "/api/v1/search", query=query)
    if args.json:
        print(json.dumps(resp, indent=2, default=str))
        return 0
    results = (resp or {}).get("results") or []
    if not results:
        print(f"No results for '{words}'. Try other words.")
        return 0
    print(f"{len(results)} results for '{words}':")
    for i, item in enumerate(results, 1):
        print(f"{i}. {item.get('title') or item.get('url')}")
        print(f"   {item.get('url')}")
        if item.get("snippet"):
            print(f"   {item['snippet']}")
    print("Cite the url of every fact you use from these results.")
    return 0


# ── Talking across harnesses (ADR-100) ────────────────────────────────────

_NAME_CLEAN = re.compile(r"[^a-z0-9._-]+")


def _name_part(raw: str) -> str:
    """A safe address part: last path segment, lower case, letters / digits /
    . _ - only, at most 40 characters."""
    base = (raw or "").rstrip("/").split("/")[-1].strip().lower()
    clean = _NAME_CLEAN.sub("-", base).strip("-.")[:40]
    return clean or "unknown"


def _post_with_token(cfg, path: str, body: dict, token: str):
    from dataclasses import replace
    return Client(replace(cfg, agent_token=token)).request("POST", path, body=body)


def _write_session_file(path: str, data: dict) -> None:
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _cmd_hello(args, client, cfg):
    """mc hello — enroll this terminal session with a guest card (ADR-100).

    The operator issues the card in MC. The card only enrolls; MC answers
    with this session's own token (only comms:talk, expires with the card),
    written to --session-file (mode 0600). Address: harness@machine:folder.
    """
    card = args.card or os.environ.get("MC_GUEST_CARD", "")
    card_file = args.card_file
    if not card and not card_file:
        # Same default as the hook and the README: ~/.mc/comms/guest-card.
        default = os.environ.get("MC_GUEST_CARD_FILE") or os.path.join(
            os.path.expanduser("~"), ".mc", "comms", "guest-card")
        if os.path.isfile(default):
            if os.stat(default).st_mode & 0o077:
                raise UsageError(f"guest card {default} is readable by others: chmod 600 it")
            card_file = default
    if card_file:
        try:
            card = pathlib.Path(card_file).read_text(encoding="utf-8").strip()
        except OSError as e:
            raise UsageError(f"guest card file not readable: {e}")
    if not card:
        raise UsageError("no guest card: --card-file <file>, --card <token> or MC_GUEST_CARD")
    session_file = args.session_file or os.environ.get("MC_COMMS_SESSION_FILE")
    if not session_file:
        raise UsageError("no session file: --session-file <path> or MC_COMMS_SESSION_FILE")
    import socket
    body = {
        "harness": _name_part(args.harness),
        "machine": _name_part(args.machine or socket.gethostname().split(".")[0]),
        "folder": _name_part(args.folder or os.getcwd()),
    }
    from .config import read_session_file

    resp = _require_result(_post_with_token(cfg, "/api/v1/agent/comms/hello", body, card), verb="hello")
    _write_session_file(session_file, {
        "token": resp["token"],
        "address": resp["address"],
        "expires_at": resp.get("expires_at"),
        "api_url": cfg.api_url,
        "state": {"listening": True, "busy": False, "task": None, "accept": "accept"},
    })
    print(f"{resp['address']} · expires {resp.get('expires_at')}")
    if args.keepalive_pid:
        loop_pid = _spawn_keepalive(session_file, args.keepalive_pid)
        data = read_session_file(session_file)
        _write_session_file(session_file, {**data, "keepalive_pid": loop_pid})
    return 0


def _spawn_keepalive(session_file: str, pid: int) -> int:
    """Background sign of life every 30 s while the owning process lives."""
    import subprocess
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {**os.environ, "MC_COMMS_SESSION_FILE": session_file,
           "PYTHONPATH": pkg_parent + os.pathsep + os.environ.get("PYTHONPATH", "")}
    proc = subprocess.Popen(
        [sys.executable, "-m", "mc_cli", "presence", "--loop", "--pid", str(pid)],
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return proc.pid


def _add_hello_args(p):
    p.add_argument("--card-file", default=None, help="File with the guest card token")
    p.add_argument("--card", default=None, help="Guest card token (prefer --card-file)")
    p.add_argument("--harness", default="claude")
    p.add_argument("--machine", default=None, help="Default: this host's short name")
    p.add_argument("--folder", default=None, help="Default: the current folder's name")
    p.add_argument("--session-file", default=None, help="Where to store the session token (0600)")
    p.add_argument("--keepalive-pid", type=int, default=None,
                   help="Send a sign of life every 30 s while this process lives")


def _cmd_bye(args, client, cfg):
    """mc bye — a terminal session ends its own token (the hook runs it when
    the session closes)."""
    resp = _require_result(client.request("POST", "/api/v1/agent/comms/bye"), verb="bye")
    print(f"bye · {resp.get('address')}")
    return 0


def _cmd_who(args, client, cfg):
    """mc who — who is reachable: alive and listening, kept apart."""
    resp = client.request("GET", "/api/v1/agent/comms/who") or {}
    if getattr(args, "json", False):
        print(json.dumps(resp, indent=2, default=str))
        return 0
    rows = resp.get("sessions") or []
    if resp.get("warming_up"):
        print("(MC started less than 60 s ago — 'unknown' means not reported yet)")
    if not rows:
        print("Nobody may talk right now.")
        return 0
    def _yn(v):
        return "unknown" if v is None else ("yes" if v else "no")
    for r in rows:
        line = (f"{r.get('address')} · {r.get('kind')} · {r.get('harness') or '-'} · "
                f"alive {r.get('alive')} · listening {_yn(r.get('listening'))}")
        if r.get("busy"):
            line += " · busy"
        if r.get("accept") and r.get("accept") != "accept":
            line += f" · {r['accept']}"
        if r.get("task"):
            line += f" · {r['task']}"
        if r.get("address") == resp.get("me"):
            line += " · (you)"
        print(line)
    return 0


def _add_who_args(p):
    p.add_argument("--json", action="store_true")


def _cmd_send(args, client, cfg):
    """mc send <to> <text|-> — a message to one named session. Information
    only: it never grants a right; risky actions still go through MC's
    approval cards."""
    text = resolve_text_arg(args.text, verb="send")
    resp = _require_result(
        client.request("POST", "/api/v1/agent/comms/send", body={"to": args.to, "body": text}),
        verb="send",
    )
    line = f"sent to {resp.get('to')} · {resp.get('delivery')}"
    if resp.get("paused"):
        line += " · conversation paused — waits for the operator's approval card"
    print(line)
    return 0


def _add_send_args(p):
    p.add_argument("to", help="Address from `mc who` (or a unique short name)")
    p.add_argument("text", help="Message text, or - for stdin")


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _cmd_presence(args, client, cfg):
    """mc presence — sign of life + listening / busy / task / accept mode.
    In a terminal session the state is kept in the session file, so the
    keepalive loop (--loop --pid) reports what the hooks last set."""
    session_file = getattr(cfg, "comms_session_file", None)
    session_file = session_file if isinstance(session_file, str) else None
    from .config import read_session_file

    if args.loop:
        if not args.pid:
            raise UsageError("--loop needs --pid <process to follow>")
        while _pid_alive(args.pid):
            state = (read_session_file(session_file).get("state") if session_file else None) or {}
            body = {"listening": state.get("listening", True), "busy": bool(state.get("busy")),
                    "task": state.get("task"), "accept": state.get("accept", "accept")}
            try:
                client.request("POST", "/api/v1/agent/comms/presence", body=body)
            except Exception as e:  # noqa: BLE001
                if "401" in str(e):
                    return 0  # session revoked or expired: stop quietly
            time.sleep(args.interval)
        return 0

    data = read_session_file(session_file) if session_file else {}
    state = dict(data.get("state") or {"listening": True, "busy": False, "task": None, "accept": "accept"})
    if args.busy:
        state["busy"] = True
    if args.idle:
        state["busy"] = False
    if args.task is not None:
        state["task"] = args.task or None
    if args.not_listening:
        state["listening"] = False
    if args.listening:
        state["listening"] = True
    if args.accept:
        state["accept"] = args.accept
    body = {"listening": state.get("listening", True), "busy": bool(state.get("busy")),
            "task": state.get("task"), "accept": state.get("accept", "accept")}
    client.request("POST", "/api/v1/agent/comms/presence", body=body)
    if session_file and data:
        _write_session_file(session_file, {**data, "state": body})
    return 0


def _add_presence_args(p):
    g = p.add_mutually_exclusive_group()
    g.add_argument("--busy", action="store_true")
    g.add_argument("--idle", action="store_true")
    lg = p.add_mutually_exclusive_group()
    lg.add_argument("--listening", action="store_true")
    lg.add_argument("--not-listening", action="store_true")
    p.add_argument("--task", default=None)
    p.add_argument("--accept", choices=("accept", "hold", "refuse"), default=None)
    p.add_argument("--loop", action="store_true", help="Keep reporting until --pid ends")
    p.add_argument("--pid", type=int, default=None)
    p.add_argument("--interval", type=float, default=30.0)


def _cmd_thread(args, client, cfg):
    """mc thread — read back your own task thread (context reconstruction).

    Counterpart to `mc inbox`: **consumes nothing.** `mc inbox` acks (fetching
    IS the delivery), `mc thread` only looks. After a
    restart/crash/`/clear` you read the conversation history back here, without
    losing unread messages.

    Usage:
      mc thread                       # latest 50 messages of the current task
      mc thread --limit 10
      mc thread --before-seq 12       # older page (value from the hint below)
      mc thread --since-seq 12        # only what was added since
      mc thread --task-id <uuid>      # another own task (also a finished one)
    """
    resp = client.request(
        "GET",
        "/api/v1/agent/me/thread",
        query={
            "task_id": getattr(args, "task_id", None),
            "limit": args.limit,
            "since_seq": getattr(args, "since_seq", None),
            "before_seq": getattr(args, "before_seq", None),
        },
    ) or {}

    if getattr(args, "json", False):
        print(json.dumps(resp, indent=2, default=str))
        return 0

    if not resp.get("task_id"):
        print("No active task — nothing to read back.")
        return 0

    print(f"# Thread — {resp.get('task_title')} ({resp.get('task_status')})")
    print(
        f"# task {resp['task_id']} · latest_seq {resp.get('latest_seq', 0)} "
        f"· your ack: {resp.get('my_acked_seq', 0)}"
    )
    print()

    messages = resp.get("messages") or []
    if not messages:
        print("No messages in this thread.")
        return 0

    for m in messages:
        author = (m.get("author") or {}).get("display") or "?"
        print(f"[seq {m.get('seq')} · {author} · {m.get('created_at', '?')}]")
        print(m.get("body") or "")
        print()

    if resp.get("budget_truncated"):
        # Never let a partial history look complete — an agent acting
        # confidently on half the story is worse than one that knows it is
        # missing a piece.
        print("# ⚠ truncated: character budget reached, older messages are missing.")
    if resp.get("has_more_before"):
        print(f"# older messages: mc thread --before-seq {messages[0].get('seq')}")
    return 0


def _add_thread_args(p):
    p.add_argument("--task-id", dest="task_id",
                   help="Another own task (default: current task)")
    p.add_argument("--limit", type=int, default=50,
                   help="Number of messages per page (1-200, default 50)")
    p.add_argument("--since-seq", dest="since_seq", type=int,
                   help="Only messages newer than this seq")
    p.add_argument("--before-seq", dest="before_seq", type=int,
                   help="Older page: messages older than this seq")
    p.add_argument("--json", action="store_true", help="Raw JSON instead of transcript")


def _add_ask_args(p):
    p.add_argument(
        "question",
        help="Question text, or '-' to read it from stdin (heredoc/pipe).",
    )
    p.add_argument(
        "--blocking", action="store_true",
        help="Task status -> waiting (session pauses until answered instead of continuing to work)",
    )
    p.add_argument("--to", choices=["boss", "mark", "agent"], default="boss")
    p.add_argument("--priority", choices=["low", "medium", "high", "critical"], default="medium")
    p.add_argument("--options", help="Comma-separated answer options")
    p.add_argument("--default", help="Default answer if no reaction occurs")
    p.add_argument("--deadline", help="ISO deadline (e.g. 2026-07-20T12:00:00Z)")


def _cmd_help(args, client, cfg):
    board_id, _ = cfg.require_task_context()
    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/help-request",
        body={
            "needed_role": args.role,
            "title": args.title,
            "context": args.context,
            "priority": args.priority,
        },
    )
    _emit(resp)
    return 0


def _add_help_args(p):
    p.add_argument("role", help="Role that should help (e.g. reviewer, developer)")
    p.add_argument("--title", required=True)
    p.add_argument("--context", required=True)
    p.add_argument("--priority", choices=["low", "medium", "high", "critical"])


def _cmd_delegate(args, client, cfg):
    """Atomic: create a subtask + block the parent task + wait for the callback.

    Replaces `mc task-create + mc blocked` done separately. Creates NO operator approval.
    """
    import uuid as _uuid

    # Board resolution (Task f8c9cdb9, 2026-09-16): `mc delegate` demanded
    # TASK_ID+BOARD_ID up front via require_task_context(), which made
    # `--parent <task-id>` unusable in exactly the situation it exists for — a
    # Board Lead with no active task and therefore no dispatch context in the
    # env. The parent is named explicitly, so the only thing actually needed is
    # the board the delegation lands on: take it from the env when a dispatch
    # context is present, otherwise from the caller's own /me record. The real
    # guards (parent exists, same board, not closed, ownership) stay on the
    # backend — this only removes the CLI's premature refusal.
    board_id = cfg.board_id
    if not board_id:
        me = client.request("GET", "/api/v1/agent/me")
        board_id = me.get("board_id") if isinstance(me, dict) else None
        if not board_id:
            raise UsageError(
                "BOARD_ID is not set and /api/v1/agent/me returns no "
                "board — `mc delegate` needs a target board. Set BOARD_ID "
                "in the env or assign the agent to a board."
            )

    if not args.description or len(args.description.strip()) < 10:
        raise UsageError(
            "--description is required (at least 10 characters) — describe clearly what the "
            "target agent should deliver, guardrails and definition of done."
        )

    # --to: pass a UUID through, resolve a name via board agent lookup
    target_id: str | None = None
    try:
        _uuid.UUID(args.to)
        target_id = args.to
    except ValueError:
        agents_resp = client.request("GET", f"/api/v1/agent/boards/{board_id}/agents")
        if not isinstance(agents_resp, list):
            raise UsageError(f"Agent lookup failed: {agents_resp}")
        wanted = args.to.lower()
        matches = [a for a in agents_resp if a.get("name", "").lower() == wanted]
        if len(matches) > 1:
            dup = ", ".join(f"{m.get('name', '?')} ({m['id']})" for m in matches)
            raise UsageError(
                f"Several agents named '{args.to}': {dup}. "
                f"Use the UUID directly instead of the name."
            )
        if not matches:
            names = ", ".join(a.get("name", "?") for a in agents_resp)
            raise UsageError(
                f"No agent '{args.to}' on this board. Available: {names}"
            )
        target_id = matches[0]["id"]

    body = {
        "title": args.title,
        "description": args.description,
        "assigned_agent_id": target_id,
        "callback": not args.no_callback,
    }
    if args.priority:
        body["priority"] = args.priority
    if getattr(args, "origin_thread", None):
        body["origin_thread_id"] = args.origin_thread
    if getattr(args, "parent", None):
        body["parent_task_id"] = args.parent
    if getattr(args, "repo", None):
        body["repo_id"] = args.repo
    if getattr(args, "no_repo_reason", None):
        body["no_repo_reason"] = args.no_repo_reason

    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/delegate",
        body=body,
    )
    _require_result(resp, verb="mc delegate")
    _emit(resp)
    return 0


def _add_delegate_args(p):
    p.add_argument("title", help="Short title for the subtask")
    p.add_argument(
        "--to",
        required=True,
        help="Target agent (name or UUID) — e.g. --to Researcher",
    )
    p.add_argument(
        "--description",
        required=True,
        help="What should the agent deliver? Goal, context, guardrails, DoD.",
    )
    p.add_argument(
        "--priority",
        choices=["low", "medium", "high", "critical"],
        help="Priority for the subtask (default: inherits from the parent)",
    )
    p.add_argument(
        "--no-callback",
        action="store_true",
        help="Fire-and-forget — parent stays in_progress, no auto-resume on subtask done",
    )
    p.add_argument(
        "--origin-thread",
        metavar="THREAD_ID",
        help=(
            "Origin conversation (thread ID from the mc-inbox footer). The final "
            "report is mirrored server-side into this chat thread. Without "
            "it the subtask inherits the origin of the parent task."
        ),
    )
    p.add_argument(
        "--parent",
        metavar="TASK_ID",
        help=(
            "Explicit parent task ID instead of the implicit resolution via the "
            "own active card. Use it if you have no active card (no "
            "409 'Kein aktiver Task') or deliberately want to attach to a DIFFERENT card than your "  # lang-de-ok (server message)
            "own active one. Without --parent AND without an active card "
            "the server rejects with 409 — NO root card is created anymore. Without an "
            "active task --parent is therefore the only way to delegate, and "
            "TASK_ID/BOARD_ID do not have to be in the env for it (the board "
            "comes from /api/v1/agent/me if necessary)."
        ),
    )
    p.add_argument(
        "--repo",
        metavar="SLUG_OR_UUID",
        help=(
            "Bind a registry repo to the new card (ADR-052) — UUID or "
            "name slug ('owner/name' or just 'name'). Resolution + active check "
            "happen server-side; an unknown or deactivated repo "
            "is rejected by the server. Every card that touches our own codebase "
            "should set this — without a binding an ad-hoc task "
            "(no project) lands in the shared ad-hoc repo."
        ),
    )
    p.add_argument(
        "--no-repo-reason",
        metavar="REASON",
        help=(
            "Deliberately delegate WITHOUT a repo binding, with a reason. The server "
            "otherwise rejects every delegation whose title/description names concrete "
            "file locations ('path/file.py:123') and carries neither --repo "
            "nor a project — such cards would otherwise land in the "
            "shared ad-hoc clone instead of the codebase. Use it for "
            "research/docs or work in another repo; the reason is "
            "documented as a comment on the card."
        ),
    )


def _cmd_deliverable(args, client, cfg):
    board_id, task_id = cfg.require_task_context()
    import os as _os
    import shutil as _shutil

    # Backend accepts local paths under several task-scoped prefixes (see
    # backend/app/services/deliverable_paths.py::accepted_path_prefixes):
    #   /deliverables/<task_id>/        agent container (self-created files)
    #   /shared-deliverables/<task_id>/ mc-playwright sidecar (PDF, screenshots)
    #   ~/.mc/deliverables/<task_id>/   host worker (Hermes, Grok — launchd, no Docker)
    # URLs (http/https) + content-only are also allowed.
    #
    # Host vs. container: the host root is read-only, /deliverables/<task_id>/
    # cannot be created there. If /deliverables does not exist as a directory,
    # mc-cli runs on the host → the root is redirected to ~/.mc/deliverables/<task_id>/
    # (accepted by the backend + servable 1:1 via the docker-compose ${HOME}/.mc
    # mount).
    path = args.path
    is_host_runtime = not _os.path.isdir("/deliverables")
    if is_host_runtime:
        deliverables_root = _os.path.expanduser(f"~/.mc/deliverables/{task_id}")
    else:
        deliverables_root = f"/deliverables/{task_id}"
    agent_prefix = f"{deliverables_root}/"
    sidecar_prefix = f"/shared-deliverables/{task_id}/"
    accepted_local_prefixes = (agent_prefix, sidecar_prefix)

    if is_host_runtime:
        # Host root is read-only, but ~/.mc is not — create the directory
        # proactively so the agent can write into it directly.
        _os.makedirs(deliverables_root, exist_ok=True)

    if path:
        is_url = path.startswith(("http://", "https://"))
        if is_url:
            pass  # let it through
        elif path.startswith("/"):
            if not any(path.startswith(p) for p in accepted_local_prefixes):
                # Absolute path outside the allowed zones:
                # - If the source file exists + /deliverables/<task_id>/ is writable → auto-copy.
                # - /shared-deliverables/ is read-only for agents → no auto-copy.
                # - Otherwise: clear UsageError with fix options.
                filename = _os.path.basename(path.rstrip("/"))
                dest = _os.path.join(deliverables_root, filename)
                src_exists = _os.path.isfile(path)
                dest_writable = _os.path.isdir(deliverables_root) or _os.access(
                    _os.path.dirname(deliverables_root), _os.W_OK
                )
                if src_exists and dest_writable:
                    try:
                        _os.makedirs(deliverables_root, exist_ok=True)
                        _shutil.copy2(path, dest)
                        print(
                            f"(auto-copied {path} → {dest})",
                            file=sys.stderr,
                        )
                        path = dest
                    except OSError as e:
                        raise UsageError(
                            f"Deliverable path must be under {agent_prefix} or {sidecar_prefix}.\n"
                            f"  Given:     {path}\n"
                            f"  Auto-copy to {dest} failed: {e}\n"
                            f"Manual fix: cp '{path}' '{dest}' && retry."
                        )
                else:
                    raise UsageError(
                        f"Deliverable path must be under one of these prefixes:\n"
                        f"  {agent_prefix}  (self-created files)\n"
                        f"  {sidecar_prefix}  (mc pdf / mc verify output)\n"
                        f"  Given: {path}\n\n"
                        f"Fix options:\n"
                        f"  (a) Copy the file over: cp '{path}' '{agent_prefix}{filename}'\n"
                        f"  (b) Text only: --type document --content \"<full text>\" (without --path)\n"
                        f"  (c) URL: --type url --path 'https://...'"
                    )
            # accepted prefix — let it through
        else:
            # Relative path → auto-rewrite to /deliverables/<task_id>/<rel>.
            # Strip literal "./" prefix (only that, not an lstrip that eats everything).
            relative = path[2:] if path.startswith("./") else path
            source_relative = relative
            # Legacy form ".mc-deliverables/<task_id>/foo" → extract file name
            marker = f".mc-deliverables/{task_id}/"
            if marker in relative:
                relative = relative.split(marker, 1)[1]
            else:
                # Zone prefix duplication (task 3a17837f, 2026-07-13): the agent
                # already registers a zone-relative path such as
                # "deliverables/<task_id>/foo" (container) or
                # ".mc/deliverables/<task_id>/foo" / "~/.mc/deliverables/<task_id>/foo"
                # (host) — a blind os.path.join duplicates the prefix. Strip
                # analogously to the legacy marker if it occurs in the path.
                zone_markers = (
                    f"deliverables/{task_id}/",
                    f".mc/deliverables/{task_id}/",
                    f"~/.mc/deliverables/{task_id}/",
                )
                for zone_marker in zone_markers:
                    if zone_marker in relative:
                        relative = relative.split(zone_marker, 1)[1]
                        break
            dest = _os.path.join(deliverables_root, relative)
            # "Relative path in the workspace (preferred)": the file lies in the
            # agent's CWD — COPY it into the deliverables zone, do not just
            # rewrite the path (otherwise phantom row, incident 2026-07-12).
            # The source stays the unstripped path — the file lies where
            # the agent actually specified it.
            if not _os.path.isfile(dest) and _os.path.isfile(source_relative):
                _os.makedirs(_os.path.dirname(dest), exist_ok=True)
                _shutil.copy2(source_relative, dest)
                print(f"(auto-copied {source_relative} → {dest})", file=sys.stderr)
            path = dest

        # Phantom guard (horror forest incident 2026-07-12): a path in the
        # own deliverables zone used to be registered unchecked — the
        # agent gave the TARGET path without copying the file there, and
        # the UI ran into 404s. Register only if the file exists.
        # (The sidecar prefix /shared-deliverables/ stays unchecked: not mounted on the
        # host, an existence check there would be a false negative.)
        if path and not is_url and path.startswith(agent_prefix) \
                and not _os.path.isfile(path):
            raise UsageError(
                f"Deliverable file does not exist: {path}\n"
                f"Registration aborted (otherwise the UI points into the void).\n"
                f"Fix options:\n"
                f"  (a) Create/copy the file first: cp <source> '{path}'\n"
                f"  (b) Specify a workspace-relative path (is auto-copied)\n"
                f"  (c) Text only: --type document --content \"...\" (without --path)"
            )

    body = {
        "deliverable_type": args.type,
        "title": args.title,
        "path": path,
        "description": args.description,
        "content": args.content,
        "is_reusable": args.reusable,
        "task_id": str(task_id),  # override for the backend resolver
    }
    from .errors import ClientError as _ClientError
    try:
        resp = client.request("POST", "/api/v1/agent/me/deliverable", body=body)
    except _ClientError as e:
        if "HTTP 404" in str(e):
            # Old backend without /me/* — fallback to the board-scoped URL
            body.pop("task_id", None)
            resp = client.request(
                "POST",
                f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/deliverables",
                body=body,
            )
        else:
            raise
    _emit(resp)
    return 0


def _add_deliverable_args(p):
    p.add_argument("--title", required=True)
    p.add_argument("--path", help="Relative path in the workspace (preferred)")
    p.add_argument(
        "--type",
        dest="type",
        choices=["screenshot", "file", "url", "artifact", "document", "data", "video"],
        default="file",
    )
    p.add_argument("--description")
    p.add_argument("--content", help="Inline content instead of a file")
    p.add_argument("--reusable", action="store_true", help="Reusable across projects")


def _cmd_deliverable_get(args, client, cfg):
    """Read a single deliverable with the full content field.

    By default the LIST endpoint (GET /deliverables) returns no content —
    response size limit. This command is the canonical verification
    route: after registering a deliverable the agent can double-check the
    stored content here (content_length, content body) instead of
    speculatively re-registering.

    Usage:
      mc deliverable-get <deliverable-uuid>
      mc deliverable-get <uuid> --task <task-uuid>   # a different task than the active one

    Returns JSON with content + content_length + meta fields.
    """
    board_id, task_id = cfg.require_task_context()
    target_task = args.task or str(task_id)
    resp = client.request(
        "GET",
        f"/api/v1/agent/boards/{board_id}/tasks/{target_task}/deliverables/{args.deliverable_id}",
    )
    _emit(resp)
    return 0


def _add_deliverable_get_args(p):
    p.add_argument(
        "deliverable_id",
        help="UUID of the deliverable (from the POST /deliverables response)",
    )
    p.add_argument(
        "--task",
        default=None,
        help=(
            "Optional: override the task UUID (default: current task from "
            "/tmp/mc-context.env). Useful if the deliverable owner is a "
            "different task than the active one — e.g. boss reads a researcher "
            "deliverable from the finished research subtask."
        ),
    )


def _cmd_verify(args, client, cfg):
    """Visual verification — screenshots + performance metrics via the mc-playwright service.

    Uses the central Playwright container in the MC backend. Agents need NO
    browser setup of their own anymore (bug 3 of 2026-04-22 — a tester spent 12+ min
    searching for the Chrome path).

    Simple usage:
      mc verify --url https://t2.argyelan.ch
      mc verify --url ... --viewports desktop,mobile,tablet --no-scroll
      mc verify --url ... --caption "Final check"

    Logged-in state + interaction (since 2026-04-23):
      # Set the JWT directly in localStorage:
      mc verify --url http://caddy/ --auth-token "$JWT"

      # Login via vault credential (credential_type=login, url set):
      mc verify --url http://caddy/ --login-as <credential-uuid>

      # Open a modal + wait for render + take only the viewport:
      mc verify --url http://caddy/ --auth-token "$JWT" \\
        --click 'button:has-text("New task")' \\
        --wait-for '[data-testid="create-task-modal"]' \\
        --no-full-page

      # Combine several clicks + fills (each flag repeatable):
      mc verify --url http://caddy/ \\
        --fill 'input[name=email]=mark@example.com' \\
        --fill 'input[name=password]=secret' \\
        --click 'button[type=submit]'
    """
    board_id, task_id = cfg.require_task_context()
    viewports = [v.strip() for v in args.viewports.split(",") if v.strip()]

    # Build the interactions — order as on the command line (argparse
    # keeps the order within one action list, but does not mix them
    # between --click and --fill. For complex scripts use the
    # endpoint directly. For 90% of cases this is enough: fills first, then
    # clicks, wait at the end).
    interactions: list[dict] = []
    for sel in (args.fill or []):
        if "=" not in sel:
            raise UsageError(f"--fill needs the form 'selector=value' (got: {sel!r})")
        selector, value = sel.split("=", 1)
        interactions.append({"action": "fill", "selector": selector, "value": value})
    for sel in (args.click or []):
        interactions.append({"action": "click", "selector": sel})

    body: dict = {
        "url": args.url,
        "viewports": viewports,
        "scroll": not args.no_scroll,
        "metrics": not args.no_metrics,
        "send_to_telegram": not args.no_telegram,
        "full_page": not args.no_full_page,
    }
    if args.caption:
        body["caption"] = args.caption
    if args.auth_token:
        body["auth_token"] = args.auth_token
    if args.login_as:
        body["credential_id"] = args.login_as
    if interactions:
        body["interactions"] = interactions
    if args.wait_for:
        body["wait_for_selector"] = args.wait_for
    if args.force_telegram_resend:
        body["force_telegram_resend"] = True

    resp = client.request(
        "POST",
        f"/api/v1/agent/tasks/{task_id}/visual-verify",
        body=body,
    )
    _emit(resp)
    return 0


def _cmd_pdf(args, client, cfg):
    """Markdown/HTML → PDF via the mc-playwright sidecar. Zero local setup.

    Why not install chromium/puppeteer yourself: the agent container
    is an x86 Linux image under Rosetta on a Mac M4 (ARM). Every locally
    downloaded Chrome binary fails with `rosetta error: failed to open
    elf`. The mc-playwright sidecar runs ARM-native — `mc pdf` is the
    safe alternative.

    Input: markdown from a file (`--file`) or stdin (`-`).
    Output: PDF automatically registered as a TaskDeliverable, the deliverable ID
    is returned in the response (for `mc telegram --file <id>`).

    Examples:
      mc pdf --title "Q1 Report" --file report.md
      cat report.md | mc pdf --title "Q1 Report" -
      mc pdf --title "Report" --file report.md --filename-prefix q1-report
    """
    # Source: markdown content
    import sys as _sys
    if args.file == "-" or (args.file is None and not _sys.stdin.isatty()):
        markdown = _sys.stdin.read()
    elif args.file:
        try:
            with open(args.file, "r", encoding="utf-8") as f:
                markdown = f.read()
        except OSError as e:
            raise UsageError(f"Markdown file not readable: {args.file} ({e})")
    else:
        raise UsageError(
            "No markdown input. Use --file <path.md> or pipe via stdin (--file -)."
        )

    if not markdown.strip():
        raise UsageError("Markdown input is empty.")

    # Task context: optional — the backend resolves via spawn_session_key if not set
    try:
        board_id, task_id = cfg.require_task_context()
    except Exception:
        board_id, task_id = None, None

    body: dict = {
        "title": args.title,
        "markdown": markdown,
        "filename_prefix": args.filename_prefix or "report",
    }
    if task_id:
        body["task_id"] = str(task_id)  # override for the backend resolver
    if args.description:
        body["description"] = args.description
    if args.custom_css:
        try:
            with open(args.custom_css, "r", encoding="utf-8") as f:
                body["custom_css"] = f.read()
        except OSError as e:
            raise UsageError(f"CSS file not readable: {args.custom_css} ({e})")

    from .errors import ClientError as _ClientError
    try:
        resp = client.request("POST", "/api/v1/agent/me/pdf", body=body)
    except _ClientError as e:
        if "HTTP 404" in str(e) and board_id and task_id:
            # Old backend without /me/* — fallback to the board-scoped URL
            body.pop("task_id", None)
            resp = client.request(
                "POST",
                f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/pdf",
                body=body,
            )
        else:
            raise
    _emit(resp)
    return 0


def _add_pdf_args(p):
    p.add_argument("--title", required=True, help="PDF title (appears in the document header)")
    p.add_argument(
        "--file",
        default=None,
        help="Path to the markdown file, or '-' for stdin",
    )
    p.add_argument(
        "--filename-prefix",
        dest="filename_prefix",
        default="report",
        help="File name prefix (default: 'report' → report.pdf)",
    )
    p.add_argument("--description", help="Description for the deliverable listing")
    p.add_argument(
        "--custom-css",
        dest="custom_css",
        help="Optional: path to a custom CSS file (loaded in addition to the default stylesheet)",
    )


def _add_verify_args(p):
    p.add_argument("--url", required=True, help="Target URL (https://...)")
    p.add_argument(
        "--viewports",
        default="desktop,mobile",
        help="Comma-separated: desktop|mobile|tablet (default: desktop,mobile)",
    )
    p.add_argument("--no-scroll", action="store_true", help="no scroll positions")
    p.add_argument("--no-metrics", action="store_true", help="no performance metrics")
    p.add_argument(
        "--no-telegram", action="store_true",
        help="Do NOT send screenshots to the reports Telegram (only save as a deliverable)",
    )
    p.add_argument("--caption", help="HTML caption for the first Telegram image")
    # --- Interaction mode -----------------------------------------------------
    p.add_argument(
        "--auth-token",
        help="JWT is set as localStorage['mc_auth_token'] before navigate (logged in to the MC UI).",
    )
    p.add_argument(
        "--login-as",
        help="Credential UUID from the vault (type=login, url set). The backend resolves it and does the form login.",
    )
    p.add_argument(
        "--click",
        action="append",
        help="CSS selector — clicked before the screenshot. Repeatable for several clicks.",
    )
    p.add_argument(
        "--fill",
        action="append",
        help="Form fill as 'selector=value'. Repeatable. Executed BEFORE --click.",
    )
    p.add_argument(
        "--wait-for",
        help="CSS selector — waits until visible after navigate+interactions, before the screenshot.",
    )
    p.add_argument(
        "--no-full-page",
        action="store_true",
        help="Take only the viewport (not full-page). Useful for modal-only shots.",
    )
    p.add_argument(
        "--force-telegram-resend",
        action="store_true",
        help="Sends screenshots to Telegram even if this task already had a "
             "visual-verify Telegram send. Default: per-task dedup "
             "(24h TTL) prevents duplicates across several self-verify runs.",
    )


# Endpoint chain for the operator report, newest first. There is NO
# automatic fallback mechanism in the client — the `endpoints` tuples of the
# CommandSpecs are pure introspection (backend/tests/test_mc_cli_endpoints.py);
# the 404 hopping deliberately lives hand-coded in the handler (same pattern as
# `mc pdf` / `mc deliverable`). HTTP 404 = the backend does not know the route yet
# -> next entry; every other error propagates immediately.
_REPORT_ENDPOINT_CHAIN = (
    "/api/v1/agent/me/report",      # canonical, channel-neutral (new backend)
    "/api/v1/agent/me/telegram",    # alias route (older backend without /me/report)
    "/api/v1/agent/telegram/send",  # oldest backend without /me/*
)


def _cmd_report(args, client, cfg):
    """Send a structured report to the operator — where it goes (Telegram,
    Slack, …) is decided by the server configuration, not by the agent.

    One handler for two verbs: `mc report` (canonical) and `mc telegram`
    (historical alias — running agent sessions only know the old name).

    Text comes as a positional arg OR via stdin (for `-` or an empty arg). Supports
    HTML tags: <b>bold</b>, <i>italic</i>, <code>code</code>, <a href="...">link</a>.

    Use for info delivery at task end — NOT for status spam.

    Task context: in subagent dispatch mode workers have no `current_task_id`
    in the agent record. The CLI reads the task ID from /tmp/mc-context.env (set by
    poll.sh at dispatch) and sends it along as `task_id` — so that the
    backend can set the report-sent flag on the correct task.
    """
    # argparse sets dest="command" to the called verb name — this way
    # error messages name the verb the agent actually typed.
    verb = getattr(args, "command", None) or "report"
    # Same convention as every other prose verb (resolve_text_arg) — this one
    # had it first, hand-rolled; sharing it is what stops the two drifting.
    text = resolve_text_arg(args.text, verb=verb)

    body: dict = {"text": text}
    photo_id = getattr(args, "photo", None)
    file_id = getattr(args, "file", None)
    vault_path = getattr(args, "vault_path", None)
    if sum(1 for v in (photo_id, file_id, vault_path) if v) > 1:
        raise UsageError(
            "--photo, --file and --vault-path are mutually exclusive. "
            "Use ONE of them."
        )
    if photo_id:
        # Photo attachment via screenshot deliverable. The backend does sendPhoto
        # instead of sendMessage and takes text as the caption (1024 character Telegram limit).
        body["deliverable_id"] = photo_id
    elif file_id:
        # File attachment (PDF/Office/ZIP/...) via any deliverable with a path.
        # The backend does sendDocument (no compression, max 50 MB).
        body["document_deliverable_id"] = file_id
    elif vault_path:
        # Ad-hoc attachment via vault wrapper path (from `mc vault-search`) — for
        # files WITHOUT a task/deliverable. The API field has existed since the
        # voice concierge; the backend resolves the wrapper to the binary.
        body["vault_path"] = vault_path
    try:
        _, task_id = cfg.require_task_context()
        body["task_id"] = str(task_id)
    except Exception:
        # No task context available (e.g. board lead session without poll) — the backend
        # falls back to agent.current_task_id.
        pass

    from .errors import ClientError as _ClientError
    resp = None
    for i, path in enumerate(_REPORT_ENDPOINT_CHAIN):
        try:
            resp = client.request("POST", path, body=body)
            break
        except _ClientError as e:
            if "HTTP 404" in str(e) and i + 1 < len(_REPORT_ENDPOINT_CHAIN):
                continue
            raise
    _emit(resp)
    return 0


# Historical name — tests and older imports reference it directly.
_cmd_telegram = _cmd_report


def _add_report_args(p, *, verb="report"):
    """Arguments for `mc report` and the alias `mc telegram` — ONE builder,
    so that the two verbs never drift apart. `verb` only controls the
    examples in the help texts."""
    p.add_argument(
        "text",
        nargs="?",
        default=None,
        help=(
            "Report text (HTML allowed: <b>, <i>, <code>, <a>). "
            "Leave empty or '-' to read from stdin."
        ),
    )
    p.add_argument(
        "--photo",
        default=None,
        metavar="DELIVERABLE_ID",
        help=(
            "Optional: attach a screenshot deliverable as an image "
            "(text becomes the caption; Telegram has a 1024 character caption limit). "
            "The deliverable must be type=screenshot and have a resolvable file. "
            f"Example: mc {verb} \"Caption\" --photo <deliverable-uuid>"
        ),
    )
    p.add_argument(
        "--file",
        default=None,
        metavar="DELIVERABLE_ID",
        help=(
            "Optional: attach a file (PDF/Excel/PowerPoint/Word/ZIP/...) as a document "
            "— no compression, max 50 MB. text becomes the caption "
            "(Telegram has a 1024 character caption limit). The deliverable must have a "
            "file path (type != url, type != data). Mutually exclusive with --photo. "
            f"Example: mc {verb} \"Q1 report attached\" --file <deliverable-uuid>"
        ),
    )
    p.add_argument(
        "--vault-path",
        dest="vault_path",
        default=None,
        metavar="WRAPPER_PATH",
        help=(
            "Optional: attach a file via vault wrapper path (relative path "
            "from `mc vault-search`, e.g. 'wrappers/files/report.md') — for "
            "ad-hoc files WITHOUT a deliverable/task. Mutually exclusive with --photo/--file. "
            f"Example: mc {verb} \"File attached\" --vault-path wrappers/files/x.md"
        ),
    )


def _add_telegram_args(p):
    _add_report_args(p, verb="telegram")


def _cmd_memory(args, client, cfg):
    # Prefer new /me/memory/search endpoint; fall back to /memory/query if 404.
    try:
        resp = client.request(
            "GET", "/api/v1/agent/me/memory/search",
            query={"q": args.query, "limit": args.limit},
        )
    except Exception:
        resp = client.request(
            "POST", "/api/v1/agent/memory/query",
            body={"query": args.query, "limit": args.limit},
        )
    _emit(resp)
    return 0


def _add_memory_args(p):
    sub = p.add_subparsers(dest="action", required=True)
    p_search = sub.add_parser("search", help="Qdrant + Board-Memory Suche")
    p_search.add_argument("query")
    p_search.add_argument("--limit", type=int, default=10)


# ── Recovery (ADR-024) ────────────────────────────────────────────────────

def _cmd_recover(args, client, cfg):
    """Agent-initiated recovery — fetches the current task prompt + recovery
    context from the backend and prints the prompt to stdout. Generates a
    fresh dispatch_attempt_id, but mutates NO task status.

    Also writes /tmp/mc-context.env with TASK_ID/BOARD_ID/X_DISPATCH_ATTEMPT_ID
    so that subsequent `mc ack`/`mc done` calls send the correct header.

    Case distinction heal/reject (W5-E follow-up, 2026-09-11,
    mirror of _cmd_ack): recover writes the current attempt ID of the
    active card into the context file — a ZOMBIE run could thereby re-arm itself WITHOUT
    any other call. If I already hold THIS card
    with an own header (cfg.context_task_id == task['id']) and it
    was re-dispatched under me (attempt ID differs, e.g.
    poll_orphan_run), the new ID is NOT adopted — UsageError
    with both IDs. Different task (context_task_id != task['id']): my
    header says nothing about the card, updating is the cure.

    `mc park` is deliberately NOT adjusted here: there the rebind to
    the target attempt ID is semantically justified (lead tool that parks foreign
    cards — the lead WANTS to act on the target card).

    Use cases:
    - After a container/session restart: `mc recover` shows you where you were
    - If you are unsure which task is currently running
    """
    resp = client.request("GET", "/api/v1/agent/me/active-task-recovery")
    active = resp.get("active") if isinstance(resp, dict) else None
    if not active:
        print("No active task — you are free.", file=sys.stderr)
        return 0
    task = resp["task"]
    if (
        cfg.context_task_id
        and cfg.context_task_id == task.get("id")
        and cfg.dispatch_attempt_id
        and task.get("dispatch_attempt_id")
        and task.get("dispatch_attempt_id") != cfg.dispatch_attempt_id
    ):
        raise UsageError(
            f"Task {task.get('id')} was re-dispatched since you started "
            f"holding it: your attempt ID is {cfg.dispatch_attempt_id!r}, "
            f"currently it is {task.get('dispatch_attempt_id')!r}. Your run is "
            "stale — do not keep working on this card; start a "
            "fresh run or contact the operator (`mc blocked`)."
        )
    # Write the context file so that subsequent mc calls can set the
    # header. poll.sh normally writes this file at new_task —
    # for a manual `mc recover` outside poll.sh the CLI has to do it
    # itself. W5: via _write_context_file (MC_CONTEXT_ENV_PATH, 0600
    # on per-agent paths) instead of a hard-coded /tmp literal.
    ctx_path = _write_context_file(
        task_id=task["id"],
        board_id=task.get("board_id") or "",
        attempt_id=task.get("dispatch_attempt_id") or "",
    )
    # Prompt to stdout (the agent reads it) — no JSON wrapping
    print(f"# Recovery prompt for task {task['id']}")
    print(f"# Title: {task['title']}  |  Status: {task.get('status', '?')}")
    print(f"# dispatch_attempt_id: {task['dispatch_attempt_id']}")
    print(f"# Context file: {ctx_path} updated")
    # The prompt tells you WHAT to do, not what has already been discussed.
    # Exactly here — right after a restart — the agent needs the pointer
    # to the conversation history, otherwise it never learns the verb.
    print("# Read back the conversation: `mc thread` (read-only, acks nothing)")
    print()
    print(task["prompt"])
    return 0


def _add_recover_args(p):
    pass  # no args — GET only


# ── Self-Lookup ──────────────────────────────────────────────────────────

def _cmd_me(args, client, cfg):
    """Fetch your own agent info (id, role, scopes, current_task, cli_skills/plugins).

    Canonical way to orient yourself instead of GET /agent/agents/<id> (does not
    exist) or trying variations of /agent/me by typing. Any agent auth
    is enough, no special scope requirement.

    Usage:
      mc me

    Returns: JSON with id, name, role, is_board_lead, board_id, agent_runtime,
    scopes, cli_skills, cli_plugins, skill_filter, current_task, provision_status.
    """
    resp = client.request("GET", "/api/v1/agent/me")
    # NOT via _emit() — its dict-with-"id" short form would only print the
    # agent's own UUID here (the response dict has "id" like every resource).
    # `mc me` has always promised the full JSON output (tip above: `mc me |
    # jq -r .current_task.id`), and the omp bridge task_is_active() check
    # (docker/omp-bridge/bridge.py) parses current_task from exactly this output.
    if resp is not None:
        print(json.dumps(resp, indent=2, default=str))
    return 0


def _add_me_args(p):
    pass


# ── Discovery: projects / agents (one verb per question) ─────────────────
#
# Live finding 2026-11-22: asked "which projects exist?", a host agent listed
# folders on disk because the CLI had no verb for the board's projects; a
# container agent looking for colleagues probed three API paths by hand
# before it found comms/who. These verbs answer both questions in one call.

def _discovery_board_id(client: Client, cfg: Config, verb: str) -> str:
    """The caller's board: env/context first, else its own /me record."""
    if getattr(cfg, "board_id", None):
        return cfg.board_id
    me = client.request("GET", "/api/v1/agent/me")
    board_id = me.get("board_id") if isinstance(me, dict) else None
    if not board_id:
        raise UsageError(
            f"`mc {verb}` needs a board — BOARD_ID is not set and "
            "/api/v1/agent/me returns none."
        )
    return board_id


def _print_table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    for row in [headers] + rows:
        print("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())


def _project_where(p: dict) -> str:
    return p.get("github_repo_url") or p.get("workspace_path") or "-"


def _cmd_projects(args, client, cfg):
    """mc projects — the projects of the agent's board (not folders on disk)."""
    board_id = _discovery_board_id(client, cfg, "projects")
    resp = client.request("GET", f"/api/v1/agent/boards/{board_id}/projects") or []
    projects = resp if isinstance(resp, list) else resp.get("projects", [])
    if getattr(args, "json", False):
        print(json.dumps(projects, indent=2, default=str))
        return 0
    if not projects:
        print("No projects on this board.")
        return 0
    _print_table(
        ["ID", "NAME", "STATUS", "REPO/PATH"],
        [[str(p.get("id", ""))[:8], p.get("name") or "?", p.get("status") or "-", _project_where(p)]
         for p in projects],
    )
    print(f"\n{len(projects)} projects · details: mc project <id-or-name>")
    return 0


def _add_projects_args(p):
    p.add_argument("--json", action="store_true", help="Raw JSON list")


_UUID_FULL_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _resolve_project_id(needle: str, client: Client, cfg: Config) -> str:
    """UUID passes through; otherwise exact name, then unique name/id prefix."""
    if _UUID_FULL_RE.match(needle):
        return needle
    board_id = _discovery_board_id(client, cfg, "project")
    resp = client.request("GET", f"/api/v1/agent/boards/{board_id}/projects") or []
    projects = resp if isinstance(resp, list) else resp.get("projects", [])
    low = needle.strip().lower()
    if not low:
        raise UsageError("Project missing: `mc project <id-or-name>` — list: `mc projects`.")
    exact = [p for p in projects if (p.get("name") or "").lower() == low]
    matches = exact or [
        p for p in projects
        if (p.get("name") or "").lower().startswith(low) or str(p.get("id", "")).lower().startswith(low)
    ]
    if len(matches) == 1:
        return str(matches[0]["id"])
    names = ", ".join(sorted(p.get("name") or "?" for p in (matches or projects)))
    if not matches:
        raise UsageError(f"No project '{needle}' on this board. Available: {names or '(none)'}")
    raise UsageError(f"'{needle}' is ambiguous: {names} — take the ID from `mc projects`.")


def _cmd_project(args, client, cfg):
    """mc project <id-or-name> — one project with its phases and briefing."""
    project_id = _resolve_project_id(args.project, client, cfg)
    p = client.request("GET", f"/api/v1/agent/projects/{project_id}") or {}
    if getattr(args, "json", False):
        print(json.dumps(p, indent=2, default=str))
        return 0
    print(f"{p.get('name')}  ({p.get('status') or '-'})  id {p.get('id')}")
    for label, key in (("type", "project_type"), ("priority", "priority"),
                       ("progress", "progress_pct"), ("repo", "github_repo_url"),
                       ("path", "workspace_path")):
        val = p.get(key)
        if val not in (None, ""):
            print(f"  {label}: {val}{'%' if key == 'progress_pct' else ''}")
    if p.get("description"):
        print(f"\n{p['description']}")
    phases = p.get("phases") or []
    if phases:
        print("\nPhases:")
        for ph in phases:
            print(f"  {ph.get('order', '-')}. {ph.get('title')} · {ph.get('status')}")
    if p.get("briefing_doc"):
        print(f"\n--- briefing ---\n{p['briefing_doc']}")
    return 0


def _add_project_args(p):
    p.add_argument("project", help="Project id (full or first chars) or name — see `mc projects`")
    p.add_argument("--json", action="store_true", help="Raw JSON")


# comms/who sends `alive` as "yes" / "no" / "unknown" (comms_directory.Alive);
# a non-empty string is truthy, so it must be mapped, never tested as a bool.
_ALIVE_LABEL = {"yes": "alive", True: "alive", "no": "offline", False: "offline",
                "unknown": "unknown (warming up)", None: "unknown (warming up)"}


def _cmd_agents(args, client, cfg):
    """mc agents — the board's agents (name, role, lead) plus who is reachable.

    Presence comes from comms/who when the caller may read it (comms:talk);
    without it the roster still prints."""
    board_id = _discovery_board_id(client, cfg, "agents")
    resp = client.request("GET", f"/api/v1/agent/boards/{board_id}/agents") or []
    roster = resp if isinstance(resp, list) else resp.get("agents", [])
    who = None
    try:
        who = client.request("GET", "/api/v1/agent/comms/who")
    except CLIError:
        who = None
    if not isinstance(who, dict):
        who = None
    sessions = (who or {}).get("sessions") or []
    me = who.get("me") if who else None

    used: set[str] = set()
    merged = []
    for a in roster:
        name = a.get("name") or ""
        # Only agent principals: a guest terminal session's label is its
        # folder name and must never take over an agent row.
        row = next(
            (s for s in sessions
             if s.get("kind") == "agent"
             and s.get("address") not in used
             and (s.get("label") == name or s.get("address") == name.strip().lower())),
            None,
        )
        if row:
            used.add(row.get("address"))
        merged.append({
            **a,
            "address": row.get("address") if row else None,
            "harness": row.get("harness") if row else None,
            "alive": row.get("alive") if row else None,
            "listening": row.get("listening") if row else None,
        })
    others = [s for s in sessions if s.get("address") not in used]

    if getattr(args, "json", False):
        print(json.dumps({"agents": merged, "other_sessions": others,
                          "presence": who is not None}, indent=2, default=str))
        return 0

    def _state(r):
        if who is None:
            return "-"
        if r.get("alive") is None and r.get("address") is None:
            return "not reachable"
        state = _ALIVE_LABEL.get(r.get("alive"), "unknown (warming up)")
        if r.get("listening"):
            state += ", listening"
        return state

    rows = []
    for r in merged:
        addr = r.get("address") or "-"
        if me and r.get("address") == me:
            addr += " (you)"
        rows.append([r.get("name") or "?", r.get("role") or "-",
                     "yes" if r.get("is_board_lead") else "no", addr, _state(r)])
    _print_table(["NAME", "ROLE", "LEAD", "ADDRESS", "STATE"], rows)
    if who is None:
        print("\n(presence unavailable — this token may not read `mc who`)")
    elif others:
        print("\nOther reachable sessions (not on this board):")
        for s in others:
            line = f"  {s.get('address')} · {s.get('kind')} · {s.get('harness') or '-'}"
            if s.get("address") == me:
                line += " · (you)"
            print(line)
    if who is not None:
        print('\nTalk to one: mc send <address> "…"')
    return 0


def _add_agents_args(p):
    p.add_argument("--json", action="store_true", help="Raw JSON (roster merged with presence)")


# ── Extensions: ask for a capability (extensions concept, PR 1) ──────────
#
# `mc ext request` files an install request that waits for the operator in
# the inbox — it never installs anything itself. Skills only (plain text):
# MC reads the files of both sources and refuses anything executable; a
# GitHub skill is pinned to a commit. Feedback: a comment on the task when
# one is in context, and always via `mc ext status`. The chat id (--chat, or
# the further Claude chat the CLI runs in) is stored on the request for a
# later chat card; no line is written into the chat yet.

_EXT_BASE = "/api/v1/agent/install-requests"
_UUID_TEXT = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)


def _ext_chat_id(explicit: str | None) -> str | None:
    """The requester's chat: --chat, else the chat of a further Claude Code
    chat (CLAUDE_CONFIG_DIR=<config>/chats/<id>/). Stored on the request."""
    if explicit:
        return explicit
    cfg_dir = (os.environ.get("CLAUDE_CONFIG_DIR") or "").rstrip("/")
    parent, _, last = cfg_dir.rpartition("/")
    if parent.endswith("/chats") and _UUID_TEXT.match(last):
        return last
    return None


def _ext_target_id(name_or_id: str | None, client: Client) -> str:
    """Own id without --for; a UUID as given; else a name on the own board."""
    if name_or_id and _UUID_TEXT.match(name_or_id):
        return name_or_id
    me = client.request("GET", "/api/v1/agent/me") or {}
    if not name_or_id:
        if not me.get("id"):
            raise UsageError("could not read your own agent id (GET /agent/me)")
        return me["id"]
    board_id = me.get("board_id")
    if not board_id:
        raise UsageError("--for needs a board; use the agent's UUID instead")
    resp = client.request("GET", f"/api/v1/agent/boards/{board_id}/agents")
    agents = resp if isinstance(resp, list) else (resp or {}).get("agents", [])
    matches = [a for a in agents if (a.get("name") or "").lower() == name_or_id.lower()]
    if len(matches) != 1:
        names = ", ".join(sorted(a.get("name", "") for a in agents)) or "(none)"
        raise UsageError(
            f"agent '{name_or_id}' not found exactly once on your board. Agents: {names}"
        )
    return matches[0]["id"]


def _ext_line(r: dict) -> str:
    line = f"{r.get('approval_id')} · {r.get('status')} · {r.get('action_type')} '{r.get('name')}'"
    if r.get("commit"):
        line += f" @ {str(r['commit'])[:12]}"
    if r.get("target_agent_name"):
        line += f" · for {r['target_agent_name']}"
    if r.get("failure_reason"):
        line += f" · failed: {r['failure_reason']}"
    return line


def _cmd_ext(args, client, cfg):
    """mc ext — ask the operator for a capability (skills only).

      mc ext search <words>                         # local skills library
      mc ext request <name> --source <src> --reason "..." [--ref <sha|tag>] [--for <agent>] [--chat <id>]
      mc ext status [<request-id>] [--json]

    Sources: `~/.mc/skills/<name>` (library) or `github:<owner>/<repo>`
    from an allowed owner (`mc ext search` lists them).
    """
    action = getattr(args, "action", None)
    if action == "search":
        query = " ".join(args.query).strip()
        resp = client.request("GET", f"{_EXT_BASE}/search", query={"q": query}) or {}
        if getattr(args, "json", False):
            print(json.dumps(resp, indent=2, default=str))
            return 0
        found = resp.get("library") or []
        if found:
            print("In the skills library:")
            for s in found:
                desc = f" — {s['description']}" if s.get("description") else ""
                if s.get("text_only") is False:
                    print(f"  {s.get('name')}{desc}\n    cannot be requested: {s.get('refused_reason')}")
                else:
                    print(f"  {s.get('name')}{desc}\n    request with: --source {s.get('source')}")
        else:
            print(f"Nothing in the skills library matches '{query}'.")
        allowed = resp.get("allowed_sources") or []
        if allowed:
            print("Allowed sources (regex): " + "  ".join(allowed))
        return 0

    if action == "request":
        target = _ext_target_id(args.target, client)
        body = {
            "type": "skill",
            "operation": "install",
            "name": args.name,
            "source": args.source,
            "target_agent_id": target,
            "reason": args.reason,
        }
        if args.ref:
            body["ref"] = args.ref
        chat_id = _ext_chat_id(args.chat)
        if chat_id:
            body["chat_id"] = chat_id
        task_id = args.task or getattr(cfg, "task_id", None)
        if task_id:
            body["task_id"] = task_id
        resp = _require_result(client.request("POST", _EXT_BASE, body=body), verb="ext request")
        rid = resp.get("approval_id")
        if resp.get("existing"):
            print(f"Request {rid} is already waiting for the operator ({resp.get('status')}).")
        else:
            print(f"Request {rid} filed — it waits for the operator's approval.")
        print(f"Check it with: mc ext status {rid}")
        if not task_id:
            print("(no task given: the result shows up in `mc ext status`)")
        return 0

    # status (default)
    rid = getattr(args, "request_id", None)
    path = f"{_EXT_BASE}/{rid}" if rid else _EXT_BASE
    resp = client.request("GET", path) or {}
    if getattr(args, "json", False):
        print(json.dumps(resp, indent=2, default=str))
        return 0
    rows = [resp] if rid else (resp.get("requests") or [])
    if not rows:
        print("No install requests.")
        return 0
    for r in rows:
        print(_ext_line(r))
    return 0


def _add_ext_args(p):
    sub = p.add_subparsers(dest="action", required=False)
    p_req = sub.add_parser("request", help="Ask the operator for a skill (waits for approval)")
    p_req.add_argument("name", help="Skill name (folder name in the skills library)")
    p_req.add_argument("--source", required=True,
                       help="~/.mc/skills/<name> or github:<owner>/<repo>")
    p_req.add_argument("--reason", required=True,
                       help="Why you need it — the operator reads this")
    p_req.add_argument("--ref", default=None, help="Version: commit SHA or tag (pinned to a commit)")
    p_req.add_argument("--for", dest="target", default=None,
                       help="Target agent (name on your board or UUID); default: yourself")
    p_req.add_argument("--chat", default=None,
                       help="Your chat id, stored on the request (default: the further chat you run in)")
    p_req.add_argument("--task", default=None,
                       help="Task that gets the feedback comment (default: your current task)")
    p_search = sub.add_parser("search", help="Search the skills library by name/description")
    p_search.add_argument("query", nargs="+", help="Words that must all match")
    p_search.add_argument("--json", action="store_true", help="Print the raw answer")
    p_status = sub.add_parser("status", help="Your install requests, or one of them")
    p_status.add_argument("request_id", nargs="?", default=None, help="Request id")
    p_status.add_argument("--json", action="store_true", help="Print the raw answer")


# ── Plugin Management (Board Lead) ───────────────────────────────────────

def _resolve_target_agent_id(name_or_id: str, client: Client, cfg: Config) -> str:
    """Accepts a UUID or agent name (case-insensitive), returns the UUID as str.

    Searches the current board (from cfg). Raises UsageError if nothing or
    several match.
    """
    import re
    _UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
    if _UUID_RE.match(name_or_id):
        return name_or_id

    board_id, _ = cfg.require_task_context()
    resp = client.request("GET", f"/api/v1/agent/boards/{board_id}/agents")
    agents = resp if isinstance(resp, list) else resp.get("agents", [])
    needle = name_or_id.lower()
    matches = [a for a in agents if (a.get("name") or "").lower() == needle]
    if not matches:
        available = sorted(a.get("name", "") for a in agents)
        raise UsageError(
            f"Agent '{name_or_id}' not found on the board. "
            f"Available: {', '.join(available) or '(none)'}"
        )
    if len(matches) > 1:
        raise UsageError(
            f"Several agents named '{name_or_id}' — use the UUID instead."
        )
    return matches[0]["id"]


def _cmd_plugin_list(args, client, cfg):
    """List all plugins installed in the shared cache (what you can assign).

    Usage:
      mc plugin-list

    Board leads only (agents:manage + is_board_lead=true).
    """
    resp = client.request("GET", "/api/v1/agent/plugins")
    _emit(resp)
    return 0


def _add_plugin_list_args(p):
    pass


def _cmd_plugin_show(args, client, cfg):
    """Show the current plugin allowlist of a worker agent.

    Usage:
      mc plugin-show <agent-name-or-uuid>

    Return: agent_id, agent_name, cli_plugins (null/[]/list).
    """
    target_id = _resolve_target_agent_id(args.agent, client, cfg)
    resp = client.request("GET", f"/api/v1/agent/agents/{target_id}/plugins")
    _emit(resp)
    return 0


def _add_plugin_show_args(p):
    p.add_argument("agent", help="Agent name (e.g. 'researcher') or UUID")


def _cmd_plugin_assign(args, client, cfg):
    """Set a worker's plugin allowlist (replace, not merge).

    Usage:
      mc plugin-assign <agent> [<plugin-key> ...]
      mc plugin-assign <agent> --all              # null = all installed
      mc plugin-assign <agent> --none             # [] = none
      mc plugin-assign <agent> plugin1 plugin2 --restart

    This replaces the whole allowlist. If you want to ADD one plugin:
    first `mc plugin-show <agent>` → copy cli_plugins → append the new key
    → `mc plugin-assign ...`.

    --restart (optional): restart the worker session so the plugins are
    active immediately. WARNING: the running task context is lost.
    """
    target_id = _resolve_target_agent_id(args.agent, client, cfg)

    if args.all_plugins and args.no_plugins:
        raise UsageError("--all and --none are mutually exclusive")
    if args.all_plugins:
        plugins: list[str] | None = None
    elif args.no_plugins:
        plugins = []
    elif args.plugins:
        plugins = list(args.plugins)
    else:
        raise UsageError(
            "Specify plugin keys, or --all (all installed) / --none (none)."
        )

    body = {"cli_plugins": plugins, "restart_worker": args.restart}
    resp = client.request("PATCH", f"/api/v1/agent/agents/{target_id}/plugins", body=body)
    _emit(resp)
    return 0


def _add_plugin_assign_args(p):
    p.add_argument("agent", help="Agent name (e.g. 'researcher') or UUID")
    p.add_argument(
        "plugins",
        nargs="*",
        help="Plugin keys (e.g. superpowers@claude-plugins-official) — explicit allowlist",
    )
    p.add_argument(
        "--all",
        dest="all_plugins",
        action="store_true",
        help="cli_plugins=null → the worker gets all installed plugins",
    )
    p.add_argument(
        "--none",
        dest="no_plugins",
        action="store_true",
        help="cli_plugins=[] → the worker gets no plugins",
    )
    p.add_argument(
        "--restart",
        action="store_true",
        help="Restart the worker session after assignment (plugins active immediately — task context lost)",
    )


def _cmd_plugin_unassign(args, client, cfg):
    """Remove one plugin from a worker's allowlist (preserving).

    Usage:
      mc plugin-unassign <agent> <plugin-key> [--restart]

    Internally: GET current cli_plugins → filter → PATCH. If cli_plugins
    is currently `null` (= all), the desired plugin is removed by
    setting an explicit list of ALL other plugins.
    """
    target_id = _resolve_target_agent_id(args.agent, client, cfg)

    current = client.request("GET", f"/api/v1/agent/agents/{target_id}/plugins")
    cli_plugins = current.get("cli_plugins")

    if cli_plugins is None:
        # Worker has "all installed" — expand to explicit list minus target
        all_installed = client.request("GET", "/api/v1/agent/plugins")
        keys = [p["key"] for p in all_installed.get("plugins", [])]
        new_list = [k for k in keys if k != args.plugin]
    elif cli_plugins == []:
        # Had none anyway, nothing to do
        print(f"Agent {current.get('agent_name')} already has no plugins — no-op")
        return 0
    else:
        if args.plugin not in cli_plugins:
            print(f"Plugin '{args.plugin}' not in current list — no-op")
            return 0
        new_list = [p for p in cli_plugins if p != args.plugin]

    body = {"cli_plugins": new_list, "restart_worker": args.restart}
    resp = client.request("PATCH", f"/api/v1/agent/agents/{target_id}/plugins", body=body)
    _emit(resp)
    return 0


def _add_plugin_unassign_args(p):
    p.add_argument("agent", help="Agent name or UUID")
    p.add_argument("plugin", help="Plugin key to be removed")
    p.add_argument(
        "--restart",
        action="store_true",
        help="Restart the worker session after removal",
    )


def _cmd_worker_restart(args, client, cfg):
    """Manually restart a worker's session (claude in tmux window 0).

    Usage:
      mc worker-restart <agent-name-or-uuid>

    Useful when: plugins were assigned without --restart, the worker is stuck
    in an old state, a settings file changed. The container stays up, poll.sh
    keeps running, only the claude session is killed + restarted.

    WARNING: the running task context is lost. Check beforehand that the
    agent is idle.
    """
    target_id = _resolve_target_agent_id(args.agent, client, cfg)
    resp = client.request("POST", f"/api/v1/agent/agents/{target_id}/worker/restart")
    _emit(resp)
    return 0


def _add_worker_restart_args(p):
    p.add_argument("agent", help="Agent name (e.g. 'researcher') or UUID")


# ── mc remember ──────────────────────────────────────────────────────────

def _cmd_remember(args, client, cfg):
    """mc remember — Quick vault note shortcut.

    Thin wrapper around vault-write with sensible defaults:
    - Title auto-generated from text (first 60 chars)
    - Type defaults to 'lesson'
    - Idempotency key auto-generated from content hash
    - Task ID auto-read from $TASK_ID env var
    """
    import hashlib
    import os

    text = args.text.strip() if args.text else ""
    if not text and not args.content:
        print("Error: text must not be empty.", file=sys.stderr)
        return 2

    if args.content:
        title = text
        content = args.content
    else:
        title = text[:60] + "..." if len(text) > 60 else text
        content = text

    idem_key = "remember-" + hashlib.sha256(content.encode()).hexdigest()[:16]

    task_id = args.task_id or os.environ.get("TASK_ID")

    body: dict = {
        "title": title,
        "content": content,
        "type": args.type,
        "idempotency_key": idem_key,
    }
    if args.tags:
        body["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]
    if task_id:
        body["task_id"] = task_id
    if args.related:
        body["related_notes"] = [r.strip() for r in args.related.split(",") if r.strip()]

    resp = client.request("POST", "/api/v1/agent/vault/note", body=body)
    target = resp.get("expected_target", "")
    if resp.get("ok"):
        print(f"Saved: {target}")
        return 0
    else:
        _emit(resp)
        return 1


def _add_remember_args(p):
    p.add_argument("text", help="What you want to remember (becomes title + content if no --content)")
    p.add_argument("--content", default=None, help="Separate body (text then becomes the title)")
    p.add_argument("--type", default="lesson", help="lesson | knowledge | reference (default: lesson)")
    p.add_argument("--tags", default=None, help="Comma-separated tags (e.g. 'docker,scopes')")
    p.add_argument("--related", default=None, help="Comma-separated [[wikilinks]]")
    p.add_argument("--task-id", dest="task_id", default=None, help="Task UUID (default: $TASK_ID)")


# ── mc file-answer ──────────────────────────────────────────────────────

def _cmd_file_answer(args, client, cfg):
    """mc file-answer — Save a query-answer pair as a vault knowledge note."""
    import sys

    query = (args.query or "").strip()
    answer = (args.answer or "").strip()
    if not query:
        print("Error: question must not be empty.", file=sys.stderr)
        return 2
    if not answer:
        print("Error: answer must not be empty.", file=sys.stderr)
        return 2

    body: dict = {
        "query": query,
        "answer": answer,
        "type": args.type,
    }
    if args.sources:
        body["source_note_ids"] = [s.strip() for s in args.sources.split(",") if s.strip()]
    if args.tags:
        body["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]

    resp = client.request("POST", "/api/v1/agent/vault/file-answer", body=body)
    target = resp.get("expected_target", "")
    if resp.get("ok"):
        print(f"Saved: {target}")
    else:
        _emit(resp)
    return 0


def _add_file_answer_args(p):
    p.add_argument("query", help="The question that was researched")
    p.add_argument("--answer", required=True, help="The answer / research result")
    p.add_argument("--sources", default=None, help="Comma-separated UUIDs of the source notes")
    p.add_argument("--type", default="knowledge", help="knowledge | lesson | note (default: knowledge)")
    p.add_argument("--tags", default=None, help="Comma-separated tags")


# ── mc docs (local — no network, no client call) ──────────────────────────

def _docs_dir():
    """Directory L2 reference docs are read from.

    Resolution order:
      1. MC_DOCS_DIR — explicit override (tests, or a manual `mc docs` call
         pointed at a specific tree).
      2. $CLAUDE_CONFIG_DIR/docs — host agents (Boss/Hermes/Jarvis, ADR host-
         runtime) run with CLAUDE_CONFIG_DIR=<agent_dir>/claude-config and
         HOME=the operator's real home, NOT the agent's — docker_agent_sync.
         write_reference_docs() writes into exactly this directory
         (config_dir/docs), so this is where a host agent's own docs live.
      3. ~/.claude/docs — docker cli-bridge agents don't set CLAUDE_CONFIG_DIR
         and HOME is their real container home, where write_reference_docs()
         wrote the same docs/ tree.
    Falls through to the next candidate if a directory doesn't exist (e.g.
    CLAUDE_CONFIG_DIR is set but the agent hasn't been synced yet) instead of
    a permanent dead end.
    """
    import os
    from pathlib import Path

    override = os.environ.get("MC_DOCS_DIR")
    if override:
        return Path(override)

    claude_config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if claude_config_dir:
        candidate = Path(claude_config_dir) / "docs"
        if candidate.is_dir():
            return candidate

    return Path.home() / ".claude" / "docs"


_VALID_TOPIC_RE = re.compile(r"^[a-z][a-z0-9-]*$")


def _cmd_docs(args, client, cfg):
    """mc docs [topic] — read a local L2 reference doc. No network call.

    Without an argument: prints docs/INDEX.md (or, if that's missing, a list
    of the .md files found in the docs dir). With a topic: prints
    docs/<topic>.md to stdout. Purely local file reads — `client`/`cfg` are
    unused, matching the "local verb" contract (no mc-context.env / token
    needed to read reference docs).
    """
    import sys

    docs_dir = _docs_dir()
    topic = getattr(args, "topic", None)

    if topic and not _VALID_TOPIC_RE.match(topic):
        # Reject before touching the filesystem — a topic like "../../etc/passwd"
        # or an absolute path must never be joined into docs_dir (path
        # traversal). Only lowercase-alnum-hyphen slugs are legitimate topics.
        available = sorted(p.stem for p in docs_dir.glob("*.md")) if docs_dir.is_dir() else []
        print(f"mc docs: invalid topic '{topic}' — only [a-z][a-z0-9-]* allowed.", file=sys.stderr)
        if available:
            print(f"Available topics: {', '.join(available)}", file=sys.stderr)
        return 1

    if not topic:
        index_path = docs_dir / "INDEX.md"
        if index_path.is_file():
            print(index_path.read_text(encoding="utf-8"))
            return 0
        topics = sorted(p.stem for p in docs_dir.glob("*.md")) if docs_dir.is_dir() else []
        if not topics:
            print(f"No reference docs found under {docs_dir}.", file=sys.stderr)
            return 1
        print("Available topics:")
        for t in topics:
            print(f"  mc docs {t}")
        return 0

    doc_path = docs_dir / f"{topic}.md"
    if not doc_path.is_file():
        available = sorted(p.stem for p in docs_dir.glob("*.md")) if docs_dir.is_dir() else []
        print(f"mc docs: topic '{topic}' not found under {docs_dir}.", file=sys.stderr)
        if available:
            print(f"Available topics: {', '.join(available)}", file=sys.stderr)
        else:
            print("No reference docs found — not synced yet?", file=sys.stderr)
        return 1

    print(doc_path.read_text(encoding="utf-8"))
    return 0


def _add_docs_args(p):
    p.add_argument("topic", nargs="?", default=None, help="Topic slug (e.g. 'telegram'). Without an argument: INDEX/topic list.")


# ── C2: Board Lead queue control (hold / release / reassign) ──────────────
#
# Unlike ack/done/blocked/etc., these always target ANOTHER card in the
# lead's own queue — never "the task I'm currently dispatched on". So the
# task-id positional is REQUIRED here (see _add_required_task_id), not the
# `nargs="?"` pattern used for status commands. board_id still comes from
# the lead's own env context (BOARD_ID / /tmp/mc-context.env) — a lead only
# controls its own board's queue.


def _add_required_task_id(p, help_suffix: str = ""):
    p.add_argument(
        "task_id",
        help=f"Task UUID of the card in the own queue{help_suffix}",
    )


def _cmd_hold(args, client, cfg):
    board_id, task_id = cfg.require_task_context()
    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/hold",
        body={"reason": args.reason},
    )
    _emit(resp)
    return 0


def _add_hold_args(p):
    _add_required_task_id(p, " (not yet dispatched, status=inbox)")
    p.add_argument("--reason", required=True, help="Why is the card being held?")


def _cmd_release(args, client, cfg):
    board_id, task_id = cfg.require_task_context()
    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/release",
    )
    _emit(resp)
    return 0


def _add_release_args(p):
    _add_required_task_id(p, " (previously held with mc hold)")


def _cmd_reassign(args, client, cfg):
    board_id, task_id = cfg.require_task_context()
    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/reassign",
        body={"to": args.to},
    )
    _emit(resp)
    return 0


def _add_reassign_args(p):
    _add_required_task_id(p)
    p.add_argument(
        "--to",
        required=True,
        help="Target agent (name or UUID) — e.g. --to researcher",
    )


# ── install (a chat's place, ADR-121 §8) ──────────────────────────────────

_INSTALL_PATH = "/api/v1/chat-record/agent/me/place/install"
_INSTALL_WAIT_S = 900  # longer than the install limit (600 s) and its kill
_INSTALL_POLL_S = 3.0
_INSTALL_SAY = {
    "bad_name": "not a Debian package name (letters, digits, + . - and an optional =version)",
    "too_many": "at most 20 packages at a time",
    "none": "name at least one package",
    "install_running": "another install is running in this place; wait for it",
    "place_not_on": "this place is not on",
    "places_off": "places are switched off",
    "host_disk_low": "the disk is almost full; nothing can be installed now",
    "docker_disk_low": "the disk is almost full; nothing can be installed now",
    "layer_over_limit": "this place holds as many programs as it may; ask the operator to renew it",
    "disk_unknown": "the free disk space cannot be read; try again later",
    "status_unreachable": "the result could not be kept; try again later",
}


def _add_install_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("packages", nargs="+", metavar="PACKAGE",
                   help="Debian package names, optionally NAME=VERSION (at most 20)")


def _install_refusal(err: CLIError) -> str:
    text = str(err)
    for code, say in _INSTALL_SAY.items():
        if f'"{code}"' in text:
            return say
    return text


def _cmd_install(args, client: Client, cfg: Config,
                 sleep=time.sleep, clock=time.monotonic) -> int:
    """Install Debian packages in this chat's place. MC runs apt as root for
    you; this waits for the end and prints apt's last lines. The install goes
    on if this command is interrupted; run `mc install` again later to see it
    refused while it runs."""
    try:
        client.request("POST", _INSTALL_PATH, body={"packages": args.packages})
    except CLIError as err:
        raise UsageError(f"refused: {_install_refusal(err)}") from None
    print(f"installing {' '.join(args.packages)} …", file=sys.stderr, flush=True)
    deadline = clock() + _INSTALL_WAIT_S
    status: dict = {}
    while clock() < deadline:
        sleep(_INSTALL_POLL_S)
        try:
            status = client.request("GET", _INSTALL_PATH) or {}
        except ServerError:
            continue  # the backend may be restarting; the install is not ours to lose
        if status.get("state") != "running":
            break
    state = status.get("state")
    if status.get("output"):
        print(status["output"].rstrip())
    seconds = status.get("seconds")
    took = f" after {seconds} s" if seconds is not None else ""
    if state == "done":
        print(f"installed: {' '.join(status.get('packages') or args.packages)}{took}")
        return 0
    if state == "time_limit":
        raise CLIError(f"ended at the time limit{took}")
    if state == "ended":
        raise CLIError(f"ended: {status.get('reason') or 'unknown'}{took}")
    if state == "running":
        raise CLIError("still running; ask again with `mc install` later")
    raise CLIError(f"failed ({status.get('reason') or state}){took}; apt's last lines are above")


# ── Registry ──────────────────────────────────────────────────────────────

_STATUS_ENDPOINT = ("PATCH /boards/{board_id}/tasks/{task_id}",)

REGISTRY: dict[str, CommandSpec] = {
    "ack": CommandSpec(
        name="ack",
        help="Confirm dispatch (status → in_progress)",
        endpoints=_STATUS_ENDPOINT + ("GET /boards/{board_id}/tasks/{task_id}/detail",),
        scope="tasks:write",
        handler=_cmd_ack,
        add_args=_add_optional_task_id,
    ),
    "done": CommandSpec(
        name="done",
        help="Finish task (status → done). --force closes open checklist items automatically.",
        endpoints=_STATUS_ENDPOINT,
        scope="tasks:write",
        handler=_cmd_done,
        add_args=_add_done_args,
    ),
    "patch": CommandSpec(
        name="patch",
        help="Set status — mc patch --status done|review|in_progress|blocked|failed",
        endpoints=_STATUS_ENDPOINT,
        scope="tasks:write",
        handler=_cmd_patch,
        add_args=_add_patch_args,
    ),
    "task-get": CommandSpec(
        name="task-get",
        help="Fetch the current task status and details",
        endpoints=("GET /boards/{board_id}/tasks/{task_id}/detail",),
        scope="tasks:read",
        handler=_cmd_task_get,
        add_args=_add_optional_task_id,
    ),
    "vault-search": CommandSpec(
        name="vault-search",
        help="FTS5 search over the vault (notes + deliverable wrappers + PDF text)",
        endpoints=("GET /agent/vault/search",),
        scope="vault:read",
        handler=_cmd_vault_search,
        add_args=_add_vault_search_args,
    ),
    "vault-related": CommandSpec(
        name="vault-related",
        help="All notes + wrappers + lessons with the same task_id (phase E task bracket)",
        endpoints=("GET /agent/vault/related/{task_id}",),
        scope="vault:read",
        handler=_cmd_vault_related,
        add_args=_add_vault_related_args,
    ),
    "vault-write": CommandSpec(
        name="vault-write",
        help="Write a vault note via the inbox API (for cross-agent shared paths)",
        endpoints=("POST /agent/vault/note",),
        scope="vault:write",
        handler=_cmd_vault_write,
        add_args=_add_vault_write_args,
    ),
    "review": CommandSpec(
        name="review",
        help="Hand a task over to review (status → review). Registry-repo card: also pass --pr N",
        endpoints=_STATUS_ENDPOINT,
        scope="tasks:write",
        handler=_cmd_review,
        add_args=_add_review_args,
    ),
    "approve": CommandSpec(
        name="approve",
        help="Approve a review (decision=approve). Optional --feedback as a note.",
        endpoints=("POST /boards/{board_id}/tasks/{task_id}/review",),
        scope="tasks:write",
        handler=_cmd_approve,
        add_args=_add_approve_args,
    ),
    "reject": CommandSpec(
        name="reject",
        help="Request changes (decision=request_changes). --feedback is required.",
        endpoints=("POST /boards/{board_id}/tasks/{task_id}/review",),
        scope="tasks:write",
        handler=_cmd_reject,
        add_args=_add_reject_args,
    ),
    "review-note": CommandSpec(
        name="review-note",
        help=(
            "Record a late review on an already closed card "
            "(comment + review_decision, NO status change)."
        ),
        endpoints=("POST /boards/{board_id}/tasks/{task_id}/review-note",),
        scope="tasks:write",
        handler=_cmd_review_note,
        add_args=_add_review_note_args,
    ),
    "finish": CommandSpec(
        name="finish",
        help="Post reflection + set status (atomic) — avoids the 'mandatory reflection missing' 400",
        endpoints=(
            "POST /boards/{board_id}/tasks/{task_id}/comments",
            "PATCH /boards/{board_id}/tasks/{task_id}",
        ),
        scope="tasks:write",
        handler=_cmd_finish,
        add_args=_add_finish_args,
    ),
    "hold": CommandSpec(
        name="hold",
        help="C2: own queue — hold a card that has not been dispatched yet (board lead)",
        endpoints=("POST /boards/{board_id}/tasks/{task_id}/hold",),
        scope="tasks:manage",
        handler=_cmd_hold,
        add_args=_add_hold_args,
    ),
    "release": CommandSpec(
        name="release",
        help="C2: own queue — release a previously held card again (board lead)",
        endpoints=("POST /boards/{board_id}/tasks/{task_id}/release",),
        scope="tasks:manage",
        handler=_cmd_release,
        add_args=_add_release_args,
    ),
    "reassign": CommandSpec(
        name="reassign",
        help="C2: own queue — reassign a card to another agent (board lead)",
        endpoints=("POST /boards/{board_id}/tasks/{task_id}/reassign",),
        scope="tasks:manage",
        handler=_cmd_reassign,
        add_args=_add_reassign_args,
    ),
    "blocked": CommandSpec(
        name="blocked",
        help="Block a task with a question/description",
        endpoints=_STATUS_ENDPOINT,
        scope="tasks:write",
        handler=_cmd_blocked,
        add_args=_add_blocked_args,
    ),
    "park": CommandSpec(
        name="park",
        help="Park a task (inbox) instead of blocking — lead tool for reordering",
        endpoints=(
            "GET /boards/{board_id}/tasks/{task_id}/detail",
            "PATCH /boards/{board_id}/tasks/{task_id}",
            "POST /boards/{board_id}/tasks/{task_id}/comments",
        ),
        scope="tasks:write",
        handler=_cmd_park,
        add_args=_add_park_args,
    ),
    "failed": CommandSpec(
        name="failed",
        help="Mark a task as failed",
        endpoints=(
            "PATCH /boards/{board_id}/tasks/{task_id}",
            "POST /boards/{board_id}/tasks/{task_id}/comments",
        ),
        scope="tasks:write",
        handler=_cmd_failed,
        add_args=_add_failed_args,
    ),
    "comment": CommandSpec(
        name="comment",
        help="Post a comment (progress/blocker/feedback/resolution[terminal]/...). "
             "--task-id for foreign cards without an active task (board lead, scope tasks:manage). "
             "From the chat: `message` with --task-id only needs tasks:write; stored as a "
             "chat reply, not activity of the run.",
        endpoints=(
            "POST /boards/{board_id}/tasks/{task_id}/comments",
            "POST /tasks/{task_id}/comments",
        ),
        scope="tasks:write",  # --task-id additionally needs tasks:manage (checked by the backend); exception: message from a chat session (X-MC-Session-Role=chat) is enough tasks:write
        handler=_cmd_comment,
        add_args=_add_comment_args,
    ),
    "checklist": CommandSpec(
        name="checklist",
        help="Manage the checklist (add/done/list)",
        endpoints=(
            "POST /boards/{board_id}/tasks/{task_id}/checklist",
            "PATCH /boards/{board_id}/tasks/{task_id}/checklist/{item_id}",
            "GET /boards/{board_id}/tasks/{task_id}/checklist",
        ),
        scope="tasks:write",
        handler=_cmd_checklist,
        add_args=_add_checklist_args,
    ),
    "question": CommandSpec(
        name="question",
        help="Ask the operator a clarifying question",
        endpoints=("POST /boards/{board_id}/clarification",),
        scope="tasks:help",  # backend require_scope(Scope.TASKS_HELP) — Aligned with agent_scoped.py:2179
        handler=_cmd_question,
        add_args=_add_question_args,
    ),
    "ask": CommandSpec(
        name="ask",
        help="Ask a question — non-blocking (keep working) or --blocking (status -> waiting)",
        endpoints=("POST /tasks/current/ask",),
        scope="chat:write",  # backend require_scope(Scope.CHAT_WRITE)
        handler=_cmd_ask,
        add_args=_add_ask_args,
    ),
    "group-doc": CommandSpec(
        name="group-doc",
        help="Write your own group's result document (lead only)",
        endpoints=("PUT /groups/{group_id}/document",),
        scope="chat:write",  # backend require_scope(Scope.CHAT_WRITE) + lead check
        handler=_cmd_group_doc,
        add_args=_add_group_doc_args,
    ),
    "msg": CommandSpec(
        name="msg",
        help="Post a message (message/status/decision) into a thread — no questions (see `mc ask`)",
        endpoints=(
            "POST /tasks/current/messages",
            "POST /threads/{thread_id}/messages",
        ),
        scope="chat:write",  # backend require_scope(Scope.CHAT_WRITE)
        handler=_cmd_msg,
        add_args=_add_msg_args,
    ),
    "inbox": CommandSpec(
        name="inbox",
        help="Fetch new thread messages + ack per thread (nudge+pull, on a 📬 wake-up call)",
        endpoints=("GET /me/inbox", "POST /me/inbox/ack", "GET /comms/inbox", "POST /comms/inbox/ack"),
        # Verified 2026-07-28 (Card-verb-scope contract, PR card-verbs-by-scope):
        # routers/agents.py "/agent/me/inbox" and "/agent/me/inbox/ack" both
        # hang only on Depends(require_agent) — no require_scope. Was
        # mislabeled "chat:write" (an approximation of what inbox is *for*,
        # not what the endpoint checks); corrected so CARD.md's scope filter
        # (agent_doc_constants.CANONICAL_VERB_SCOPES) can trust this field.
        scope="",
        handler=_cmd_inbox,
        add_args=lambda p: p.add_argument(
            "--peek", action="store_true",
            help="Terminal session only: show without acking",
        ),
    ),
    "thread": CommandSpec(
        name="thread",
        help="Read back your own task thread (read-only, does NOT ack — that is what `mc inbox` is for)",
        endpoints=("GET /me/thread",),
        scope="tasks:read",  # backend require_scope(Scope.TASKS_READ)
        handler=_cmd_thread,
        add_args=_add_thread_args,
    ),
    "ext": CommandSpec(
        name="ext",
        help="Ask the operator for a skill: `mc ext search|request|status` (never installs itself)",
        endpoints=(
            "POST /install-requests",
            "GET /install-requests",
            "GET /install-requests/search",
            "GET /install-requests/{approval_id}",
        ),
        scope="",  # require_agent only (routers/install_requests.py)
        handler=_cmd_ext,
        add_args=_add_ext_args,
    ),
    "box": CommandSpec(
        name="box",
        help="Box facts (read-only): `mc box status [slug]` — engine, model, running requests, switch lock",
        endpoints=("GET /boxes/status",),
        scope="tasks:read",  # backend require_scope(Scope.TASKS_READ) — ADR-100
        handler=_cmd_box,
        add_args=_add_box_args,
    ),
    "search": CommandSpec(
        name="search",
        help="Web search through MC: `mc search <words> [--lang de] [--n 8]` — title, url, snippet",
        endpoints=("GET /search",),
        scope="web:search",  # routers/search.py: an agent token needs web:search (ADR-110)
        handler=_cmd_search,
        add_args=_add_search_args,
    ),
    "hello": CommandSpec(
        name="hello",
        help="Terminal session: enroll with a guest card (ADR-100) — writes its own session token",
        endpoints=("POST /comms/hello",),
        scope="",  # guest-card token, not an agent scope
        handler=_cmd_hello,
        add_args=_add_hello_args,
    ),
    "bye": CommandSpec(
        name="bye",
        help="Terminal session: end the own session token (ADR-100)",
        endpoints=("POST /comms/bye",),
        scope="comms:talk",
        handler=_cmd_bye,
    ),
    "who": CommandSpec(
        name="who",
        help="Who is reachable across harnesses — alive and listening, kept apart (ADR-100)",
        endpoints=("GET /comms/who",),
        scope="comms:talk",
        handler=_cmd_who,
        add_args=_add_who_args,
    ),
    "send": CommandSpec(
        name="send",
        help="Message to one named session (information only, never a permission; ADR-100)",
        endpoints=("POST /comms/send",),
        scope="comms:talk",
        handler=_cmd_send,
        add_args=_add_send_args,
    ),
    "presence": CommandSpec(
        name="presence",
        help="Sign of life + listening/busy/task (terminal-session hooks; ADR-100)",
        endpoints=("POST /comms/presence",),
        scope="comms:talk",
        handler=_cmd_presence,
        add_args=_add_presence_args,
    ),
    "help": CommandSpec(
        name="help",
        help="Request help from another agent",
        endpoints=("POST /boards/{board_id}/help-request",),
        scope="tasks:help",  # backend require_scope(Scope.TASKS_HELP) — Aligned with agent_scoped.py:2074
        handler=_cmd_help,
        add_args=_add_help_args,
    ),
    "delegate": CommandSpec(
        name="delegate",
        help="Delegate a subtask to another agent + block the parent (atomic, no approval)",
        endpoints=("POST /boards/{board_id}/delegate",),
        scope="tasks:create",
        handler=_cmd_delegate,
        add_args=_add_delegate_args,
    ),
    "deliverable": CommandSpec(
        name="deliverable",
        help="Register a deliverable",
        endpoints=(
            "POST /me/deliverable",                                      # primary (auto-resolves task)
            "POST /boards/{board_id}/tasks/{task_id}/deliverables",      # fallback (old backend)
        ),
        scope="tasks:write",
        handler=_cmd_deliverable,
        add_args=_add_deliverable_args,
    ),
    "deliverable-get": CommandSpec(
        name="deliverable-get",
        help="Read deliverable content (with the content field) — verification route",
        endpoints=("GET /boards/{board_id}/tasks/{task_id}/deliverables/{deliverable_id}",),
        scope="tasks:read",
        handler=_cmd_deliverable_get,
        add_args=_add_deliverable_get_args,
    ),
    "report": CommandSpec(
        name="report",
        help=(
            "Send a report to the operator — where it goes (Telegram, Slack, …), "
            "is decided by the server configuration (info delivery at task end)"
        ),
        endpoints=(
            "POST /me/report",      # primary (kanal-neutral, auto-resolves task)
            "POST /me/telegram",    # fallback (older backend without /me/report)
            "POST /telegram/send",  # fallback (oldest backend without /me/*)
        ),
        scope="chat:write",
        handler=_cmd_report,
        add_args=_add_report_args,
    ),
    "telegram": CommandSpec(
        name="telegram",
        help=(
            "Send a report to the operator (alias of `mc report` — "
            "historical name, info delivery at task end)"
        ),
        endpoints=(
            "POST /me/report",      # primary (same handler as `mc report`)
            "POST /me/telegram",    # fallback (older backend without /me/report)
            "POST /telegram/send",  # fallback (oldest backend without /me/*)
        ),
        scope="chat:write",
        handler=_cmd_telegram,
        add_args=_add_telegram_args,
    ),
    "verify": CommandSpec(
        name="verify",
        help="Visual Verification: Screenshots + Metrics + Telegram-Anhang via mc-playwright",
        endpoints=("POST /tasks/{task_id}/visual-verify",),
        scope="chat:write",
        handler=_cmd_verify,
        add_args=_add_verify_args,
    ),
    "pdf": CommandSpec(
        name="pdf",
        help="Markdown → PDF via the mc-playwright sidecar (no local Chrome installation needed)",
        endpoints=(
            "POST /me/pdf",                                    # primary (auto-resolves task)
            "POST /boards/{board_id}/tasks/{task_id}/pdf",     # fallback (old backend)
        ),
        scope="tasks:write",
        handler=_cmd_pdf,
        add_args=_add_pdf_args,
    ),
    "memory": CommandSpec(
        name="memory",
        help="Memory-Suche (Qdrant + Board-Memory)",
        endpoints=(
            "GET /me/memory/search",           # added by A3
            "POST /memory/query",              # fallback
        ),
        scope="memory:read",
        handler=_cmd_memory,
        add_args=_add_memory_args,
    ),
    "recover": CommandSpec(
        name="recover",
        help="Re-fetch the current task prompt after a restart/crash",
        endpoints=("GET /me/active-task-recovery",),
        # Verified 2026-07-28: routers/agents.py "/agent/me/active-task-recovery"
        # hangs only on Depends(require_agent) — no require_scope. Was
        # mislabeled "tasks:read" (a plausible-looking but unverified guess);
        # corrected for the CARD.md scope filter contract (see "inbox" above).
        scope="",
        handler=_cmd_recover,
        add_args=_add_recover_args,
    ),
    "me": CommandSpec(
        name="me",
        help="Own agent info (id, role, scopes, current_task, cli_skills/plugins)",
        endpoints=("GET /me",),
        # Verified 2026-07-28: routers/agent_scoped.py "/me" hangs only on
        # Depends(require_agent) — docstring says explicitly "No scope
        # requirement — any authenticated agent may look up itself." Was
        # mislabeled "heartbeat" (a stand-in for "any auth suffices", not
        # what the endpoint checks); corrected for the CARD.md scope filter
        # contract (see "inbox" above).
        scope="",
        handler=_cmd_me,
        add_args=_add_me_args,
    ),
    "projects": CommandSpec(
        name="projects",
        help="The board's projects (name, status, repo/path) — not folders on disk",
        endpoints=("GET /boards/{board_id}/projects",),
        scope="tasks:read",
        handler=_cmd_projects,
        add_args=_add_projects_args,
    ),
    "project": CommandSpec(
        name="project",
        help="One project with phases and briefing — mc project <id-or-name>",
        endpoints=("GET /boards/{board_id}/projects", "GET /projects/{project_id}"),
        scope="project:read",
        handler=_cmd_project,
        add_args=_add_project_args,
    ),
    "agents": CommandSpec(
        name="agents",
        help="The board's agents (name, role, lead) with reachability from comms/who",
        endpoints=("GET /boards/{board_id}/agents", "GET /comms/who"),
        scope="tasks:read",
        handler=_cmd_agents,
        add_args=_add_agents_args,
    ),
    "plugin-list": CommandSpec(
        name="plugin-list",
        help="List the shared-cache plugins (board lead only)",
        endpoints=("GET /plugins",),
        scope="agents:manage",
        handler=_cmd_plugin_list,
        add_args=_add_plugin_list_args,
    ),
    "plugin-show": CommandSpec(
        name="plugin-show",
        help="Show a worker's current plugin allowlist",
        endpoints=("GET /agents/{target_agent_id}/plugins",),
        scope="agents:manage",
        handler=_cmd_plugin_show,
        add_args=_add_plugin_show_args,
    ),
    "plugin-assign": CommandSpec(
        name="plugin-assign",
        help="Set a worker's plugin allowlist (replace)",
        endpoints=("PATCH /agents/{target_agent_id}/plugins",),
        scope="agents:manage",
        handler=_cmd_plugin_assign,
        add_args=_add_plugin_assign_args,
    ),
    "plugin-unassign": CommandSpec(
        name="plugin-unassign",
        help="Remove one plugin from a worker's allowlist",
        endpoints=("PATCH /agents/{target_agent_id}/plugins",),
        scope="agents:manage",
        handler=_cmd_plugin_unassign,
        add_args=_add_plugin_unassign_args,
    ),
    "worker-restart": CommandSpec(
        name="worker-restart",
        help="Restart the worker session of a CLI-bridge agent (claude tmux reload)",
        endpoints=("POST /agents/{target_agent_id}/worker/restart",),
        scope="agents:manage",
        handler=_cmd_worker_restart,
        add_args=_add_worker_restart_args,
    ),
    "remember": CommandSpec(
        name="remember",
        help="Quickly remember something in the vault (shortcut for vault-write)",
        endpoints=("POST /agent/vault/note",),
        scope="vault:write",
        handler=_cmd_remember,
        add_args=_add_remember_args,
    ),
    "file-answer": CommandSpec(
        name="file-answer",
        help="Save a research result as a vault note",
        endpoints=("POST /agent/vault/file-answer",),
        scope="vault:write",
        handler=_cmd_file_answer,
        add_args=_add_file_answer_args,
    ),
    "install": CommandSpec(
        name="install",
        help="Install Debian packages in this chat's place — mc install NAME…",
        endpoints=("POST " + _INSTALL_PATH, "GET " + _INSTALL_PATH),
        scope="",
        handler=_cmd_install,
        add_args=_add_install_args,
    ),
    "docs": CommandSpec(
        name="docs",
        help="Read an L2 reference doc (local, no network) — mc docs [topic]",
        endpoints=(),
        scope="",
        handler=_cmd_docs,
        add_args=_add_docs_args,
    ),
}
