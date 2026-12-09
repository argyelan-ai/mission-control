"""hosts.ssh_credential_id — Vault-backed SSH key for Auto-Onboarding (Phase 2).

Decision (operator, 30.08.2026): "the user enters IP + username + password, MC
does the rest itself" — the generated Ed25519 key is stored as a credential
(credential_type='ssh_key') in the existing Fernet vault (models/credential.py,
NO new crypto); this column wires a host to it. ssh_key_path stays usable
unchanged for older hosts — services/runtime_manager._ssh_run tries the
credential first and falls back to ssh_key_path otherwise.

ON DELETE SET NULL (not CASCADE): a deleted credential must not take a host
down with it — the host stays, it only loses its automatic access
(exactly the same argument as 0187 for host_pairing_codes.host_id).

Revision ID: 0188_host_ssh_credential
Revises: 0187_pairing_fk_set_null
"""
import sqlalchemy as sa
from alembic import op

revision = "0188_host_ssh_credential"
down_revision = "0187_pairing_fk_set_null"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("hosts", sa.Column("ssh_credential_id", sa.Uuid(), nullable=True))
    op.create_index("ix_hosts_ssh_credential_id", "hosts", ["ssh_credential_id"])
    op.create_foreign_key(
        "hosts_ssh_credential_id_fkey",
        "hosts",
        "credentials",
        ["ssh_credential_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("hosts_ssh_credential_id_fkey", "hosts", type_="foreignkey")
    op.drop_index("ix_hosts_ssh_credential_id", table_name="hosts")
    op.drop_column("hosts", "ssh_credential_id")
