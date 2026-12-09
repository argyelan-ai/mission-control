"""ADR gate (2026-09-16): a PR that changes a decision document must
not be merged without explicit operator approval of the ADR *text*.

Incident PR #602: `docs/decisions/084-omp-acp-harness-property.md` (replaces
ADR-081) was closed by squash merge on the strength of a green *code* verdict
while the approval of the *text* was still pending. The PR carried zero
reviews — nothing in the system recorded that the text was ever approved. The
rule existed only as prose in the handbook.

Sabotage in BOTH directions:
  - forbidden case (ADR changed, no approval)        → 409, status stays review
  - allowed case (code only in the PR)               → status becomes done
  - allowed case (ADR text approved)                 → status becomes done
  - approval is invalidated by a text change         → 409 again

The mutation guard at the end pins down the core condition: the approval hangs on the
digest of the text, not on the mere existence of some approval.
"""

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import generate_agent_token
from app.models.agent import Agent
from app.models.approval import Approval
from app.models.board import Board, Project
from app.models.task import Task, TaskComment
from app.services.adr_gate import (
    ADR_GATE_ACTION_TYPE,
    AdrGateBlocked,
    adr_digest,
    evaluate_adr_gate,
    guard_adr_merge,
    pr_number_for_task,
)

from tests.conftest import test_engine

# ── Fixtures / Helfer ────────────────────────────────────────────────────

ADR_CANDIDATE = "docs/decisions/084-omp-acp-harness-property.md"
ADR_BODY_V1 = "# ADR-084 — ACP as a property of the omp harness\n\nVersion 1.\n"
ADR_BODY_V2 = "# ADR-084 — ACP as a property of the omp harness\n\nVersion 2.\n"
CODE_PATH = "backend/app/services/git_service.py"


async def _mk(objs: list):
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        for o in objs:
            s.add(o)
        await s.commit()
        for o in objs:
            await s.refresh(o)


async def _board_project(board_id) -> Project:
    project = Project(
        id=uuid.uuid4(),
        board_id=board_id,
        name=f"Proj-{uuid.uuid4().hex[:5]}",
        github_repo_name="argyelan-ai/mission-control",
        github_repo_url="https://github.com/argyelan-ai/mission-control.git",
    )
    await _mk([project])
    return project


async def _card(board_id, project_id, *, pr_number: int = 602) -> Task:
    task = Task(
        id=uuid.uuid4(),
        board_id=board_id,
        project_id=project_id,
        title="ADR-084 einfuehren",
        status="review",
        pr_number=pr_number,
    )
    await _mk([task])
    return task


# GitHub returns `gh pr view --json files` at EXACTLY 100 entries — measured on
# 2026-09-16 against PR #537 (126 files). The fake reproduces this cap,
# otherwise the truncation bypass would not be reproducible in the test.
GH_PR_VIEW_FILE_CAP = 100


