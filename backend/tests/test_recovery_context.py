"""
Tests for build_recovery_context() — rich recovery context from task comments.

TDD: tests first, implementation after.
"""

import uuid
from datetime import datetime, timedelta

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.board import Board
from app.models.task import Task, TaskComment


# ── Helper function: create comment ─────────────────────────────────


async def _create_comment(
    session: AsyncSession,
    task_id: uuid.UUID,
    comment_type: str = "progress",
    content: str = "Test comment",
    created_at: datetime | None = None,
    author_type: str = "agent",
) -> TaskComment:
    """Create a TaskComment in the DB and return it."""
    comment = TaskComment(
        id=uuid.uuid4(),
        task_id=task_id,
        author_type=author_type,
        comment_type=comment_type,
        content=content,
        created_at=created_at or datetime.utcnow(),
    )
    session.add(comment)
    await session.commit()
    await session.refresh(comment)
    return comment


# ── Helper function: board + task setup ──────────────────────────────────


async def _setup_board_and_task(
    session: AsyncSession,
    assigned_agent_id: uuid.UUID | None = None,
) -> Task:
    """Create board + task and return the task."""
    board = Board(id=uuid.uuid4(), name="Test Board", slug=f"test-{uuid.uuid4().hex[:8]}")
    session.add(board)
    await session.commit()

    task = Task(
        id=uuid.uuid4(),
        board_id=board.id,
        title="Recovery Test Task",
        assigned_agent_id=assigned_agent_id,
    )
    session.add(task)
    await session.commit()
    await session.refresh(task)
    return task


# ── Tests ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_recovery_context_returns_none_without_comments(session: AsyncSession):
    """Without comments → return None."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)
    result = await build_recovery_context(session, task)
    assert result is None


@pytest.mark.asyncio
async def test_recovery_context_includes_progress_comments(session: AsyncSession):
    """Progress comments appear under 'Latest Progress'.

    Workstream A4: `checkpoint` comments no longer exist — migration 0082
    moved them into `progress`, and new code posts `progress` via
    `mc comment progress`.
    """
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)

    now = datetime.utcnow()
    await _create_comment(session, task.id, "progress", "Schritt 1 erledigt", now - timedelta(minutes=30))
    await _create_comment(session, task.id, "progress", "Models erstellt", now - timedelta(minutes=20))
    await _create_comment(session, task.id, "progress", "Tests geschrieben", now - timedelta(minutes=10))

    result = await build_recovery_context(session, task)

    assert result is not None
    assert "Recovery" in result
    assert "Schritt 1 erledigt" in result
    assert "Models erstellt" in result
    assert "Tests geschrieben" in result
    assert "progress" in result


@pytest.mark.asyncio
async def test_recovery_context_includes_blocker(session: AsyncSession):
    """Blocker comment is shown with the BLOCKER label."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)
    await _create_comment(session, task.id, "blocker", "Warte auf API-Key")

    result = await build_recovery_context(session, task)

    assert result is not None
    assert "BLOCKER" in result
    assert "Warte auf API-Key" in result


@pytest.mark.asyncio
async def test_recovery_context_includes_feedback(session: AsyncSession):
    """Reviewer feedback is shown with the REVIEWER-FEEDBACK label."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)
    await _create_comment(session, task.id, "feedback", "Tests fehlen fuer Edge-Cases")

    result = await build_recovery_context(session, task)

    assert result is not None
    assert "REVIEWER-FEEDBACK" in result
    assert "Tests fehlen fuer Edge-Cases" in result


@pytest.mark.asyncio
async def test_recovery_context_limits_to_3_comments(session: AsyncSession):
    """10 comments → only the newest 3 appear (rework-2 PR #489: 5 -> 3,
    to make room for the higher instruction cap)."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)

    now = datetime.utcnow()
    for i in range(10):
        prefix = "OLD" if i < 7 else "NEW"
        await _create_comment(
            session,
            task.id,
            "progress",
            f"Fortschritt {prefix}-{i:02d}",
            now - timedelta(minutes=10 - i),
        )

    result = await build_recovery_context(session, task)

    assert result is not None
    # The oldest 7 (OLD-00 through OLD-06) should NOT be included
    for i in range(7):
        assert f"Fortschritt OLD-{i:02d}" not in result
    # The newest 3 (NEW-07 through NEW-09) should be included
    for i in range(7, 10):
        assert f"Fortschritt NEW-{i:02d}" in result


