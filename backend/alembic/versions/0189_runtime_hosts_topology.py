"""Cluster UI phase 1b — runtime_hosts (multi-node membership) + runtimes.topology.

Decision (operator, 30.08.2026): so far MC does not know "one model across
several devices" — runtimes.host_id is a SINGLE UUID. The operator's GLM
cluster (alpha=head/rank0 with API, Beta=worker/rank1 headless, TP=2) shows
this concretely: Beta has 0 bound runtimes and looks like an empty device on
the Runtimes page, although it carries half of a running model.

`runtimes.host_id` STAYS the head — host_resolver stays unchanged, solo
runtimes (the vast majority) have 0 rows in the new table. Non-breaking
change: nothing in existing behaviour changes before someone actually
creates a row in runtime_hosts.

`runtime_hosts` is purely declarative (phase 1b) — no multi-host
orchestration, that deliberately comes later. `runtimes.topology` (nullable
JSON) is the TARGET side (e.g. {"nodes": 2, "tp_total": 2, "roles": [...]}),
`runtime_hosts` is the ACTUAL side (which hosts really are members).

Constraints are identical in the model (app/models/runtime_host.py) AND
here — convention from models/group.py: tests build the tables from the
model, production from the migration; only when both carry the same
constraints does the test check production behaviour.

Revision ID: 0189_runtime_hosts_topology
Revises: 0188_host_ssh_credential
"""
import sqlalchemy as sa
from alembic import op

revision = "0189_runtime_hosts_topology"
down_revision = "0188_host_ssh_credential"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runtimes", sa.Column("topology", sa.JSON(), nullable=True))

    op.create_table(
        "runtime_hosts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("runtime_id", sa.Uuid(), nullable=False),
        sa.Column("host_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("node_rank", sa.Integer(), nullable=False),
        sa.Column("endpoint_override", sa.String(length=512), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False
        ),
        sa.ForeignKeyConstraint(["runtime_id"], ["runtimes.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["host_id"], ["hosts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("runtime_id", "host_id", name="uq_runtime_hosts_runtime_host"),
        sa.UniqueConstraint("runtime_id", "node_rank", name="uq_runtime_hosts_runtime_rank"),
    )
    op.create_index("ix_runtime_hosts_runtime_id", "runtime_hosts", ["runtime_id"])
    op.create_index("ix_runtime_hosts_host_id", "runtime_hosts", ["host_id"])


def downgrade() -> None:
    op.drop_index("ix_runtime_hosts_host_id", table_name="runtime_hosts")
    op.drop_index("ix_runtime_hosts_runtime_id", table_name="runtime_hosts")
    op.drop_table("runtime_hosts")
    op.drop_column("runtimes", "topology")