def _gh(
    files: dict[str, str | None],
    head: str = "headsha123",
    *,
    previous: dict[str, str] | None = None,
    page_size: int = 100,
):
    """Fake `_run_cmd`: serves the three `gh` forms the gate uses.

    `files` maps changed path → content at the PR head (None = deleted), in
    insertion order; `previous` maps head path → path before a
    rename.

    Served:
      - `gh pr view <n> --json files` — capped at GH_PR_VIEW_FILE_CAP, like
        the real `gh`.
      - `gh api repos/<repo>/pulls/<n>/files?per_page=&page=` — page by page,
        `[]` after the last page.
      - `gh api repos/<repo>/pulls/<n>` — metadata (`head.sha`).
      - `gh api repos/<repo>/contents/<pfad>?ref=` — file content.
    """
    import json

    rename_map = previous or {}
    head_paths = list(files)

    def _file_entry(path: str) -> dict:
        return {
            "filename": path,
            "status": "renamed" if path in rename_map else "modified",
            "previous_filename": rename_map.get(path),
        }

    async def run_cmd(*args, **kwargs):
        if args[:3] == ("gh", "pr", "view"):
            capped = head_paths[:GH_PR_VIEW_FILE_CAP]
            return json.dumps(
                {
                    "headRefOid": head,
                    "files": [{"path": p} for p in capped],
                }
            )
        if args[:2] == ("gh", "api"):
            target = args[2]
            for path, content in files.items():
                if f"contents/{path}?" in target:
                    if content is None:
                        raise RuntimeError(f"gh: Not Found ({path})")
                    return content
            if "/files" in target and "/pulls/" in target:
                import re

                match = re.search(r"[?&]page=(\d+)", target)
                page = int(match.group(1)) if match else 1
                start = (page - 1) * page_size
                window = head_paths[start : start + page_size]
                return json.dumps([_file_entry(p) for p in window])
            if "/pulls/" in target:
                return json.dumps(
                    {
                        "changed_files": len(head_paths),
                        "head": {"sha": head},
                        "base": {"sha": "basesha456"},
                    }
                )
            raise RuntimeError(f"gh: Not Found ({target})")
        raise AssertionError(f"unerwarteter gh-Aufruf: {args}")

    return run_cmd


async def _guard(task, run_cmd):
    """Calls the guard with an injected `gh` stand-in (no network)."""
    with patch(
        "app.services.git_service.git_service._run_cmd", new=run_cmd,
    ):
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            fresh = await s.get(Task, task.id)
            await guard_adr_merge(s, fresh, board_id=task.board_id)


async def _approve(task, digest: str):
    await _mk([
        Approval(
            id=uuid.uuid4(),
            board_id=task.board_id,
            task_id=task.id,
            action_type=ADR_GATE_ACTION_TYPE,
            description="ADR-Freigabe",
            payload={"digest": digest},
            status="approved",
        )
    ])


async def _seed_pair():
    board = Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    await _mk([board])
    project = await _board_project(board.id)
    task = await _card(board.id, project.id)
    return board, task


# ── Verbotener Fall ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_adr_change_without_approval_is_rejected(fake_redis):
    """The incident itself: the PR changes a decision document, there is
    no approval → 409 instead of merge, and a resolvable record is created."""
    _board, task = await _seed_pair()

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await _guard(task, _gh({ADR_CANDIDATE: ADR_BODY_V1, CODE_PATH: "x = 1\n"}))

    assert exc.value.status_code == 409
    assert "ADR-084" in exc.value.detail

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        pending = (
            await s.exec(
                select(Approval).where(
                    Approval.task_id == task.id,
                    Approval.action_type == ADR_GATE_ACTION_TYPE,
                )
            )
        ).all()
        fresh = await s.get(Task, task.id)

    assert len(pending) == 1, "the block must leave a resolvable approval behind"
    assert pending[0].status == "pending"
    assert pending[0].payload["digest"] == adr_digest([(ADR_CANDIDATE, ADR_BODY_V1)])
    assert fresh.status == "review", "the status must not jump to done"
    # The approval must name what is being approved — not just "a PR".
    assert pending[0].payload["documents"] == [ADR_CANDIDATE]


# ── Erlaubte Faelle ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_code_only_pr_passes(fake_redis):
    """Pure code PR: no decision document touched → no block.

    Without this direction the guard would be a blanket blocker for every merge.
    """
    _board, task = await _seed_pair()

    await _guard(task, _gh({CODE_PATH: "x = 1\n", "backend/README.md": "# hi\n"}))

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        approvals = (
            await s.exec(select(Approval).where(Approval.task_id == task.id))
        ).all()
    assert approvals == [], "a code PR must not request an ADR approval"


@pytest.mark.asyncio
async def test_adr_change_with_approved_text_passes(fake_redis):
    """Approved text → merge allowed; the guard returns without an exception."""
    _board, task = await _seed_pair()
    await _approve(task, adr_digest([(ADR_CANDIDATE, ADR_BODY_V1)]))

    await _guard(task, _gh({ADR_CANDIDATE: ADR_BODY_V1}))


