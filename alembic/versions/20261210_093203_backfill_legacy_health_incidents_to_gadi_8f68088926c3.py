"""Backfill legacy health incidents to Gadi"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "8f68088926c3"
down_revision = "c7d4e9a126b0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    incidents = sa.table(
        "system_status_incidents",
        sa.column("backend_id", sa.UUID()),
        sa.column("component", sa.Text()),
    )
    backends = sa.table(
        "compute_backend",
        sa.column("id", sa.UUID()),
        sa.column("name", sa.Enum("gadi", "setonix", name="compute_backend_name")),
    )
    legacy = sa.and_(
        incidents.c.backend_id.is_(None),
        incidents.c.component.in_(["seqera_compute_env", "seqera_tower_agent"]),
    )
    if not connection.scalar(sa.select(sa.exists().where(legacy))):
        return

    gadi_id = connection.scalar(sa.select(backends.c.id).where(backends.c.name == "gadi"))
    if gadi_id is None:
        raise RuntimeError("Gadi backend is required to attribute legacy compute/agent incidents")
    connection.execute(incidents.update().where(legacy).values(backend_id=gadi_id))


def downgrade() -> None:
    # Retain attribution: backfilled incidents cannot be distinguished from
    # incidents that were already assigned to Gadi before this migration.
    pass
