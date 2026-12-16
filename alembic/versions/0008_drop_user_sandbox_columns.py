"""drop_user_sandbox_columns_and_mock_panel_source

产品定位改为自部署后移除沙盒演示能力：
- 删除 users.is_sandbox / users.expires_at 及沙盒过期索引；
- 体征来源枚举去掉 mock_panel（存量数据并入 manual_checkin，同日冲突的演示数据直接删除）。

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-16 16:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SOURCE_CHECK_OLD = "source IN ('apple_watch', 'mock_panel', 'manual_checkin', 'nlp_inferred')"
_SOURCE_CHECK_NEW = "source IN ('apple_watch', 'manual_checkin', 'nlp_inferred')"


def upgrade() -> None:
    op.drop_index("idx_users_sandbox_expires", table_name="users")
    op.drop_column("users", "expires_at")
    op.drop_column("users", "is_sandbox")

    # 同一 (user_id, local_date) 已存在 manual_checkin 时，
    # mock_panel 演示数据直接删除，避免唯一约束冲突
    op.execute(
        """
        DELETE FROM biometric_logs m
        WHERE m.source = 'mock_panel'
          AND EXISTS (
            SELECT 1 FROM biometric_logs b
            WHERE b.user_id = m.user_id
              AND b.local_date = m.local_date
              AND b.source = 'manual_checkin'
          )
        """
    )
    op.execute("UPDATE biometric_logs SET source = 'manual_checkin' WHERE source = 'mock_panel'")
    op.drop_constraint("ck_biometric_logs_source", "biometric_logs", type_="check")
    op.create_check_constraint("ck_biometric_logs_source", "biometric_logs", _SOURCE_CHECK_NEW)


def downgrade() -> None:
    op.drop_constraint("ck_biometric_logs_source", "biometric_logs", type_="check")
    op.create_check_constraint("ck_biometric_logs_source", "biometric_logs", _SOURCE_CHECK_OLD)

    op.add_column(
        "users",
        sa.Column(
            "is_sandbox",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("FALSE"),
        ),
    )
    op.add_column(
        "users",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "idx_users_sandbox_expires",
        "users",
        ["expires_at"],
        postgresql_where=sa.text("is_sandbox = TRUE"),
    )
