"""Tests for `mc delegate` — atomic subtask + parent block without operator approval.

Covers:
- Delegate creates a subtask + sets parent to blocked with blocked_by_task_id
- NO blocker_decision approval is created (orchestration, not an operator decision)
- Fire-and-forget (--no-callback): parent stays in_progress
- Defense-in-depth: PATCH status=blocked with blocked_by_task_id → no approval
- Watchdog fallback: subtask done without a blocked_by_task_id link → parent
  auto-resumed via parent_task_id + callback_agent_id
"""

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from tests.conftest import test_engine


async def _setup_delegate_scenario():
    """Board + orchestrator (Boss) + worker (Researcher) + active parent task."""
    from app.models.board import Board
    from app.models.agent import Agent
    from app.models.task import Task
    from app.auth import generate_agent_token

    board_id = uuid.uuid4()
    boss_id = uuid.uuid4()
    researcher_id = uuid.uuid4()
    parent_id = uuid.uuid4()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        board = Board(id=board_id, name="Delegate Board", slug=f"deleg-{uuid.uuid4().hex[:6]}")
        s.add(board)

        boss_token, boss_hash = generate_agent_token()
        boss = Agent(
            id=boss_id,
            name="Boss",
            role="orchestrator",
            board_id=board_id,
            agent_token_hash=boss_hash,
            is_board_lead=True,
            scopes=["tasks:read", "tasks:write", "tasks:create"],
            current_task_id=parent_id,
        )
        s.add(boss)

        researcher = Agent(
            id=researcher_id,
            name="Researcher",
            role="researcher",
            board_id=board_id,
            agent_token_hash=generate_agent_token()[1],
            scopes=["tasks:read", "tasks:write"],
            provision_status="provisioned",
        )
        s.add(researcher)

        parent = Task(
            id=parent_id,
            board_id=board_id,
            title="Boss Orchestration Task",
            status="in_progress",
            assigned_agent_id=boss_id,
        )
        s.add(parent)
        await s.commit()
        for obj in [board, boss, researcher, parent]:
            await s.refresh(obj)

    return {
        "board_id": board_id,
        "boss_id": boss_id,
        "researcher_id": researcher_id,
        "parent_id": parent_id,
        "boss_token": boss_token,
    }


@pytest.mark.asyncio
async def test_delegate_creates_subtask_and_blocks_parent(client, fake_redis):
    """Boss delegates to Researcher → subtask is created, parent → blocked, NO approval."""
    data = await _setup_delegate_scenario()

    with patch("app.routers.agent_scoped.emit_event", new_callable=AsyncMock):
        with patch("app.services.dispatch.auto_dispatch_task", new_callable=AsyncMock):
            with patch(
                "app.services.operations.check_dispatch_allowed",
                new_callable=AsyncMock,
                return_value=(True, None),
            ):
                resp = await client.post(
                    f"/api/v1/agent/boards/{data['board_id']}/delegate",
                    json={
                        "title": "Research: Brasil Shops CH",
                        "description": "Find online shops that deliver to Switzerland and offer Brazilian groceries. At least 3 providers with price range + shipping costs.",
                        "assigned_agent_id": str(data["researcher_id"]),
                        "callback": True,
                    },
                    headers={"Authorization": f"Bearer {data['boss_token']}"},
                )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["assigned_to"] == "Researcher"
    assert body["your_status"] == "blocked"
    subtask_id = uuid.UUID(body["subtask_id"])

    from app.models.task import Task
    from app.models.approval import Approval
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        parent = await s.get(Task, data["parent_id"])
        assert parent.status == "blocked"
        assert parent.blocked_by_task_id == subtask_id
        assert parent.callback_agent_id == data["boss_id"]

        subtask = await s.get(Task, subtask_id)
        assert subtask is not None
        assert subtask.parent_task_id == data["parent_id"]
        assert subtask.assigned_agent_id == data["researcher_id"]
        assert subtask.callback_agent_id == data["boss_id"]
        assert subtask.status == "inbox"

        # NO blocker_decision approval — this is orchestration, not an operator decision
        result = await s.exec(
            select(Approval).where(
                Approval.task_id == data["parent_id"],
                Approval.action_type == "blocker_decision",
            )
        )
        assert result.first() is None