@pytest.mark.asyncio
async def test_adr_deletion_needs_approval_too(fake_redis):
    """A deleted decision document is just as decision-relevant
    as a new one — the guard must not walk past it."""
    _board, task = await _seed_pair()

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await _guard(task, _gh({ADR_CANDIDATE: None}))
    assert exc.value.status_code == 409


# ── Invalidation: approval applies to the TEXT, not to the PR ────────────


@pytest.mark.asyncio
async def test_editing_the_adr_after_approval_invalidates_it(fake_redis):
    """Core condition: change the text after approval → blocked again.

    Otherwise "get it approved, then rewrite it" would be a one-line bypass.
    """
    _board, task = await _seed_pair()
    await _approve(task, adr_digest([(ADR_CANDIDATE, ADR_BODY_V1)]))
    await _guard(task, _gh({ADR_CANDIDATE: ADR_BODY_V1}))  # deckt Fassung 1 ab

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await _guard(task, _gh({ADR_CANDIDATE: ADR_BODY_V2}))
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_approval_for_a_different_task_does_not_unlock_this_one(fake_redis):
    """An approval is bound to the card: a foreign approval with the
    same digest must not open this merge."""
    _board, task = await _seed_pair()

    other = await _seed_pair()
    await _approve(other[1], adr_digest([(ADR_CANDIDATE, ADR_BODY_V1)]))

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await _guard(task, _gh({ADR_CANDIDATE: ADR_BODY_V1}))
    assert exc.value.status_code == 409


# ── Mutation guards: if a condition drops out, the guard becomes toothless ─


@pytest.mark.asyncio
async def test_mutation_guard_digest_is_content_bound(fake_redis):
    """If you mutate the digest to "any digest", the guard is toothless.

    The test pins that two different texts yield different
    digests — the condition on which `test_editing_the_adr_...` depends.
    """
    assert adr_digest([(ADR_CANDIDATE, ADR_BODY_V1)]) != adr_digest(
        [(ADR_CANDIDATE, ADR_BODY_V2)]
    )
    # The order of the files must not change the digest (otherwise
    # the approval would depend on the file list of the GitHub API).
    a = adr_digest([(ADR_CANDIDATE, ADR_BODY_V1), (CODE_PATH, "y\n")])
    b = adr_digest([(CODE_PATH, "y\n"), (ADR_CANDIDATE, ADR_BODY_V1)])
    assert a == b


@pytest.mark.asyncio
async def test_mutation_guard_verdict_never_silently_passes(fake_redis):
    """The verdict path must not swallow: a detected ADR change without
    approval raises — even if creating the approval itself fails."""
    board = Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    await _mk([board])
    task = await _card(board.id, None)

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        with patch(
            "app.services.autonomy.enforce_autonomy",
            new=AsyncMock(side_effect=RuntimeError("DB weg")),
        ):
            with pytest.raises(AdrGateBlocked):
                await evaluate_adr_gate(
                    s,
                    [(ADR_CANDIDATE, ADR_BODY_V1)],
                    repo_full_name="argyelan-ai/mission-control",
                    pr_number=602,
                    task_id=task.id,
                )


@pytest.mark.asyncio
async def test_unreachable_gh_passes_loudly_not_silently(fake_redis):
    """If `gh` is unreachable, the merge must not block the whole board
    completion — but the run must be visible as an event,
    so that "no ADR" stays distinguishable from "never checked"."""
    _board, task = await _seed_pair()

    async def broken(*args, **kwargs):
        raise RuntimeError("gh: not authenticated")

    with patch("app.services.activity.emit_event", new_callable=AsyncMock) as emit:
        await _guard(task, broken)

    assert emit.await_count == 1
    assert emit.await_args.args[1] == "adr_gate_check_unavailable"


