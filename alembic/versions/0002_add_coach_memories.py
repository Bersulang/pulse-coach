"""add_coach_memories

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-15 06:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "coach_memories",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Text(), server_default=sa.text("'medium'"), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "category IN ('food_preference', 'schedule_habit', "
            "'injury_note', 'tone_preference', 'general')",
            name="ck_coach_memories_category",
        ),
        sa.CheckConstraint(
            "confidence IN ('high', 'medium', 'baseline')",
            name="ck_coach_memories_confidence",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_coach_memories_user_updated",
        "coach_memories",
        ["user_id", sa.literal_column("updated_at DESC")],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("idx_coach_memories_user_updated", table_name="coach_memories")
    op.drop_table("coach_memories")