@pytest.mark.asyncio
async def test_delegate_fire_and_forget_keeps_parent_in_progress(client, fake_redis):
    """--no-callback: parent stays in_progress, subtask has no callback_agent_id."""
    data = await _setup_delegate_scenario()

    with patch("app.routers.agent_scoped.emit_event", new_callable=AsyncMock):
        with patch("app.services.dispatch.auto_dispatch_task", new_callable=AsyncMock):
            with patch(
                "app.services.operations.check_dispatch_allowed",
                new_callable=AsyncMock,
                return_value=(True, None),
            ):
                resp = await client.post(
                    f"/api/v1/agent/boards/{data['board_id']}/delegate",
                    json={
                        "title": "Fire-and-Forget Subtask",
                        "description": "Asynchronous task — the boss does not wait for the result. Do it when there is time.",
                        "assigned_agent_id": str(data["researcher_id"]),
                        "callback": False,
                    },
                    headers={"Authorization": f"Bearer {data['boss_token']}"},
                )

    assert resp.status_code == 201
    assert resp.json()["your_status"] == "in_progress"

    from app.models.task import Task
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        parent = await s.get(Task, data["parent_id"])
        assert parent.status == "in_progress"
        assert parent.blocked_by_task_id is None

        subtask = await s.get(Task, uuid.UUID(resp.json()["subtask_id"]))
        assert subtask.callback_agent_id is None


@pytest.mark.asyncio
async def test_blocked_with_blocked_by_task_id_skips_approval(client, fake_redis):
    """Defense-in-depth: agent sets status=blocked with blocked_by_task_id in the payload → no approval."""
    data = await _setup_delegate_scenario()

    # Create an additional subtask that the parent waits on
    from app.models.task import Task
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        sub = Task(
            id=uuid.uuid4(),
            board_id=data["board_id"],
            title="Subtask",
            status="in_progress",
            parent_task_id=data["parent_id"],
            assigned_agent_id=data["researcher_id"],
        )
        s.add(sub)
        await s.commit()
        await s.refresh(sub)
        subtask_id = sub.id

    with patch("app.routers.agent_scoped.emit_event", new_callable=AsyncMock):
        with patch("app.routers.agent_scoped.rpc", create=True) as mock_rpc:
            mock_rpc.connected = False
            resp = await client.patch(
                f"/api/v1/agent/boards/{data['board_id']}/tasks/{data['parent_id']}",
                json={
                    "status": "blocked",
                    "blocked_by_task_id": str(subtask_id),
                },
                headers={"Authorization": f"Bearer {data['boss_token']}"},
            )

    assert resp.status_code == 200

    # NO blocker_decision approval
    from app.models.approval import Approval
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        result = await s.exec(
            select(Approval).where(Approval.task_id == data["parent_id"])
        )
        assert result.first() is None


