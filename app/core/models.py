from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class User(Base):
    """用户主表：隔离正式用户与官网匿名沙盒，托管独立 Webhook Token 哈希。"""

    __tablename__ = "users"
    __table_args__ = (
        Index(
            "idx_users_sandbox_expires", "expires_at", postgresql_where=text("is_sandbox = TRUE")
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    is_sandbox: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("FALSE")
    )
    webhook_token_hash: Mapped[str | None] = mapped_column(Text, unique=True, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class UserProfileModel(Base):
    """分层用户画像表（与 users 1:1，采用关系热列 + JSONB 混合建模）。"""

    __tablename__ = "user_profiles"
    __table_args__ = (
        Index(
            "idx_profiles_weekly_eval",
            "next_weekly_eval_at",
            postgresql_where=text("next_weekly_eval_at IS NOT NULL"),
        ),
    )

    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    profile_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    timezone: Mapped[str] = mapped_column(
        Text, nullable=False, default="Asia/Shanghai", server_default=text("'Asia/Shanghai'")
    )
    parq_confirmed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("FALSE")
    )
    goal: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_weekly_eval_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ActivePlan(Base):
    """训练与饮食计划 SSOT 主表（带乐观锁 plan_version 与单生效部分唯一索引）。"""

    __tablename__ = "active_plans"
    __table_args__ = (
        CheckConstraint("status IN ('draft', 'active', 'archived')", name="ck_active_plans_status"),
        CheckConstraint("plan_version >= 1", name="ck_active_plans_version"),
        Index(
            "uq_active_plan_per_user",
            "user_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index("idx_active_plans_user_created", "user_id", text("created_at DESC")),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    thread_id: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    plan_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    is_fallback: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("FALSE")
    )
    goal_policy: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    workout_plan: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    diet_plan: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    bmr: Mapped[Decimal | None] = mapped_column(Numeric(6, 1), nullable=True)
    tdee_target: Mapped[Decimal | None] = mapped_column(Numeric(6, 1), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ThreadRun(Base):
    """编排会话归属与断线恢复元数据表（防 IDOR 事实源 + TTL 管理）。"""

    __tablename__ = "thread_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'needs_input', 'safety_blocked', "
            "'awaiting_approval', 'completed', 'expired', 'failed')",
            name="ck_thread_runs_status",
        ),
        Index("idx_thread_runs_owner", "owner_user_id", text("updated_at DESC")),
        Index("idx_thread_runs_expires", "expires_at"),
    )

    thread_id: Mapped[str] = mapped_column(Text, primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    plan_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class WorkoutLog(Base):
    """训练打卡时序日志表（UTC + local_date 双时间字段 + 幂等唯一键）。"""

    __tablename__ = "workout_logs"
    __table_args__ = (
        CheckConstraint("day_index BETWEEN 1 AND 7", name="ck_workout_logs_day_index"),
        CheckConstraint(
            "status IN ('completed', 'adjusted', 'skipped_recovery', 'skipped')",
            name="ck_workout_logs_status",
        ),
        CheckConstraint("rpe_score BETWEEN 1 AND 10", name="ck_workout_logs_rpe"),
        UniqueConstraint(
            "user_id",
            "plan_id",
            "day_index",
            "local_date",
            name="uq_workout_logs_idempotent",
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    plan_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("active_plans.id", ondelete="SET NULL"), nullable=True
    )
    day_index: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    rpe_score: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    sets_detail: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DietLog(Base):
    """饮食记录时序日志表（带 fine/rough 精度标签，支撑周级 TDEE 门控与防重复扣预算）。"""

    __tablename__ = "diet_logs"
    __table_args__ = (
        CheckConstraint(
            "meal_type IN ('breakfast', 'lunch', 'dinner', 'snack')",
            name="ck_diet_logs_meal_type",
        ),
        CheckConstraint("logging_precision IN ('fine', 'rough')", name="ck_diet_logs_precision"),
        CheckConstraint("calories >= 0", name="ck_diet_logs_calories"),
        CheckConstraint("protein_g >= 0", name="ck_diet_logs_protein"),
        CheckConstraint("carbs_g >= 0", name="ck_diet_logs_carbs"),
        CheckConstraint("fat_g >= 0", name="ck_diet_logs_fat"),
        UniqueConstraint("user_id", "client_request_id", name="uq_diet_logs_client_req"),
        Index("idx_diet_logs_user_date", "user_id", text("local_date DESC")),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    meal_type: Mapped[str] = mapped_column(Text, nullable=False)
    logging_precision: Mapped[str] = mapped_column(Text, nullable=False)
    calories: Mapped[Decimal] = mapped_column(Numeric(7, 1), nullable=False)
    protein_g: Mapped[Decimal] = mapped_column(Numeric(6, 1), nullable=False)
    carbs_g: Mapped[Decimal] = mapped_column(Numeric(6, 1), nullable=False)
    fat_g: Mapped[Decimal] = mapped_column(Numeric(6, 1), nullable=False)
    foods_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    client_request_id: Mapped[str] = mapped_column(Text, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class BiometricLog(Base):
    """穿戴与主观体征日志表（支持 Webhook 同日 Upsert 覆盖与 14 天动态基线计算）。"""

    __tablename__ = "biometric_logs"
    __table_args__ = (
        CheckConstraint(
            "source IN ('apple_watch', 'mock_panel', 'manual_checkin', 'nlp_inferred')",
            name="ck_biometric_logs_source",
        ),
        CheckConstraint("readiness_score BETWEEN 0 AND 100", name="ck_biometric_logs_readiness"),
        UniqueConstraint("user_id", "local_date", "source", name="uq_biometric_logs_day_source"),
        Index("idx_biometric_user_date", "user_id", text("local_date DESC")),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    weight_kg: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    sleep_hours: Mapped[Decimal | None] = mapped_column(Numeric(4, 2), nullable=True)
    rhr: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    hrv: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)
    doms_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    readiness_score: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EventIdempotencyLog(Base):
    """全局外部事件幂等防重表。"""

    __tablename__ = "event_idempotency_logs"

    idempotency_key: Mapped[str] = mapped_column(Text, primary_key=True)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    response_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AsyncJob(Base):
    """轻量分布式任务与定时队列表（基于 PG FOR UPDATE SKIP LOCKED 抢占消费）。"""

    __tablename__ = "async_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'done', 'failed')",
            name="ck_async_jobs_status",
        ),
        Index("idx_async_jobs_claim", "run_after", postgresql_where=text("status = 'pending'")),
    )

    job_id: Mapped[str] = mapped_column(Text, primary_key=True)
    job_type: Mapped[str] = mapped_column(Text, nullable=False)
    dedupe_key: Mapped[str | None] = mapped_column(Text, unique=True, nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="pending", server_default=text("'pending'")
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    run_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CoachMemory(Base):
    """教练长期记忆表（沉淀用户饮食偏好、作息习惯、伤病备注与沟通语气偏好）。"""

    __tablename__ = "coach_memories"
    __table_args__ = (
        CheckConstraint(
            "category IN ('food_preference', 'schedule_habit', "
            "'injury_note', 'tone_preference', 'general')",
            name="ck_coach_memories_category",
        ),
        CheckConstraint(
            "confidence IN ('high', 'medium', 'baseline')",
            name="ck_coach_memories_confidence",
        ),
        Index("idx_coach_memories_user_updated", "user_id", text("updated_at DESC")),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    category: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[str] = mapped_column(
        Text, nullable=False, default="medium", server_default=text("'medium'")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ProjectionMap(Base):
    """PG 实体与外部投影目标（多维表格 record_id / 日历 event_id / 置顶 message_id）映射表。"""

    __tablename__ = "projection_map"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "entity_type",
            "entity_id",
            "target",
            name="uq_projection_map_entity_target",
        ),
        Index("idx_projection_map_user_target", "user_id", "target"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_id: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    target_id: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class FeishuWorkbook(Base):
    """用户专属飞书多维表格「训练本」登记与懒初始化进度表。"""

    __tablename__ = "feishu_workbooks"

    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    app_token: Mapped[str] = mapped_column(Text, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    table_ids: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class DailySessionOverride(Base):
    """按自然日存储的日级调课覆盖表（只影响当天，严禁污染 active_plans 周模板）。"""

    __tablename__ = "daily_session_overrides"
    __table_args__ = (
        CheckConstraint(
            "mode IN ('deload', 'active_recovery', 'keep')",
            name="ck_daily_session_overrides_mode",
        ),
        UniqueConstraint(
            "user_id",
            "local_date",
            name="uq_daily_session_overrides_user_date",
        ),
        Index("idx_daily_session_overrides_user_date", "user_id", "local_date"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    plan_id: Mapped[str] = mapped_column(
        Text, ForeignKey("active_plans.id", ondelete="CASCADE"), nullable=False
    )
    plan_version: Mapped[int] = mapped_column(Integer, nullable=False)
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    original_day: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    adjusted_day: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    start_time: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(
        Text, nullable=False, default="readiness_auto", server_default=text("'readiness_auto'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ChatTurn(Base):
    """M4b 自由对话历史记录表（每条截断至 2000 字，按用户最多保留最近 50 条）。"""

    __tablename__ = "chat_turns"
    __table_args__ = (
        CheckConstraint(
            "role IN ('user', 'assistant')",
            name="ck_chat_turns_role",
        ),
        Index("idx_chat_turns_user_created", "user_id", text("created_at DESC")),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
