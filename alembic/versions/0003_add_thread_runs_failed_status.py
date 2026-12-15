"""add_thread_runs_failed_status

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-15 08:30:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_STATUS_CHECK = (
    "status IN ('running', 'needs_input', 'safety_blocked', "
    "'awaiting_approval', 'completed', 'expired')"
)
_NEW_STATUS_CHECK = (
    "status IN ('running', 'needs_input', 'safety_blocked', "
    "'awaiting_approval', 'completed', 'expired', 'failed')"
)


def upgrade() -> None:
    op.drop_constraint("ck_thread_runs_status", "thread_runs", type_="check")
    op.create_check_constraint("ck_thread_runs_status", "thread_runs", _NEW_STATUS_CHECK)


def downgrade() -> None:
    # 降级前先将已存在的 failed 行归并至 expired，确保检查约束恢复不报错
    op.execute("UPDATE thread_runs SET status = 'expired' WHERE status = 'failed'")
    op.drop_constraint("ck_thread_runs_status", "thread_runs", type_="check")
    op.create_check_constraint("ck_thread_runs_status", "thread_runs", _OLD_STATUS_CHECK)