@pytest.mark.asyncio
async def test_approval_bypass_via_random_blocked_by_task_id_rejected(client, fake_redis):
    """C1 regression: PATCH status=blocked with a random UUID in blocked_by_task_id → 422.

    Without this guard, any agent with tasks:write could bypass the operator
    approval flow by setting an arbitrary UUID in blocked_by_task_id.
    """
    data = await _setup_delegate_scenario()
    random_uuid = str(uuid.uuid4())

    with patch("app.routers.agent_scoped.emit_event", new_callable=AsyncMock):
        with patch("app.routers.agent_scoped.rpc", create=True) as mock_rpc:
            mock_rpc.connected = False
            resp = await client.patch(
                f"/api/v1/agent/boards/{data['board_id']}/tasks/{data['parent_id']}",
                json={
                    "status": "blocked",
                    "blocked_by_task_id": random_uuid,
                },
                headers={"Authorization": f"Bearer {data['boss_token']}"},
            )

    assert resp.status_code == 422
    assert "blocked_by_task_id" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_delegate_rejects_cross_board_target(client, fake_redis):
    """C2 regression: target agent on a different board → 422."""
    from app.models.board import Board
    from app.models.agent import Agent
    from app.auth import generate_agent_token

    data = await _setup_delegate_scenario()

    # Unrelated agent on a different board
    other_board_id = uuid.uuid4()
    other_agent_id = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(Board(id=other_board_id, name="Other", slug=f"other-{uuid.uuid4().hex[:6]}"))
        s.add(Agent(
            id=other_agent_id, name="Intruder", role="developer",
            board_id=other_board_id,
            agent_token_hash=generate_agent_token()[1],
            provision_status="provisioned",
        ))
        await s.commit()

    resp = await client.post(
        f"/api/v1/agent/boards/{data['board_id']}/delegate",
        json={
            "title": "Cross-board leak attempt",
            "description": "Sensitive info should stay on this board",
            "assigned_agent_id": str(other_agent_id),
        },
        headers={"Authorization": f"Bearer {data['boss_token']}"},
    )
    assert resp.status_code == 422
    assert "board" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_delegate_rejects_not_provisioned_target(client, fake_redis):
    """M4 regression: target agent with provision_status != 'provisioned' → 422."""
    from app.models.agent import Agent
    from app.auth import generate_agent_token

    data = await _setup_delegate_scenario()

    local_agent_id = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(Agent(
            id=local_agent_id, name="NotReady", role="developer",
            board_id=data["board_id"],
            agent_token_hash=generate_agent_token()[1],
            provision_status="local",  # not provisioned
        ))
        await s.commit()

    resp = await client.post(
        f"/api/v1/agent/boards/{data['board_id']}/delegate",
        json={
            "title": "x",
            "description": "should fail because target not provisioned yet",
            "assigned_agent_id": str(local_agent_id),
        },
        headers={"Authorization": f"Bearer {data['boss_token']}"},
    )
    assert resp.status_code == 422
    assert "provisioniert" in resp.json()["detail"].lower() or "provision" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_delegate_503_when_dispatch_disallowed(client, fake_redis):
    """C3 regression: when check_dispatch_allowed is False → 503 + NO subtask in DB."""
    from app.models.task import Task
    from sqlmodel import func

    data = await _setup_delegate_scenario()

    # Task count before the call
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        result = await s.exec(select(func.count()).select_from(Task))
        tasks_before = result.one()

    with patch("app.routers.agent_scoped.emit_event", new_callable=AsyncMock):
        with patch(
            "app.services.operations.check_dispatch_allowed",
            new_callable=AsyncMock,
            return_value=(False, "System HALTED"),
        ):
            resp = await client.post(
                f"/api/v1/agent/boards/{data['board_id']}/delegate",
                json={
                    "title": "Should be blocked",
                    "description": "System is halted — no new subtask allowed",
                    "assigned_agent_id": str(data["researcher_id"]),
                },
                headers={"Authorization": f"Bearer {data['boss_token']}"},
            )

    assert resp.status_code == 503
    assert "HALTED" in resp.json()["detail"]

    # No zombie subtask in DB
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        result = await s.exec(select(func.count()).select_from(Task))
        tasks_after = result.one()
    assert tasks_after == tasks_before, "Subtask must NOT be persisted when dispatch is disallowed"


