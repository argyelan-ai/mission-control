"""Explicit PR reference field on task (task dd4bf92c, 2026-09-13).

Lead decision (option B) for "review cards get a prepared working folder":
so far the PR number for a review card was found by searching TaskComments
for the marker "PR erstellt:" (agent_git.py, pitfall H). But this marker is
only written automatically for `project_id`-based tasks
(`handle_review_pr_creation`) — registry repo tasks (`task.repo_id`, ADR-052,
the path this board uses for code tasks) do not get it, because there the
developer pushes/creates the PR themselves. Extending the heuristic there
makes it broader rather than more reliable — the honest answer is an
explicit field.

`pr_number`/`pr_url`: additive, NULLABLE, no backfill (there is no reliable
source for existing rows — that is exactly the point). Empty stays empty
until a writer (handle_review_pr_creation or the agent PATCH to
status=review) sets the value explicitly. The existing "PR erstellt:"
comment contract stays untouched and in service for its existing readers
(_merge_pr_if_exists, handle_done_pr_merge).

Deliberately NOT `0197` (the next free number when this migration was
written): `0197_task_hold_reason` is reserved in PR #533 (C2), not yet on
main. `0198` deliberately hangs directly off `0196_runtime_supports_
vision` to avoid a name conflict — if #533 is merged first, rebasing
`down_revision` onto `0197_task_hold_reason` is the normal, expected step
(Alembic merge of two branches from the same head), not a collision of two
revisions with the same name.

Revision ID: 0200_task_pr_reference
Revises: 0199_context_tokens_nullable
"""
import sqlalchemy as sa
from alembic import op

revision = "0200_task_pr_reference"
down_revision = "0199_context_tokens_nullable"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("pr_number", sa.Integer(), nullable=True))
    op.add_column("tasks", sa.Column("pr_url", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("tasks", "pr_url")
    op.drop_column("tasks", "pr_number")