@pytest.mark.asyncio
async def test_recovery_context_includes_workspace_info(session: AsyncSession):
    """Agent with workspace_path → path in the result."""
    from app.services.dispatch import build_recovery_context

    agent = Agent(
        id=uuid.uuid4(),
        name="Cody",
        workspace_path="/home/henry/.openclaw/workspace-cody",
    )
    session.add(agent)
    await session.commit()

    task = await _setup_board_and_task(session, assigned_agent_id=agent.id)
    await _create_comment(session, task.id, "progress", "Arbeite am Feature")

    result = await build_recovery_context(session, task)

    assert result is not None
    assert "/home/henry/.openclaw/workspace-cody" in result
    assert "Workspace" in result


@pytest.mark.asyncio
async def test_recovery_context_ignores_message_type(session: AsyncSession):
    """Comments of type 'message' are NOT included."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)
    await _create_comment(session, task.id, "message", "Hallo, wie geht's?")  # lang-de-ok: German operator comment as data

    result = await build_recovery_context(session, task)

    # Only message comments → no recovery context
    assert result is None


@pytest.mark.asyncio
async def test_recovery_context_includes_sixth_operator_comment(session: AsyncSession):
    """W0.3: 6 operator comments before a requeue -> the 6th (newest) is in the prompt.

    Verified red against the old function beforehand (relevant_types knew neither
    `message` nor `handoff` -> all 6 dropped out completely, `result is None`).
    Also checks the mailbox hint line (DoD point 1): of 6
    operator comments only the last 3 are shown unabridged, the
    hint line must name the real number of the remaining 3.
    """
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)

    now = datetime.utcnow()
    for i in range(1, 7):
        await _create_comment(
            session,
            task.id,
            "message",
            f"Anweisung {i}: mach X statt Y",
            now - timedelta(minutes=60 - i),
            author_type="user",
        )

    result = await build_recovery_context(session, task)

    assert result is not None
    assert "Anweisung 6: mach X statt Y" in result  # lang-de-ok: German operator comment as data
    # W4 (rework PR #489): `assert "3" in result` was toothless — the "3"
    # also appears in timestamps and the task UUID, a wrong count value
    # (e.g. because of M2) would not have been noticed here. Full expected sentence.
    assert (
        f"**Postfach:** 3 weitere Anweisungen/Fortschrittseintraege nicht in "
        f"diesem Kontext -> `mc task-get {task.id}`"
    ) in result


@pytest.mark.asyncio
async def test_recovery_context_operator_comment_full_multiline_content(session: AsyncSession):
    """A multi-line operator comment arrives completely, not just line 1."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)

    multiline = (
        "Bitte zuerst die Migration pruefen.\n"  # lang-de-ok: German operator comment as data
        "Danach den Endpunkt gegen den neuen Vertrag testen.\n"  # lang-de-ok: German operator comment as data
        "Erst wenn beides gruen ist: PR aufmachen."  # lang-de-ok: German operator comment as data
    )
    await _create_comment(session, task.id, "message", multiline, author_type="user")

    result = await build_recovery_context(session, task)

    assert result is not None
    assert multiline in result