@pytest.mark.asyncio
async def test_fallback_resume_skips_when_pending_approval():
    """H2 regression: fallback resume must NOT wake a parent with a pending blocker_decision."""
    from app.routers.agent_scoped import _handle_callback_resume
    from app.models.board import Board
    from app.models.agent import Agent
    from app.models.task import Task
    from app.models.approval import Approval
    from app.auth import generate_agent_token
    from app.utils import utcnow
    from datetime import timedelta

    board_id = uuid.uuid4()
    boss_id = uuid.uuid4()
    parent_id = uuid.uuid4()
    subtask_id = uuid.uuid4()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(Board(id=board_id, name="FB-H2", slug=f"fb2-{uuid.uuid4().hex[:6]}"))
        s.add(Agent(
            id=boss_id, name="Boss", role="orchestrator",
            board_id=board_id, agent_token_hash=generate_agent_token()[1],
            is_board_lead=True, scopes=["tasks:read"],
        ))
        # Parent blocked, blocked_by_task_id=NULL, but PENDING operator approval
        s.add(Task(
            id=parent_id, board_id=board_id, title="Parent with pending approval",
            status="blocked", assigned_agent_id=boss_id,
        ))
        s.add(Task(
            id=subtask_id, board_id=board_id, title="Unrelated old subtask",
            status="done", parent_task_id=parent_id,
            callback_agent_id=boss_id,
        ))
        # Real operator blocker pending
        s.add(Approval(
            id=uuid.uuid4(), board_id=board_id, task_id=parent_id,
            agent_id=boss_id, action_type="blocker_decision",
            description="Real blocker waiting for operator",
            status="pending",
            expires_at=utcnow() + timedelta(hours=24),
        ))
        await s.commit()

        subtask = await s.get(Task, subtask_id)
        with patch(
            "app.routers.agent_scoped.dispatch_callback_to_parent",
            new_callable=AsyncMock,
        ):
            with patch("app.services.activity.emit_event", new_callable=AsyncMock):
                await _handle_callback_resume(s, subtask)

        parent = await s.get(Task, parent_id)
        assert parent.status == "blocked", \
            "Parent must STAY blocked when a pending blocker_decision exists"


@pytest.mark.asyncio
async def test_callback_resume_fallback_via_parent_task_id():
    """Watchdog fallback: subtask done, parent blocked but blocked_by_task_id=NULL
    (agent bypassed `mc delegate`) → resume via parent_task_id + callback_agent_id.
    """
    from app.routers.agent_scoped import _handle_callback_resume
    from app.models.board import Board
    from app.models.agent import Agent
    from app.models.task import Task
    from app.auth import generate_agent_token

    board_id = uuid.uuid4()
    boss_id = uuid.uuid4()
    parent_id = uuid.uuid4()
    subtask_id = uuid.uuid4()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(Board(id=board_id, name="Fallback", slug=f"fb-{uuid.uuid4().hex[:6]}"))
        s.add(Agent(
            id=boss_id, name="Boss", role="orchestrator",
            board_id=board_id, agent_token_hash=generate_agent_token()[1],
            is_board_lead=True, scopes=["tasks:read"],
        ))
        # Parent is blocked BUT blocked_by_task_id is NULL (forgotten link)
        s.add(Task(
            id=parent_id, board_id=board_id, title="Parent",
            status="blocked", assigned_agent_id=boss_id,
            blocked_by_task_id=None,
        ))
        # Subtask is done, points to Boss via parent_task_id + callback_agent_id
        s.add(Task(
            id=subtask_id, board_id=board_id, title="Subtask",
            status="done", parent_task_id=parent_id,
            callback_agent_id=boss_id,
        ))
        await s.commit()

        subtask = await s.get(Task, subtask_id)
        with patch(
            "app.routers.agent_scoped.dispatch_callback_to_parent",
            new_callable=AsyncMock,
        ):
            with patch("app.services.activity.emit_event", new_callable=AsyncMock):
                await _handle_callback_resume(s, subtask)

        await s.refresh(await s.get(Task, parent_id))
        parent = await s.get(Task, parent_id)
        assert parent.status == "in_progress", "Parent should be woken via fallback"
        assert parent.blocked_by_task_id is None


# ─────────────────────────────────────────────────────────────────────────
# W5-F: `mc delegate` must never silently create a parentless card.
#
# Live incident 2026-09-11: the boss delegated twice via `mc delegate` without an
# active card → both subtasks came up with `parent_task_id=None`, the
# answer was only `{"your_status": "no_task"}` — no error, no hint.
# Fix: (1) an active but not-in_progress task is now rejected with plain text
# (parent ID + status) instead of silently becoming an orphan — that was
# already a 409 before, but with a message that had no reference to the
# affected task; (2) `--parent <task-id>` gives an explicit,
# deliberate way to set a parent, independent of the implicit
# current_task_id resolution; (3) a truly parentless creation (no
# current_task, no --parent) stays allowed for board leads, but the
# response now says so explicitly instead of hiding it under "no_task".
# ─────────────────────────────────────────────────────────────────────────