# ── PR-Ermittlung ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pr_number_prefers_field_then_falls_back_to_comment(fake_redis):
    """The card carries the PR number in the field; if it is missing, the same
    comment marker that the merge helpers use applies (Pitfall H)."""
    board = Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    await _mk([board])
    from_field = await _card(board.id, None, pr_number=148)

    legacy = await _card(board.id, None, pr_number=None)
    await _mk([
        TaskComment(
            id=uuid.uuid4(),
            task_id=legacy.id,
            author_type="system",
            comment_type="progress",
            content="**PR erstellt:** https://github.com/argyelan-ai/mission-control/pull/537",
        )
    ])
    no_pr = await _card(board.id, None, pr_number=None)

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await pr_number_for_task(s, await s.get(Task, from_field.id)) == 148
        assert await pr_number_for_task(s, await s.get(Task, legacy.id)) == 537
        assert await pr_number_for_task(s, await s.get(Task, no_pr.id)) is None


@pytest.mark.asyncio
async def test_card_without_project_is_out_of_scope(fake_redis):
    """Card without a project → no merge path → no block, no gh call."""
    board = Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    await _mk([board])
    task = await _card(board.id, None, pr_number=602)

    async def forbidden(*args, **kwargs):
        raise AssertionError("no gh call may happen without a project")

    await _guard(task, forbidden)


# ── The guard sits before the commit, not in the swallowing merge block ─