@pytest.mark.asyncio
async def test_recovery_context_single_overlong_operator_comment_gets_truncated_not_dropped(
    session: AsyncSession,
):
    """B1 (rework PR #489): the old total cap did not apply at all when exactly one
    comment was left — the loop aborted instead of
    truncating (`len(remaining) <= 1`). The reviewer measured: a single
    20000-character operator comment produced 20423 characters of recovery context.
    Fix: per-comment cap with a visible `[...gekuerzt]` marker (idiom from
    `_load_feedback()`). The comment may no longer
    come through in full, but also not vanish without trace.

    Rework-3 PR #489: with exactly one comment it is automatically
    the newest -> the cap is now OPERATOR_LEAD_LATEST_MAX_CHARS (1200), no longer
    the old uniform per-item cap (800).
    """
    from app.services.dispatch import build_recovery_context
    from app.services.task_context_builder import OPERATOR_LEAD_LATEST_MAX_CHARS

    task = await _setup_board_and_task(session)

    huge = "X" * 20_000
    await _create_comment(session, task.id, "message", huge, author_type="user")

    result = await build_recovery_context(session, task)

    assert result is not None
    # Not the full 20000-character comment lands in the context ...
    assert huge not in result
    assert len(result) < 2000
    # ... but the beginning does (comment does not vanish completely) plus a
    # visible truncation marker and a pointer to where the rest is.
    assert "X" * OPERATOR_LEAD_LATEST_MAX_CHARS in result
    assert "[...gekuerzt]" in result
    assert f"mc task-get {task.id}" in result


@pytest.mark.asyncio
async def test_recovery_context_operator_block_caps_each_comment_not_whole_block(
    session: AsyncSession,
):
    """M2 (rework PR #489): several overlong comments -> each must appear in the
    prompt (truncated), none may drop out completely. The old
    all-or-nothing let the oldest instruction vanish completely when the total
    cap was exceeded; `shown_count` still counted the
    untruncated raw list, so the mailbox line and the actually
    shown comments diverged.

    Rework-2 PR #489: with COMMENT_LIMIT=3 and PER_ITEM_MAX_CHARS=800
    3 simultaneously overlong comments always blew the total
    cap arithmetically (3 * 814 characters (cap + truncation marker) + header > 1800) —
    that was the second finding from the follow-up question to the operator.

    Rework-3 PR #489: the operator decided that the distribution
    was wrong, not the upper limit — newest comment up to 1200, older ones
    250 each. This test now verifies exactly that: the two older
    comments (oldest, middle) are truncated to OPERATOR_LEAD_OLDER_MAX_CHARS,
    the newest stays untouched (it is short anyway).
    """
    from app.services.dispatch import build_recovery_context
    from app.services.task_context_builder import OPERATOR_LEAD_OLDER_MAX_CHARS

    task = await _setup_board_and_task(session)

    now = datetime.utcnow()
    oldest = "A" * 900
    middle = "B" * 900
    newest = "C" * 30
    await _create_comment(session, task.id, "message", oldest, now - timedelta(minutes=30), author_type="user")
    await _create_comment(session, task.id, "handoff", middle, now - timedelta(minutes=20), author_type="agent")
    await _create_comment(session, task.id, "message", newest, now - timedelta(minutes=10), author_type="user")

    result = await build_recovery_context(session, task)

    assert result is not None
    # All 3 are represented (per-comment beginning), none is gone without trace —
    # that was exactly the bug B1/M2 fix.
    assert "A" * OPERATOR_LEAD_OLDER_MAX_CHARS in result
    assert "B" * OPERATOR_LEAD_OLDER_MAX_CHARS in result
    assert newest in result
    # But the overlong ones not untruncated (each is longer than the older cap).
    assert oldest not in result
    assert middle not in result
    assert result.count("[...gekuerzt]") == 2
    assert f"mc task-get {task.id}" in result
    # There is no mailbox hint any more — all 3 operator comments
    # (== total matching the filter) are actually in the prompt, only
    # truncated, not omitted.
    assert "**Postfach:**" not in result