async def _setup_delegate_scenario_variant(
    *, parent_status: str = "in_progress", current_task_id_set: bool = True,
    is_board_lead: bool = True, parent_owned_by_caller: bool = True,
):
    """Like `_setup_delegate_scenario`, but parent status/board-lead flag freely
    selectable — for the sabotage probe (active card on `waiting`) and the
    real root case (board lead without current_task_id).

    `parent_owned_by_caller=False` gives the parent card to the researcher instead of
    the boss — the foreign-card case where the B3 role check (and its
    lead privilege) only becomes visible at all.
    """
    from app.models.board import Board
    from app.models.agent import Agent
    from app.models.task import Task
    from app.auth import generate_agent_token

    board_id = uuid.uuid4()
    boss_id = uuid.uuid4()
    researcher_id = uuid.uuid4()
    parent_id = uuid.uuid4()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        board = Board(id=board_id, name="Delegate Board", slug=f"deleg-{uuid.uuid4().hex[:6]}")
        s.add(board)

        boss_token, boss_hash = generate_agent_token()
        boss = Agent(
            id=boss_id,
            name="Boss",
            role="orchestrator",
            board_id=board_id,
            agent_token_hash=boss_hash,
            is_board_lead=is_board_lead,
            scopes=["tasks:read", "tasks:write", "tasks:create"],
            current_task_id=parent_id if current_task_id_set else None,
        )
        s.add(boss)

        researcher = Agent(
            id=researcher_id,
            name="Researcher",
            role="researcher",
            board_id=board_id,
            agent_token_hash=generate_agent_token()[1],
            scopes=["tasks:read", "tasks:write"],
            provision_status="provisioned",
        )
        s.add(researcher)

        parent = Task(
            id=parent_id,
            board_id=board_id,
            title="Boss Orchestration Task",
            status=parent_status,
            assigned_agent_id=boss_id if parent_owned_by_caller else researcher_id,
        )
        s.add(parent)
        await s.commit()
        for obj in [board, boss, researcher, parent]:
            await s.refresh(obj)

    return {
        "board_id": board_id,
        "boss_id": boss_id,
        "researcher_id": researcher_id,
        "parent_id": parent_id,
        "boss_token": boss_token,
    }


@pytest.mark.asyncio
async def test_sabotage_probe_waiting_parent_rejects_loud_with_id_and_status(client, fake_redis):
    """Sabotage probe (DoD #1): active card on `waiting` -> 409 with plain text
    that names the parent ID AND the status. No orphan card."""
    data = await _setup_delegate_scenario_variant(parent_status="waiting")

    from app.models.task import Task
    from sqlmodel import func

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        tasks_before = (await s.exec(select(func.count()).select_from(Task))).one()

    with patch("app.routers.agent_scoped.emit_event", new_callable=AsyncMock):
        with patch("app.services.dispatch.auto_dispatch_task", new_callable=AsyncMock):
            resp = await client.post(
                f"/api/v1/agent/boards/{data['board_id']}/delegate",
                json={
                    "title": "Sub",
                    "description": "Should be rejected loudly, not orphaned",
                    "assigned_agent_id": str(data["researcher_id"]),
                },
                headers={"Authorization": f"Bearer {data['boss_token']}"},
            )

    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert str(data["parent_id"]) in detail, "Message must name the parent ID"
    assert "waiting" in detail, "Message must name the current status"
    assert "--parent" in detail, "Message must name the way out (--parent)"

    # No orphan card was created
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        tasks_after = (await s.exec(select(func.count()).select_from(Task))).one()
    assert tasks_after == tasks_before, "409 must not create a card"


