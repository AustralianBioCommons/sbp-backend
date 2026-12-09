"""Add backend attribution to health incidents without changing existing scopes."""

import sqlalchemy as sa

from alembic import op

revision = "c7d4e9a126b0"
down_revision = "abe9d620e419"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing incidents stay unscoped until collection and queries are backend-aware.
    with op.batch_alter_table("system_status_incidents") as batch:
        batch.add_column(sa.Column("backend_id", sa.UUID(), nullable=True))
        batch.create_foreign_key(
            "fk_system_status_incidents_backend_id_compute_backend",
            "compute_backend",
            ["backend_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        batch.create_index(
            "ix_system_status_incidents_backend_component_started_at",
            ["backend_id", "component", "started_at"],
        )


def downgrade() -> None:
    with op.batch_alter_table("system_status_incidents") as batch:
        batch.drop_index("ix_system_status_incidents_backend_component_started_at")
        batch.drop_constraint(
            "fk_system_status_incidents_backend_id_compute_backend", type_="foreignkey"
        )
        batch.drop_column("backend_id")