@pytest.mark.asyncio
async def test_agent_patch_done_is_blocked_before_the_status_commits(client, fake_redis):
    """End to end on the PATCH path: the agent sets done on a card with
    ADR PR → 409 AND the status stays review.

    That is the actual requirement: a rejection that secretly
    changes the state anyway is not a rejection.
    """
    board = Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    await _mk([board])
    project = await _board_project(board.id)
    task = await _card(board.id, project.id)

    token, token_hash = generate_agent_token()
    agent = Agent(
        id=uuid.uuid4(),
        name=f"Reviewer-{uuid.uuid4().hex[:5]}",
        board_id=board.id,
        agent_token_hash=token_hash,
        scopes=["tasks:read", "tasks:write"],
        role="reviewer",
        provision_status="provisioned",
    )
    await _mk([agent])

    with patch(
        "app.services.git_service.git_service._run_cmd",
        new=_gh({ADR_CANDIDATE: ADR_BODY_V1}),
    ):
        response = await client.patch(
            f"/api/v1/agent/boards/{board.id}/tasks/{task.id}",
            json={"status": "done"},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 409, response.text
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        fresh = await s.get(Task, task.id)
    assert fresh.status == "review", "409 must not have set the status already"


# ── Reviewer findings: the bypasses the unit level does not see ──────────
#
# All tests here run via `guard_adr_merge` (or the PATCH endpoint),
# NOT via `is_decision_doc`. That was exactly the reviewer's finding: the docstring
# promised a property that only the unit level held.


ADR_ELSEWHERE = "notes/decision.md"
ADR_ELSEWHERE_BODY = "# ADR-085 — Decision outside the folder\n\nText.\n"
ADR_STRIPPED_BODY = "# Rueckblick ARCHIV-084\n\nDie Ueberschrift ist weg.\n"


@pytest.mark.asyncio
async def test_missing_head_sha_passes_loudly_not_silently(fake_redis):
    """No `head.sha` in the metadata response: without a ref EVERY file is
    skipped and the document on a non-ADR path would be invisible.

    The same class of error as the finding — a silent pass. The test
    pins that the check fails loudly instead: warning + event."""
    _board, task = await _seed_pair()

    import json

    async def gh_without_sha(*args, **kwargs):
        target = args[2]
        if "/files" in target:
            return json.dumps([{"filename": ADR_ELSEWHERE, "previous_filename": None}])
        if "/pulls/" in target:
            return json.dumps({"changed_files": 1})  # no head.sha
        raise AssertionError(f"unerwarteter gh-Aufruf: {args}")

    with patch(
        "app.services.activity.emit_event", new_callable=AsyncMock,
    ) as emit:
        await _guard(task, gh_without_sha)

    assert emit.await_count == 1
    assert emit.await_args.args[1] == "adr_gate_check_unavailable"


@pytest.mark.asyncio
async def test_adr_outside_the_decision_dir_is_blocked(fake_redis):
    """Reviewer A: a PR that creates ONLY `notes/decision.md` with `# ADR-085`.

    The path prefilter let it through unchecked — although the content carries the
    signature, so it is exactly what the gate is meant to protect."""
    _board, task = await _seed_pair()

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await _guard(task, _gh({ADR_ELSEWHERE: ADR_ELSEWHERE_BODY}))

    assert exc.value.status_code == 409
    assert "ADR-085" in exc.value.detail

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        pending = (
            await s.exec(
                select(Approval).where(
                    Approval.task_id == task.id,
                    Approval.action_type == ADR_GATE_ACTION_TYPE,
                )
            )
        ).all()
    assert len(pending) == 1
    assert pending[0].payload["documents"] == [ADR_ELSEWHERE]
    assert pending[0].payload["digest"] == adr_digest([(ADR_ELSEWHERE, ADR_ELSEWHERE_BODY)])


@pytest.mark.asyncio
async def test_adr_past_the_hundred_file_cap_is_blocked(fake_redis):
    """A2: `gh pr view --json files` caps at 100 entries (measured on 2026-09-16
    against PR #537: 126 files in the PR, 100 returned).

    An ADR beyond position 100 was thereby invisible — a PR can bypass
    the gate by hiding it in a large commit."""
    _board, task = await _seed_pair()

    files: dict[str, str | None] = {
        f"backend/app/services/mod_{i:03d}.py": f"x = {i}\n" for i in range(105)
    }
    files[ADR_CANDIDATE] = ADR_BODY_V1
    assert list(files).index(ADR_CANDIDATE) >= GH_PR_VIEW_FILE_CAP, (
        "the ADR must lie beyond the cap, otherwise the test checks nothing"
    )

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await _guard(task, _gh(files))
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_stripped_adr_heading_is_still_a_decision_change(fake_redis):
    """Reviewer B: taking the first heading out of the `# ADR-NNN` form makes the
    document invisible to the gate.

    Loss of the signature on a known ADR path counts like a deletion:
    whoever rewrites a decision must also get it approved."""
    _board, task = await _seed_pair()

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await _guard(task, _gh({ADR_CANDIDATE: ADR_STRIPPED_BODY}))

    assert exc.value.status_code == 409
    assert ADR_CANDIDATE in exc.value.detail


@pytest.mark.asyncio
async def test_approval_of_the_original_text_does_not_unlock_the_stripped_one(fake_redis):
    """The approval hangs on the TEXT, not on the path: whoever rewrites the approved text
    afterwards (here: heading removed) needs a new one."""
    _board, task = await _seed_pair()
    await _approve(task, adr_digest([(ADR_CANDIDATE, ADR_BODY_V1)]))
    await _guard(task, _gh({ADR_CANDIDATE: ADR_BODY_V1}))  # deckt Fassung 1 ab

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await _guard(task, _gh({ADR_CANDIDATE: ADR_STRIPPED_BODY}))
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_adr_renamed_out_of_the_dir_without_its_heading_is_blocked(fake_redis):
    """Rename + signature strip in one go: the head path is no longer an
    ADR path and carries no signature — what stays visible is the rename
    (`previous_filename`) from the same API response."""
    _board, task = await _seed_pair()
    moved = "notes/archive-084.md"

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await _guard(
            task,
            _gh({moved: ADR_STRIPPED_BODY}, previous={moved: ADR_CANDIDATE}),
        )
    assert exc.value.status_code == 409
