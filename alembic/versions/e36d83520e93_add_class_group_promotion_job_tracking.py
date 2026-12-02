"""add_class_group_promotion_job_tracking

Revision ID: e36d83520e93
Revises: 36f92608b6fa
Create Date: 2026-12-02 13:02:40.750731

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e36d83520e93"
down_revision: str | None = "36f92608b6fa"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "class_groups",
        sa.Column("promotion_status", sa.String(length=24), server_default="IDLE", nullable=False),
    )
    op.add_column(
        "class_groups", sa.Column("promotion_task_id", sa.String(length=128), nullable=True)
    )
    op.add_column(
        "class_groups",
        sa.Column("promotion_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("class_groups", "promotion_summary")
    op.drop_column("class_groups", "promotion_task_id")
    op.drop_column("class_groups", "promotion_status")
