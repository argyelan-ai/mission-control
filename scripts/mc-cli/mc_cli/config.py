"""Env-based config for `mc` CLI.

Poll.sh injects these on every dispatch. Missing task/board vars are only a
hard-fail for commands that need them — `mc --version` etc. must still work.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

# W5 (2026-09-13): context file per host agent instead of a shared /tmp file.
# MC_CONTEXT_ENV_PATH names the path; without the variable the legacy path applies,
# so that running sessions (containers, bridges not yet switched over) keep working.
DEFAULT_CONTEXT_ENV_PATH = "/tmp/mc-context.env"


def context_env_path() -> str:
    """Resolve the task-context env file: MC_CONTEXT_ENV_PATH wins, the legacy
    /tmp path is the fallback. Single source of truth for readers
    (Config.from_env) AND writers (commands._write_context_file, recover).

    Also the test-isolation seam (2026-09-14 incident, #579): tests/conftest.py
    redirects MC_CONTEXT_ENV_PATH to a per-test tmp_path so a suite run never
    touches the real, host-shared /tmp/mc-context.env other agents rely on.
    """
    return os.environ.get("MC_CONTEXT_ENV_PATH") or DEFAULT_CONTEXT_ENV_PATH


#: The only session role the server knows (backend chat_session_guard).
SESSION_ROLE_CHAT = "chat"


def read_session_file(path: str) -> dict:
    """The session file `mc hello` wrote; {} when missing or unreadable."""
    import json

    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _session_role(raw: str | None) -> str | None:
    """MC_SESSION_ROLE as the CLI sends it: only the known role, else None
    (a typo must never become a header the server reads differently)."""
    value = (raw or "").strip().lower()
    return value if value == SESSION_ROLE_CHAT else None


@dataclass(frozen=True)
class Config:
    api_url: str
    agent_token: str
    task_id: str | None
    board_id: str | None
    dispatch_attempt_id: str | None
    context_task_id: str | None = None
    # "chat" when this CLI runs inside an agent's chat session (the ACP chat
    # daemon sets MC_SESSION_ROLE for its omp child). Sent as
    # X-MC-Session-Role; the server then refuses writes to the run state of
    # the agent's own task (round-1 user test t1, MUST-1). None = run session.
    session_role: str | None = None
    # ADR-100: a terminal session enrolled with a guest card speaks with its
    # own session token from this file (written by `mc hello`, mode 0600).
    comms_session_file: str | None = None

    def __post_init__(self) -> None:
        # Attempt header and task context belong together: the header in
        # dispatch_attempt_id was issued by the dispatch of the card context_task_id.
        # Without an explicit value that is the current task_id.
        if self.context_task_id is None:
            object.__setattr__(self, "context_task_id", self.task_id)

    @classmethod
    def from_env(cls) -> "Config":
        # Fallback: read the task-context env file (MC_CONTEXT_ENV_PATH, legacy
        # /tmp/mc-context.env) when the task context env vars are missing from
        # the process environment. This covers the case where claude's Bash
        # tool spawns a fresh shell whose env was set by tmux set-environment
        # but hasn't propagated yet. poll.sh writes the file on every dispatch.
        file_ctx: dict[str, str] = {}
        ctx_path = context_env_path()
        if os.path.isfile(ctx_path):
            try:
                with open(ctx_path, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or "=" not in line or line.startswith("#"):
                            continue
                        k, _, v = line.partition("=")
                        file_ctx[k.strip()] = v.strip()
            except OSError:
                pass

        def _resolve(key: str) -> str | None:
            # File wins over env: poll.sh writes /tmp/mc-context.env fresh on
            # EVERY new dispatch — the process env, however, keeps the
            # old TASK_ID/BOARD_ID from the previous dispatch in the
            # same tmux window. Self-reflection of a worker agent 2026-05-10
            # cf319ff1: a stale env triggered 404/400, mc CLI recovery
            # was only possible via the X-Dispatch-Attempt-Id hint.
            return file_ctx.get(key) or os.environ.get(key) or None

        api_url = os.environ.get("MC_API_URL", "http://localhost:8000").rstrip("/")
        token = os.environ.get("MC_AGENT_TOKEN", "")
        session_file = os.environ.get("MC_COMMS_SESSION_FILE") or None
        if session_file:
            sess = read_session_file(session_file)
            # An explicit session file wins: in that terminal the CLI is the
            # session, never an agent.
            token = sess.get("token") or ""
            api_url = (sess.get("api_url") or api_url).rstrip("/")

        return cls(
            api_url=api_url,
            agent_token=token,
            comms_session_file=session_file,
            task_id=_resolve("TASK_ID"),
            board_id=_resolve("BOARD_ID"),
            dispatch_attempt_id=_resolve("X_DISPATCH_ATTEMPT_ID"),
            session_role=_session_role(os.environ.get("MC_SESSION_ROLE")),
        )

    def require_task_context(self) -> tuple[str, str]:
        """Return (board_id, task_id) or raise with clear message."""
        if not self.board_id or not self.task_id:
            from .errors import UsageError
            raise UsageError(
                "TASK_ID and BOARD_ID must be set in the env. "
                "poll.sh injects them on every dispatch — if you call the CLI "
                "manually, set them explicitly (or pass the task-id as an argument "
                "to status commands such as `mc ack <task-id>`)."
            )
        return self.board_id, self.task_id

    def with_task_id(self, task_id: str) -> "Config":
        """Return a copy with task_id overridden — used when status commands
        accept the task-id as a positional argument (boss live bug 2026-04-25:
        `mc ack <task-id>` raised 'unrecognized arguments' because the CLI only
        supported env vars). Immutable dataclass → replace pattern.

        context_task_id stays untouched: it names the card the currently
        HELD dispatch_attempt_id header belongs to. Only a
        successful context switch (ack/recover) updates both together
        — exactly the coupling with which _cmd_ack/_cmd_recover distinguish
        between "heal a foreign card" and "own card re-dispatched".
        """
        from dataclasses import replace
        return replace(self, task_id=task_id)

    def require_token(self) -> str:
        if not self.agent_token:
            from .errors import UsageError
            raise UsageError("MC_AGENT_TOKEN is missing in the environment.")
        return self.agent_token
