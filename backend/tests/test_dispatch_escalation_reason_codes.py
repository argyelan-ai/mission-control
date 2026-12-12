"""A dispatch escalation carries its reason as a code, never as free text.

PR #1140 review (blocking): ``_create_dispatch_approval`` put a free-text
reason (``"no ACK after dispatch"`` from one caller, a German phrase from
the other) into the ``dispatch_escalation_body`` params, so the English UI
showed German and the German UI showed English. The params now hold a code
(``no_ack`` / ``never_delivered``); the UI renders its words from
``serverTextParam.dispatch_reason.<code>``. The English text stays the
fallback of the description, the Telegram push and the report channels.
"""

from __future__ import annotations

import ast
import json
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.services import task_runner as task_runner_module
from app.services.task_runner import DISPATCH_REASON_TEXT
from app.utils import utcnow

APP = Path(__file__).resolve().parents[1] / "app"
MESSAGES = Path(__file__).resolve().parents[2] / "frontend-v2" / "messages"


def _reason_args() -> list[tuple[str, int, ast.AST | None]]:
    """(file, line, reason argument) of every ``_create_dispatch_approval`` call in app/."""
    out: list[tuple[str, int, ast.AST | None]] = []
    for path in APP.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name != "_create_dispatch_approval":
                continue
            arg = node.args[4] if len(node.args) > 4 else next(
                (kw.value for kw in node.keywords if kw.arg == "reason_code"), None,
            )
            out.append((path.name, node.lineno, arg))
    return out


def _resolve(arg: ast.AST | None) -> str | None:
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    if isinstance(arg, ast.Name):
        value = getattr(task_runner_module, arg.id, None)
        return value if isinstance(value, str) else None
    return None


def test_scan_finds_both_callers() -> None:
    assert len(_reason_args()) >= 2


def test_every_caller_passes_a_reason_code() -> None:
    bad = [
        f"{file}:{line} passes {ast.unparse(arg) if arg else None!r}"
        for file, line, arg in _reason_args()
        if _resolve(arg) not in DISPATCH_REASON_TEXT
    ]
    assert bad == [], "pass a DISPATCH_REASON_* code, never free text: " + "; ".join(bad)


def test_callers_cover_the_two_real_reasons() -> None:
    assert {_resolve(arg) for _, _, arg in _reason_args()} == {"no_ack", "never_delivered"}


@pytest.mark.parametrize("locale", ["en", "de"])
def test_every_reason_code_has_catalog_words(locale: str) -> None:
    catalog = json.loads((MESSAGES / f"{locale}.json").read_text(encoding="utf-8"))
    words = catalog["serverTextParam"]["dispatch_reason"]
    assert set(DISPATCH_REASON_TEXT) <= set(words)
    assert "unknown" in words, "the UI needs a neutral word for old free-text rows"


def test_fallback_texts_are_english_ascii() -> None:
    for code, text in DISPATCH_REASON_TEXT.items():
        assert text.isascii(), code


async def _escalate(make_board, make_agent, make_task, *, notice_only: bool, reason: str):
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.config import settings
    from app.models.task import Task
    from app.services.task_runner import task_runner
    from tests.conftest import test_engine

    board = await make_board(name="RC", slug=f"rc-{uuid.uuid4().hex[:8]}")
    agent = await make_agent(
        name="Worker", board_id=board.id, agent_runtime="cli-bridge",
        scopes=["tasks:read", "tasks:write", "heartbeat"],
    )
    task = await make_task(
        board_id=board.id, status="inbox", title="Fix login",
        assigned_agent_id=agent.id, dispatched_at=utcnow() - timedelta(minutes=20),
        dispatch_attempt_id=str(uuid.uuid4()),
    )
    with patch.object(settings, "notice_only_escalations_enabled", notice_only), \
         patch("app.services.task_runner.raise_notice", new_callable=AsyncMock) as notice, \
         patch("app.services.operator_approvals.send_approval", new_callable=AsyncMock) as push, \
         patch("app.services.activity.broadcast", new_callable=AsyncMock):
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            await task_runner._create_dispatch_approval(
                s, await s.get(Task, task.id), agent, 20.0, reason,
            )
    return task, notice, push


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["no_ack", "never_delivered"])
async def test_notice_body_params_carry_the_code(make_board, make_agent, make_task, code) -> None:
    _, notice, _ = await _escalate(make_board, make_agent, make_task, notice_only=True, reason=code)
    kwargs = notice.call_args.kwargs
    body_code, params = kwargs["body_i18n"]
    assert body_code == "dispatch_escalation_body"
    assert params["reason"] == code
    assert f"({DISPATCH_REASON_TEXT[code]})" in kwargs["body"], "English fallback keeps the words"


@pytest.mark.asyncio
async def test_approval_payload_carries_the_code(make_board, make_agent, make_task) -> None:
    from sqlmodel import select
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.models.approval import Approval
    from tests.conftest import test_engine

    task, _, push = await _escalate(
        make_board, make_agent, make_task, notice_only=False, reason="never_delivered",
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = (await s.exec(select(Approval).where(Approval.task_id == task.id))).one()
    assert row.payload["i18n"]["params"]["reason"] == "never_delivered"
    assert "(dispatch never delivered)" in row.description
    assert "(dispatch never delivered)" in push.call_args.args[3]


@pytest.mark.asyncio
async def test_free_text_reason_never_reaches_the_params(make_board, make_agent, make_task) -> None:
    _, notice, _ = await _escalate(
        make_board, make_agent, make_task, notice_only=True, reason="some free text reason",
    )
    kwargs = notice.call_args.kwargs
    assert kwargs["body_i18n"][1]["reason"] == "unknown"
    assert "some free text reason" not in kwargs["body"]
