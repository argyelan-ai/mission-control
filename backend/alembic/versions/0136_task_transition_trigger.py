"""Task status transition trigger — cast the invariant from the original instance into code.

`enforce_task_transition` existed so far ONLY in the original instance's DB
(created by hand, in no migration) — fresh installs ran without the invariant.
Because of that, the adversarial review 2026-07-04 found a fix that would have
worked on fresh installs but crashed on the original instance (done→inbox).
From now on all installations have the same transition matrix.

Idempotent: CREATE OR REPLACE + DROP TRIGGER IF EXISTS — a no-op equivalent
on the original instance, a fresh creation on fresh installs.

Revision ID: 0136
Revises: 0135
"""
from alembic import op

revision = "0136"
down_revision = "0135"
branch_labels = None
depends_on = None

# 1:1 copy of the live definition (pg_get_functiondef, 2026-07-04).
_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION public.validate_task_transition()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
BEGIN
    IF OLD.status = NEW.status THEN RETURN NEW; END IF;

    IF NOT (
        (OLD.status = 'inbox'        AND NEW.status IN ('in_progress', 'blocked'))
        OR (OLD.status = 'in_progress' AND NEW.status IN ('review', 'done', 'blocked', 'inbox', 'failed'))
        OR (OLD.status = 'review'      AND NEW.status IN ('done', 'in_progress', 'inbox', 'blocked', 'failed', 'user_test'))
        OR (OLD.status = 'user_test'   AND NEW.status IN ('done', 'in_progress', 'review'))
        OR (OLD.status = 'blocked'     AND NEW.status IN ('inbox', 'in_progress', 'failed'))
        OR (OLD.status = 'failed'      AND NEW.status IN ('inbox'))
        OR (OLD.status = 'done'        AND NEW.status IN ('in_progress'))
        OR (OLD.status = 'aborted'     AND NEW.status IN ('in_progress', 'inbox'))
    ) THEN
        RAISE EXCEPTION 'Invalid task transition: % -> %', OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;

    RETURN NEW;
END;
$function$
"""

_TRIGGER_SQL = """
CREATE TRIGGER enforce_task_transition
BEFORE UPDATE OF status ON public.tasks
FOR EACH ROW EXECUTE FUNCTION validate_task_transition()
"""


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return  # plpgsql trigger — MC runs in production only on Postgres
    op.execute(_FUNCTION_SQL)
    op.execute("DROP TRIGGER IF EXISTS enforce_task_transition ON public.tasks")
    op.execute(_TRIGGER_SQL)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.execute("DROP TRIGGER IF EXISTS enforce_task_transition ON public.tasks")
    op.execute("DROP FUNCTION IF EXISTS public.validate_task_transition()")
