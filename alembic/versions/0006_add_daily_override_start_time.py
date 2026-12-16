"""add_daily_override_start_time

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-16 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "daily_session_overrides",
        sa.Column("start_time", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("daily_session_overrides", "start_time")
