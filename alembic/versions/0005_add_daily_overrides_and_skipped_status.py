"""add_daily_session_overrides_and_workout_skipped_status

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-16 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_WORKOUT_STATUS_CHECK = "status IN ('completed', 'adjusted', 'skipped_recovery')"
_NEW_WORKOUT_STATUS_CHECK = "status IN ('completed', 'adjusted', 'skipped_recovery', 'skipped')"


def upgrade() -> None:
    op.create_table(
        "daily_session_overrides",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("local_date", sa.Date(), nullable=False),
        sa.Column("plan_id", sa.Text(), nullable=False),
        sa.Column("plan_version", sa.Integer(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column(
            "original_day",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column(
            "adjusted_day",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column(
            "source",
            sa.Text(),
            server_default=sa.text("'readiness_auto'"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "mode IN ('deload', 'active_recovery', 'keep')",
            name="ck_daily_session_overrides_mode",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["plan_id"], ["active_plans.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id",
            "local_date",
            name="uq_daily_session_overrides_user_date",
        ),
    )
    op.create_index(
        "idx_daily_session_overrides_user_date",
        "daily_session_overrides",
        ["user_id", "local_date"],
        unique=False,
    )

    op.drop_constraint("ck_workout_logs_status", "workout_logs", type_="check")
    op.create_check_constraint(
        "ck_workout_logs_status",
        "workout_logs",
        _NEW_WORKOUT_STATUS_CHECK,
    )


def downgrade() -> None:
    # 降级前先将已存在的 skipped 打卡行归并至 skipped_recovery，确保旧检查约束恢复不报错
    op.execute("UPDATE workout_logs SET status = 'skipped_recovery' WHERE status = 'skipped'")
    op.drop_constraint("ck_workout_logs_status", "workout_logs", type_="check")
    op.create_check_constraint(
        "ck_workout_logs_status",
        "workout_logs",
        _OLD_WORKOUT_STATUS_CHECK,
    )

    op.drop_index("idx_daily_session_overrides_user_date", table_name="daily_session_overrides")
    op.drop_table("daily_session_overrides")