@pytest.mark.asyncio
async def test_recovery_context_excludes_system_generated_message_and_handoff(session: AsyncSession):
    """Automatically generated system comments (author_type='system') are not
    instructions and must not appear in the operator/lead block — even
    if their comment_type happens to be 'message' or 'handoff' (e.g. the
    system handoff at the human-review transition, or the system message
    callback on subtask completion)."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)

    await _create_comment(
        session, task.id, "handoff",
        "Human-Review angefordert fuer 'X' — wartet auf den Operator (kein Agent-Reviewer dispatcht).",  # lang-de-ok: German system comment as data
        author_type="system",
    )
    await _create_comment(
        session, task.id, "message",
        "Callback: Root-Task abgeschlossen (done).",
        author_type="system",
    )
    # A real operator comment must still come through.
    await _create_comment(session, task.id, "message", "Echte Anweisung vom Operator", author_type="user")

    result = await build_recovery_context(session, task)

    assert result is not None
    assert "Human-Review angefordert" not in result
    assert "Callback: Root-Task abgeschlossen" not in result
    assert "Echte Anweisung vom Operator" in result


# ── Rework-2 PR #489: checklist (open only, max 10) + order ─────


async def _create_checklist_item(
    session: AsyncSession,
    task_id: uuid.UUID,
    title: str,
    status: str,
    sort_order: int,
):
    from app.models.checklist import TaskChecklistItem

    item = TaskChecklistItem(
        id=uuid.uuid4(), task_id=task_id, title=title, status=status, sort_order=sort_order,
    )
    session.add(item)
    await session.commit()
    return item


@pytest.mark.asyncio
async def test_recovery_context_checklist_hides_done_items(session: AsyncSession):
    """Completed checklist items do not belong in the recovery prompt — only
    open ones (pending/in_progress) are shown."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)
    await _create_checklist_item(session, task.id, "Erledigt A", "done", 0)
    await _create_checklist_item(session, task.id, "Erledigt B", "done", 1)
    await _create_checklist_item(session, task.id, "Offen C", "pending", 2)

    result = await build_recovery_context(session, task)

    assert result is not None
    assert "Erledigt A" not in result
    assert "Erledigt B" not in result
    assert "Offen C" in result
    assert "← **HIER WEITERMACHEN**" in result