@pytest.mark.asyncio
async def test_sabotage_probe_blocked_parent_rejects_loud(client, fake_redis):
    """Same probe as above, but status `blocked` instead of `waiting` — every
    non-in_progress status must reject loudly, not only `waiting`."""
    data = await _setup_delegate_scenario_variant(parent_status="blocked")

    with patch("app.routers.agent_scoped.emit_event", new_callable=AsyncMock):
        with patch("app.services.dispatch.auto_dispatch_task", new_callable=AsyncMock):
            resp = await client.post(
                f"/api/v1/agent/boards/{data['board_id']}/delegate",
                json={
                    "title": "Sub",
                    "description": "Should be rejected loudly, not orphaned",
                    "assigned_agent_id": str(data["researcher_id"]),
                },
                headers={"Authorization": f"Bearer {data['boss_token']}"},
            )

    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert str(data["parent_id"]) in detail
    assert "blocked" in detail


@pytest.mark.asyncio
async def test_explicit_parent_flag_attaches_child_to_named_parent(client, fake_redis):
    """DoD #2: `--parent <id>` set -> child hangs on the named parent,
    independent of its own current_task_id (here: active card `waiting`,
    so the implicit resolution would reject — --parent bypasses that deliberately)."""
    data = await _setup_delegate_scenario_variant(parent_status="waiting")

    with patch("app.routers.agent_scoped.emit_event", new_callable=AsyncMock):
        with patch("app.services.dispatch.auto_dispatch_task", new_callable=AsyncMock):
            resp = await client.post(
                f"/api/v1/agent/boards/{data['board_id']}/delegate",
                json={
                    "title": "Sub via explicit parent",
                    "description": "Explicit parent overrides implicit resolution",
                    "assigned_agent_id": str(data["researcher_id"]),
                    "parent_task_id": str(data["parent_id"]),
                },
                headers={"Authorization": f"Bearer {data['boss_token']}"},
            )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["parent_task_id"] == str(data["parent_id"])

    from app.models.task import Task
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        subtask = await s.get(Task, uuid.UUID(body["subtask_id"]))
        assert subtask.parent_task_id == data["parent_id"], (
            "parent_task_id must demonstrably point at the named parent "
            "(read via API/DB, not just claimed)"
        )
        # The --parent task itself is NOT touched -- no automatic
        # block/resume on a task that we have not confirmed
        # as our own active work.
        parent = await s.get(Task, data["parent_id"])
        assert parent.status == "waiting"


@pytest.mark.asyncio
async def test_explicit_parent_must_exist(client, fake_redis):
    """--parent to a non-existent task ID -> 404, no orphan."""
    data = await _setup_delegate_scenario_variant(parent_status="in_progress")
    bogus_parent = uuid.uuid4()

    resp = await client.post(
        f"/api/v1/agent/boards/{data['board_id']}/delegate",
        json={
            "title": "Sub",
            "description": "Parent does not exist",
            "assigned_agent_id": str(data["researcher_id"]),
            "parent_task_id": str(bogus_parent),
        },
        headers={"Authorization": f"Bearer {data['boss_token']}"},
    )
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_non_lead_cannot_delegate_onto_a_foreign_parent(client, fake_redis):
    """B3 on the delegate path: `--parent` names the parent explicitly but does
    NOT override ownership. A non-Lead may only hang new work under a card that
    is actually assigned to it. Without this case, dropping
    `not agent.is_board_lead` from the B3 check leaves every other test green —
    the check is then indistinguishable from a blanket ban."""
    data = await _setup_delegate_scenario_variant(
        is_board_lead=False, current_task_id_set=False, parent_owned_by_caller=False,
    )

    resp = await client.post(
        f"/api/v1/agent/boards/{data['board_id']}/delegate",
        json={
            "title": "Sub",
            "description": "Non-lead grafting onto a foreign card",
            "assigned_agent_id": str(data["researcher_id"]),
            "parent_task_id": str(data["parent_id"]),
        },
        headers={"Authorization": f"Bearer {data['boss_token']}"},
    )

    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert str(data["parent_id"]) in detail, "Message must name the parent ID"
    assert "--parent" in detail, "Message must name the way out"

    from app.models.task import Task
    from sqlmodel import func, select

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        children = (await s.exec(
            select(func.count()).select_from(Task).where(
                Task.parent_task_id == data["parent_id"]
            )
        )).one()
    assert children == 0, "409 must not hang a card under the foreign card"


