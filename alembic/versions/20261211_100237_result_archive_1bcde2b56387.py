"""result_archive"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision = "1bcde2b56387"
down_revision = "abe9d620e419"
branch_labels = None
depends_on = None

result_archive_status = postgresql.ENUM(
    "pending", "building", "ready", "failed", name="result_archive_status", create_type=False
)


def upgrade() -> None:
    result_archive_status.create(op.get_bind(), checkfirst=False)
    op.add_column(
        "workflow_runs",
        sa.Column(
            "result_archive_status", result_archive_status, nullable=False, server_default="pending"
        ),
    )
    op.add_column(
        "workflow_runs", sa.Column("result_archive_s3_key", sa.String(1024), nullable=True)
    )
    op.add_column(
        "workflow_runs",
        sa.Column("result_archive_timestamp", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("workflow_runs", "result_archive_timestamp")
    op.drop_column("workflow_runs", "result_archive_s3_key")
    op.drop_column("workflow_runs", "result_archive_status")
    result_archive_status.drop(op.get_bind(), checkfirst=False)