@pytest.mark.asyncio
async def test_recovery_context_checklist_caps_open_items_at_10(session: AsyncSession):
    """40 checklist items, 28 of them done scattered, 12 open -> only the first
    10 open ones are shown, followed by a hint line with the real number
    of the remaining ones (2). Done items are not counted anywhere."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)

    # Every 3rd item stays open (13 positions of 40 are open -> 12 open
    # + 1 done per group of three does not fit exactly; we build it explicitly:
    # 28 done + 12 pending, done mixed in before every 3rd pending).
    order = 0
    open_count = 0
    for i in range(40):
        if i % 10 < 7:  # 7 von 10 done, 3 von 10 offen -> 28 done / 12 offen
            status = "done"
        else:
            status = "pending"
            open_count += 1
        await _create_checklist_item(session, task.id, f"Item {i:02d} ({status})", status, order)
        order += 1
    assert open_count == 12

    result = await build_recovery_context(session, task)

    assert result is not None
    assert result.count("[ ]") == 10
    assert "... und 2 weitere" in result
    assert f"mc task-get {task.id}" in result
    # DoD (rework-2 PR #489): "40 checklist entries -> context stays
    # under 2500 characters" — this scenario (checklist without comments) is
    # the exact wording of this DoD point.
    assert len(result) < 2500, f"Checklist-only context too large: {len(result)} characters"


@pytest.mark.asyncio
async def test_recovery_context_checklist_hint_names_done_count_too(session: AsyncSession):
    """B6 (rework-4 PR #489): 28 done / 12 open -> the hint line
    names both numbers, not only the hidden open ones. Before, there was not a word about
    the 28 done ones, although they were filtered out of `open_items`
    completely before any counting starts."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)

    order = 0
    for i in range(40):
        status = "done" if i % 10 < 7 else "pending"
        await _create_checklist_item(session, task.id, f"Item {i:02d}", status, order)
        order += 1

    result = await build_recovery_context(session, task)

    assert result is not None
    assert "- ... und 2 weitere offene, 28 erledigte" in result
    assert f"mc task-get {task.id}" in result


@pytest.mark.asyncio
async def test_recovery_context_checklist_hint_shows_done_even_without_hidden_open(
    session: AsyncSession,
):
    """B6: all open items fit the limit (no hidden open ones),
    but there are done items — the hint line must still appear,
    otherwise the done ones keep vanishing without trace."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)
    await _create_checklist_item(session, task.id, "Erledigt A", "done", 0)
    await _create_checklist_item(session, task.id, "Erledigt B", "done", 1)
    await _create_checklist_item(session, task.id, "Offen C", "pending", 2)

    result = await build_recovery_context(session, task)

    assert result is not None
    assert "Offen C" in result
    assert "- ... und 2 erledigte" in result
    assert "weitere offene" not in result  # keine verdeckten offenen Items


@pytest.mark.asyncio
async def test_recovery_context_checklist_hint_shows_with_zero_open_items(
    session: AsyncSession,
):
    """B6 rest (rework-5 PR #489): 12 done / 0 open items + a
    progress comment. `shown_items` is empty (no open items), so
    the hint line used to hang completely in the dead `if shown_items:` branch
    and never appeared, although `done_count` == 12. The line must also appear with
    zero open items."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)
    for i in range(12):
        await _create_checklist_item(session, task.id, f"Erledigt {i:02d}", "done", i)
    await _create_comment(session, task.id, "progress", "Alles erledigt")

    result = await build_recovery_context(session, task)

    assert result is not None
    assert "erledigte" in result
    assert f"mc task-get {task.id}" in result


@pytest.mark.asyncio
async def test_recovery_context_only_done_items_no_comments_not_none(
    session: AsyncSession,
):
    """B6 rest (rework-5 PR #489): 8 done / 0 open items, no
    comments. The old early return (`if not comments and not open_items
    and not operator_comments: return None`) does not know `done_count` and
    returned `None` here — complete recovery-context loss for a
    card that has only done items."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)
    for i in range(8):
        await _create_checklist_item(session, task.id, f"Erledigt {i:02d}", "done", i)

    result = await build_recovery_context(session, task)

    assert result is not None
    assert "erledigte" in result
    assert f"mc task-get {task.id}" in result


@pytest.mark.asyncio
async def test_recovery_context_progress_snippet_marks_truncation_over_180_chars(
    session: AsyncSession,
):
    """B7 (rework-4 PR #489): the progress block used to truncate to
    line 1 + 180 characters, without a marker — literally the same bug as in the
    instruction block, just one line deeper. Now a truncated
    entry gets the same visible marker plus pointer."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)

    long_line = "Y" * 250
    await _create_comment(session, task.id, "progress", long_line)

    result = await build_recovery_context(session, task)

    assert result is not None
    assert "Y" * 180 in result
    assert long_line not in result
    assert "[...gekuerzt]" in result
    assert f"mc task-get {task.id}" in result


@pytest.mark.asyncio
async def test_recovery_context_progress_snippet_marks_truncation_on_multiline(
    session: AsyncSession,
):
    """B7: silently cutting off following lines too (line 1 is short,
    but there is a line 2+) is truncation and must be visible."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)

    multiline = "Kurze erste Zeile.\nZweite Zeile mit weiterem Kontext."
    await _create_comment(session, task.id, "progress", multiline)

    result = await build_recovery_context(session, task)

    assert result is not None
    assert "Kurze erste Zeile." in result
    assert "Zweite Zeile mit weiterem Kontext." not in result
    assert "[...gekuerzt]" in result
    assert f"mc task-get {task.id}" in result


@pytest.mark.asyncio
async def test_recovery_context_progress_snippet_no_marker_when_short(session: AsyncSession):
    """B7 control test: a short single-line progress comment stays as
    it is — no marker if nothing was truncated."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)
    await _create_comment(session, task.id, "progress", "Kurzer Status.")

    result = await build_recovery_context(session, task)

    assert result is not None
    assert "Kurzer Status." in result
    assert "[...gekuerzt]" not in result


@pytest.mark.asyncio
async def test_recovery_context_block_order_instructions_checklist_progress(session: AsyncSession):
    """Rework-2 PR #489, scope point 4: order in the recovery context
    is instructions -> checklist -> progress. What the agent should do
    stands at the top."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)
    await _create_checklist_item(session, task.id, "Offener Schritt", "pending", 0)
    await _create_comment(session, task.id, "progress", "Fortschritt geleistet")
    await _create_comment(session, task.id, "message", "Mach X statt Y", author_type="user")

    result = await build_recovery_context(session, task)

    assert result is not None
    idx_instructions = result.index("### Operator-/Lead-Anweisungen")
    idx_checklist = result.index("### Deine Checkliste")
    idx_progress = result.index("### Letzter Fortschritt")
    assert idx_instructions < idx_checklist < idx_progress


@pytest.mark.asyncio
async def test_recovery_context_typical_multipart_instruction_survives_complete(
    session: AsyncSession,
):
    """Rework-2 PR #489: a typical multi-part instruction (6 short
    numbered steps, here ~740 characters) arrives completely, not just
    step 1 + half of step 2 as with the old 180/250-character cap.

    Rework-3 PR #489: as the only (= newest) comment it is
    under OPERATOR_LEAD_LATEST_MAX_CHARS (1200) instead of the earlier
    uniform per-item cap (800) — so it stays untouched."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)

    steps = "\n".join(
        f"{i}. " + ("Detail zu Schritt " + str(i) + " ") * 6 for i in range(1, 7)
    ).rstrip()  # build_recovery_context strips comment content before rendering it
    assert len(steps) < 800, f"Fixture too long for the test: {len(steps)}"
    await _create_comment(session, task.id, "message", steps, author_type="user")

    result = await build_recovery_context(session, task)

    assert result is not None
    assert steps in result
    assert "[...gekuerzt]" not in result


@pytest.mark.asyncio
async def test_recovery_context_overlong_2000_char_instruction_capped_at_1200_with_pointer(
    session: AsyncSession,
):
    """DoD (rework-3 PR #489, corrected compared with the original
    card): the point 'a 2000-character instruction arrives completely' was
    mathematically impossible as soon as a per-item cap exists. The corrected
    wording: a 2000-character instruction with six numbered steps
    arrives with its first 1200 characters (as the only comment it is
    automatically the newest -> OPERATOR_LEAD_LATEST_MAX_CHARS), followed by the
    `[...gekuerzt]` marker AND an explicit pointer to where the rest
    is (`mc task-get <id>`). Truncated is fine, silently
    truncated is not."""
    from app.services.dispatch import build_recovery_context
    from app.services.task_context_builder import OPERATOR_LEAD_LATEST_MAX_CHARS

    task = await _setup_board_and_task(session)

    six_steps = "\n".join(f"{i}. " + ("Schritt-Detail " * 30) for i in range(1, 7))
    assert len(six_steps) >= 2000, f"Fixture zu kurz: {len(six_steps)}"
    await _create_comment(session, task.id, "message", six_steps, author_type="user")

    result = await build_recovery_context(session, task)

    assert result is not None
    assert six_steps not in result
    assert six_steps[:OPERATOR_LEAD_LATEST_MAX_CHARS] in result
    assert "[...gekuerzt]" in result
    assert f"mc task-get {task.id}" in result


@pytest.mark.asyncio
async def test_recovery_context_heavy_scenario_measured_for_pr_text(session: AsyncSession):
    """Scope point 5 / DoD 'measured value in the PR text' (rework-2 PR #489):
    hard scenario — 40 checklist entries (12 of them open), 5
    progress comments (only the newest 3 are rendered), 3
    operator/lead instructions at the per-item cap.

    Rework-3 PR #489 (resolution of the follow-up question from thread 8a913a45):
    the same 800 cap for all three comments was the mistake — 3 x 800
    = 2400 raw characters against the 1800 total cap could never add up, the
    total cap therefore applied structurally always instead of as a safety net. The
    operator decided: not the upper limit was wrong, but the
    distribution — newest comment up to OPERATOR_LEAD_LATEST_MAX_CHARS
    (1200), the two older ones OPERATOR_LEAD_OLDER_MAX_CHARS (250) each. In
    this fixture the two older instructions (~840 raw characters)
    are clearly longer than their 250 cap and are truncated, the newest
    (~840 characters) stays complete under its 1200 cap.
    Measured value after the fix: 2678 characters (before, with the same
    800 cap for all three: ~2900 characters) — clearly under the old,
    uncapped behaviour, which with a single overlong comment
    alone could reach >20000 characters."""
    from app.services.dispatch import build_recovery_context

    task = await _setup_board_and_task(session)

    order = 0
    for i in range(40):
        status = "done" if i % 10 < 7 else "pending"
        await _create_checklist_item(session, task.id, f"Item {i:02d}", status, order)
        order += 1

    now = datetime.utcnow()
    for i in range(5):
        await _create_comment(
            session, task.id, "progress",
            f"Fortschritt {i:02d}: einiges an Arbeit erledigt, Details siehe Commit-Historie.",
            now - timedelta(minutes=50 - i * 10),
        )

    for i in range(3):
        await _create_comment(
            session, task.id, "message",
            ("Schritt " + str(i + 1) + "-Anweisung: ") * 40,
            now - timedelta(minutes=20 - i * 5),
            author_type="user",
        )

    result = await build_recovery_context(session, task)

    assert result is not None
    # Regression guard: clearly under the old uncapped
    # behaviour (a single overlong comment alone could previously
    # yield >20000 characters). Measured value after the uneven distribution
    # (rework-3 PR #489, see PR text): 2678 characters — limit with some
    # buffer instead of exactly at the measured value, so the test does not
    # flicker at every decimal deviation.
    assert len(result) < 2900, f"Heavy-scenario context too large: {len(result)} characters"
    assert "[...gekuerzt]" in result
    # Log the measured value for the PR text.
    print(f"\n[Rework-3 PR #489] Heavy-scenario recovery context: {len(result)} characters")


@pytest.mark.asyncio
async def test_agent_dispatch_config_defaults(session: AsyncSession):
    """dispatch_config defaults to empty dict."""
    agent = Agent(name="TestAgent")
    session.add(agent)
    await session.flush()

    loaded = await session.get(Agent, agent.id)
    assert loaded.dispatch_config == {}


# ── Tests for _get_agent_timeout ─────────────────────────────────────


def test_get_agent_timeout_returns_default():
    """Without dispatch_config, the global default is returned."""
    from app.services.task_runner import _get_agent_timeout

    agent = Agent(name="TestAgent")
    assert _get_agent_timeout(agent, "stale_progress_minutes", 30) == 30


def test_get_agent_timeout_returns_agent_value():
    """With dispatch_config, the agent value is returned."""
    from app.services.task_runner import _get_agent_timeout

    agent = Agent(name="Cody", dispatch_config={"stale_progress_minutes": 45})
    assert _get_agent_timeout(agent, "stale_progress_minutes", 30) == 45


def test_get_agent_timeout_falls_back_on_missing_key():
    """Missing key in dispatch_config falls back to the default."""
    from app.services.task_runner import _get_agent_timeout

    agent = Agent(name="Cody", dispatch_config={"stale_progress_minutes": 45})
    assert _get_agent_timeout(agent, "ack_timeout_minutes", 10) == 10