@pytest.mark.asyncio
async def test_lead_may_delegate_onto_a_foreign_parent(client, fake_redis):
    """The lead privilege on the delegate path — the half that makes the B3
    check a role rule instead of a blanket ban. A Board Lead between cards
    (no current_task_id) must be able to put work under a card it does not own;
    that is the whole point of `--parent` for a chat-ordered delegation."""
    data = await _setup_delegate_scenario_variant(
        is_board_lead=True, current_task_id_set=False, parent_owned_by_caller=False,
    )

    with patch("app.routers.agent_scoped.emit_event", new_callable=AsyncMock):
        with patch("app.services.dispatch.auto_dispatch_task", new_callable=AsyncMock):
            resp = await client.post(
                f"/api/v1/agent/boards/{data['board_id']}/delegate",
                json={
                    "title": "Sub",
                    "description": "Lead putting work under a worker's card",
                    "assigned_agent_id": str(data["researcher_id"]),
                    "parent_task_id": str(data["parent_id"]),
                },
                headers={"Authorization": f"Bearer {data['boss_token']}"},
            )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["parent_task_id"] == str(data["parent_id"])

    from app.models.task import Task, TaskComment
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        subtask = await s.get(Task, uuid.UUID(body["subtask_id"]))
        assert subtask.parent_task_id == data["parent_id"]
        # Foreign parent stays untouched: no block/resume on a card this agent
        # has no confirmed claim on, and no audit comment written into it.
        parent = await s.get(Task, data["parent_id"])
        assert parent.status == "in_progress"
        comments = (await s.exec(
            select(TaskComment).where(TaskComment.task_id == data["parent_id"])
        )).all()
    assert comments == [], (
        "no delegation audit comment may be written into a foreign card "
        "— only the activity event"
    )


@pytest.mark.asyncio
async def test_lead_without_active_task_and_without_parent_refuses_before_create(client, fake_redis):
    """Task f8c9cdb9, point 3: a Board Lead with no active task and no --parent
    must be refused LOUDLY BEFORE anything is created.

    Pre-fix behaviour (the orphan factory): the endpoint answered 201, wrote a
    parentless card, and only then put a `warning` string in the response — by
    which time the orphan already existed. That is how b7d29be3/70d6b417
    (2026-09-11) and 8d039889 were created.

    Asserts the refusal AND the absence of the card, counted in the DB — not
    just the status code, because "no orphan" is the actual requirement.
    """
    from app.models.task import Task
    from sqlmodel import func, select

    data = await _setup_delegate_scenario_variant(
        current_task_id_set=False, is_board_lead=True,
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        tasks_before = (await s.exec(select(func.count()).select_from(Task))).one()

    resp = await client.post(
        f"/api/v1/agent/boards/{data['board_id']}/delegate",
        json={
            "title": "Sub",
            "description": "Root delegation, no active task, no --parent",
            "assigned_agent_id": str(data["researcher_id"]),
        },
        headers={"Authorization": f"Bearer {data['boss_token']}"},
    )

    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert "no silent orphan card" in detail
    assert "--parent" in detail, (
        "The rejection must name the way out, otherwise the lead is again left "
        "without a way out (live incident 2026-08-06)"
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        tasks_after = (await s.exec(select(func.count()).select_from(Task))).one()
    assert tasks_after == tasks_before, (
        "Refusal must happen BEFORE session.add() — a card created and then "
        "merely complained about is exactly the orphan outcome the card forbids"
    )


@pytest.mark.asyncio
async def test_worker_without_active_task_still_rejects_loud(client, fake_redis):
    """Regression: a non-board-lead without an active card and without --parent
    stays rejected hard (no root fallback for workers)."""
    data = await _setup_delegate_scenario_variant(
        current_task_id_set=False, is_board_lead=False,
    )

    resp = await client.post(
        f"/api/v1/agent/boards/{data['board_id']}/delegate",
        json={
            "title": "Sub",
            "description": "Should be rejected — worker, no active task, no --parent",
            "assigned_agent_id": str(data["researcher_id"]),
        },
        headers={"Authorization": f"Bearer {data['boss_token']}"},
    )
    assert resp.status_code == 409, resp.text
