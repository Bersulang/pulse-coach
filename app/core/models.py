"""数据库表结构定义（SQLAlchemy ORM）。

每张表与每个字段都带 `comment`，迁移 0009 会把这些注释同步写入 PostgreSQL，
在数据库客户端中可以直接看到。新增或修改字段时请同时维护注释。
"""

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

_C_USER_ID = "所属用户 ID（关联 users.id）"
_C_CREATED_AT = "创建时间（UTC）"
_C_UPDATED_AT = "最后更新时间（UTC）"
_C_RECORDED_AT = "记录写入时间（UTC）"
_C_LOCAL_DATE = "用户当地日期（按 user_profiles.timezone 换算）"


class User(Base):
    """用户主表。"""

    __tablename__ = "users"
    __table_args__ = {
        "comment": "用户主表：每个使用者一行。飞书用户 ID 形如 feishu_{open_id}；"
        "HTTP 调试接口的用户 ID 为签发 Bearer 令牌时指定的 ID"
    }

    id: Mapped[str] = mapped_column(Text, primary_key=True, comment="用户 ID")
    webhook_token_hash: Mapped[str | None] = mapped_column(
        Text,
        unique=True,
        nullable=True,
        comment="外部设备上报（如 iPhone 快捷指令）所用 Webhook 令牌的 SHA-256 哈希，明文不落库",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment=_C_CREATED_AT
    )


class UserProfileModel(Base):
    """用户画像表（与 users 一对一）。"""

    __tablename__ = "user_profiles"
    __table_args__ = {
        "comment": "用户画像：完整画像存于 profile_json，"
        "常用字段冗余为独立列便于查询；与 users 一对一"
    }

    user_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        comment="用户 ID（主键，关联 users.id）",
    )
    profile_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
        comment="完整用户画像 JSON（体格、目标、器械、伤病、PAR-Q 筛查结果、偏好训练时间等）",
    )
    timezone: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="Asia/Shanghai",
        server_default=text("'Asia/Shanghai'"),
        comment="IANA 时区，如 Asia/Shanghai；系统中所有「今天」都按它计算",
    )
    parq_confirmed: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("FALSE"),
        comment="是否已显式完成 PAR-Q+ 运动安全筛查",
    )
    goal: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="训练目标（冗余列）：fat_loss 减脂 / weight_loss 减重 / hypertrophy 增肌 / "
        "recomposition 体态重组 / strength 力量 / endurance_longevity 体能与长寿",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment=_C_UPDATED_AT,
    )


class ActivePlan(Base):
    """训练与饮食计划主表。"""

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
        {
            "comment": "训练与饮食计划：每个用户同时最多一条 status=active；"
            "周课表模板只在方案确认生效或周复盘采纳时改变，日级调课见 daily_session_overrides"
        },
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True, comment="计划 ID")
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, comment=_C_USER_ID
    )
    thread_id: Mapped[str] = mapped_column(
        Text, nullable=False, comment="生成该计划的会话 ID（对应 thread_runs.thread_id）"
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, comment="状态：draft 草稿 / active 生效中 / archived 已归档"
    )
    plan_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
        comment="乐观锁版本号：每次修改计划加 1，防止并发写入互相覆盖",
    )
    is_fallback: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("FALSE"),
        comment="是否为模型多次审核未通过后启用的确定性安全兜底方案",
    )
    goal_policy: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        comment="目标策略 JSON（热量缺口或盈余、蛋白系数、训练侧重等，由确定性代码生成）",
    )
    workout_plan: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        comment="周训练课表模板 JSON（按星期几组织，含每个动作的组次与目标重量）",
    )
    diet_plan: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, comment="饮食方案 JSON（每日热量与三大营养素目标、示例餐单）"
    )
    bmr: Mapped[Decimal | None] = mapped_column(
        Numeric(6, 1), nullable=True, comment="基础代谢率 kcal/天（确定性公式计算）"
    )
    tdee_target: Mapped[Decimal | None] = mapped_column(
        Numeric(6, 1), nullable=True, comment="每日热量目标 kcal（周复盘采纳后可能被校准）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment=_C_CREATED_AT
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment=_C_UPDATED_AT,
    )


class ThreadRun(Base):
    """计划生成会话表。"""

    __tablename__ = "thread_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'needs_input', 'safety_blocked', "
            "'awaiting_approval', 'completed', 'expired', 'failed')",
            name="ck_thread_runs_status",
        ),
        Index("idx_thread_runs_owner", "owner_user_id", text("updated_at DESC")),
        Index("idx_thread_runs_expires", "expires_at"),
        {
            "comment": "计划生成会话：记录归属（防止越权访问）、状态与过期时间；"
            "编排图的中间状态保存在 LangGraph 的 checkpoint* 表中"
        },
    )

    thread_id: Mapped[str] = mapped_column(
        Text, primary_key=True, comment="会话 ID（同时作为 LangGraph checkpoint 的 thread_id）"
    )
    owner_user_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        comment="会话所属用户（每次访问都强制校验）",
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="状态：running 运行中 / needs_input 待补充信息 / safety_blocked 安全熔断 / "
        "awaiting_approval 等待确认 / completed 完成 / expired 过期 / failed 失败",
    )
    plan_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="确认生效时使用的乐观锁期望版本",
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, comment="会话过期时间（默认创建后 24 小时）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment=_C_CREATED_AT
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment=_C_UPDATED_AT,
    )


class WorkoutLog(Base):
    """训练打卡记录表。"""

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
        {
            "comment": "训练打卡记录：每个用户每个计划每天一条，"
            "来源为卡片「练完了 / 今天没练」或训练本回读，两者会合并"
        },
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True, comment="记录 ID")
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, comment=_C_USER_ID
    )
    plan_id: Mapped[str | None] = mapped_column(
        Text,
        ForeignKey("active_plans.id", ondelete="SET NULL"),
        nullable=True,
        comment="关联计划 ID（计划删除时置空）",
    )
    day_index: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, comment="星期几：1=周一 … 7=周日"
    )
    local_date: Mapped[date] = mapped_column(Date, nullable=False, comment=_C_LOCAL_DATE)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="状态：completed 已完成 / adjusted 调整后完成 / "
        "skipped_recovery 红灯恢复豁免 / skipped 未训练",
    )
    rpe_score: Mapped[int | None] = mapped_column(
        SmallInteger, nullable=True, comment="主观用力程度 RPE（1–10），周级渐进判断依据之一"
    )
    sets_detail: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
        comment="各动作完成明细 JSON（动作 ID、组数、每组最少次数、重量、是否达标），"
        "供周级渐进使用",
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment=_C_RECORDED_AT
    )


class DietLog(Base):
    """饮食入账记录表。"""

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
        {"comment": "饮食入账记录：每餐一条，营养数字一律由服务端按 data/foods.json 重新计算"},
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True, comment="记录 ID")
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, comment=_C_USER_ID
    )
    local_date: Mapped[date] = mapped_column(Date, nullable=False, comment=_C_LOCAL_DATE)
    meal_type: Mapped[str] = mapped_column(
        Text, nullable=False, comment="餐次：breakfast 早餐 / lunch 午餐 / dinner 晚餐 / snack 加餐"
    )
    logging_precision: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="记录精度：fine 精记（拍照识别并查表）/ rough 粗记（文字估算）；"
        "周复盘按精记比例决定是否校准热量",
    )
    calories: Mapped[Decimal] = mapped_column(Numeric(7, 1), nullable=False, comment="热量 kcal")
    protein_g: Mapped[Decimal] = mapped_column(Numeric(6, 1), nullable=False, comment="蛋白质 g")
    carbs_g: Mapped[Decimal] = mapped_column(Numeric(6, 1), nullable=False, comment="碳水化合物 g")
    fat_g: Mapped[Decimal] = mapped_column(Numeric(6, 1), nullable=False, comment="脂肪 g")
    foods_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
        comment="食物明细 JSON（food_id、克重、烹饪方式等）",
    )
    client_request_id: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="入账幂等键（飞书侧为预览卡片的 message_id），防止重复入账",
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment=_C_RECORDED_AT
    )


class BiometricLog(Base):
    """身体状态记录表。"""

    __tablename__ = "biometric_logs"
    __table_args__ = (
        CheckConstraint(
            "source IN ('apple_watch', 'manual_checkin', 'nlp_inferred')",
            name="ck_biometric_logs_source",
        ),
        CheckConstraint("readiness_score BETWEEN 0 AND 100", name="ck_biometric_logs_readiness"),
        UniqueConstraint("user_id", "local_date", "source", name="uq_biometric_logs_day_source"),
        Index("idx_biometric_user_date", "user_id", text("local_date DESC")),
        {
            "comment": "身体状态记录：每个用户每天每个来源一条（同日重复上报会覆盖），"
            "用于准备度评估与体重趋势"
        },
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True, comment="记录 ID")
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, comment=_C_USER_ID
    )
    local_date: Mapped[date] = mapped_column(Date, nullable=False, comment=_C_LOCAL_DATE)
    source: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="数据来源：apple_watch 穿戴设备或快捷指令 / "
        "manual_checkin 手动打卡或晨间签到 / nlp_inferred 从聊天内容推断",
    )
    weight_kg: Mapped[Decimal | None] = mapped_column(
        Numeric(5, 2), nullable=True, comment="体重 kg"
    )
    sleep_hours: Mapped[Decimal | None] = mapped_column(
        Numeric(4, 2), nullable=True, comment="睡眠时长（小时）"
    )
    rhr: Mapped[int | None] = mapped_column(
        SmallInteger, nullable=True, comment="静息心率（次/分）"
    )
    hrv: Mapped[Decimal | None] = mapped_column(
        Numeric(6, 2), nullable=True, comment="心率变异性 HRV（毫秒）"
    )
    doms_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
        comment="延迟性肌肉酸痛 JSON（肌群 → 酸痛等级）",
    )
    readiness_score: Mapped[int | None] = mapped_column(
        SmallInteger,
        nullable=True,
        comment="当日准备度 0–100：≥75 绿灯 / 50–74 黄灯 / <50 红灯",
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment=_C_RECORDED_AT
    )


class EventIdempotencyLog(Base):
    """通用幂等与轻量状态表。"""

    __tablename__ = "event_idempotency_logs"
    __table_args__ = {
        "comment": "通用幂等与轻量状态表，按 key 前缀区分用途：feishu_msg: 消息去重 / "
        "feishu_card_action: 按钮防重复 / proactive: 主动消息冷却 / "
        "feishu_onboarding_draft: 建档草稿 / "
        "feishu_*_preview: 预览缓存 / safety_blocked_day: 当日安全熔断标记 等"
    }

    idempotency_key: Mapped[str] = mapped_column(
        Text, primary_key=True, comment="幂等键（前缀表示用途，例如 feishu_msg:{message_id}）"
    )
    event_type: Mapped[str] = mapped_column(Text, nullable=False, comment="事件类型")
    response_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True, comment="处理结果或状态快照 JSON"
    )
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="处理时间（UTC）",
    )


class AsyncJob(Base):
    """后台任务队列表（Outbox）。"""

    __tablename__ = "async_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'done', 'failed')",
            name="ck_async_jobs_status",
        ),
        Index("idx_async_jobs_claim", "run_after", postgresql_where=text("status = 'pending'")),
        {
            "comment": "后台任务队列（Outbox）：业务写入时在同一事务内入队，进程内 Worker 用 "
            "FOR UPDATE SKIP LOCKED 领取执行；用于同步训练本、日历、置顶、云文档和主动推送"
        },
    )

    job_id: Mapped[str] = mapped_column(Text, primary_key=True, comment="任务 ID")
    job_type: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="任务类型，如 workbook_sync_plan / calendar_sync_plan / pin_refresh / "
        "proactive_morning_checkin",
    )
    dedupe_key: Mapped[str | None] = mapped_column(
        Text,
        unique=True,
        nullable=True,
        comment="去重键：同一实体的多次变更合并为一个待执行任务",
    )
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
        comment="实体引用 JSON（只存 ID，执行时再读取最新数据）",
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
        comment="状态：pending 待执行 / running 执行中 / done 完成 / failed 重试耗尽",
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0"), comment="已失败次数"
    )
    run_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="最早可执行时间（失败后按指数退避推迟）",
    )
    locked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="被领取的时间；超时未完成视为进程崩溃遗留，会被重新领取",
    )
    last_error: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="最近一次失败原因（已脱敏并截断）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment=_C_CREATED_AT
    )


class CoachMemory(Base):
    """教练长期记忆表。"""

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
        {
            "comment": "教练长期记忆：用户说「记住……」时保存，"
            "在自由对话与重新生成计划时作为参考（软约束）"
        },
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True, comment="记忆 ID")
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, comment=_C_USER_ID
    )
    category: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="类别：food_preference 饮食偏好 / schedule_habit 作息习惯 / "
        "injury_note 伤病备注 / tone_preference 沟通偏好 / general 其他",
    )
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="记忆内容（用户原话）")
    confidence: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="medium",
        server_default=text("'medium'"),
        comment="置信度：high / medium / baseline，影响注入上下文时的排序",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment=_C_UPDATED_AT,
    )


class ProjectionMap(Base):
    """投影映射表。"""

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
        {
            "comment": "投影映射：数据库实体与飞书侧对象"
            "（多维表格行、日程、置顶消息、云文档）的对应关系，"
            "保证重复同步不产生重复数据；也用于记录飞书能力不可用的降级标记"
        },
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True, comment="映射 ID")
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, comment=_C_USER_ID
    )
    entity_type: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="实体类型，如 workout_row / diet_log / calendar_event / weekly_plan / capability",
    )
    entity_id: Mapped[str] = mapped_column(
        Text, nullable=False, comment="实体 ID，如 2026-12-16:1 表示某天第 1 个动作"
    )
    target: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="投影目标，如 bitable_workout / feishu_calendar_event / "
        "feishu_pin / feishu_capability",
    )
    target_id: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="飞书侧 ID（record_id / event_id / message_id / document_id），"
        "或 unavailable 等标记",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment=_C_UPDATED_AT,
    )


class FeishuWorkbook(Base):
    """飞书多维表格「训练本」登记表。"""

    __tablename__ = "feishu_workbooks"
    __table_args__ = {"comment": "用户的飞书多维表格「训练本」登记信息与分步初始化进度"}

    user_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        comment="用户 ID（主键，关联 users.id）",
    )
    app_token: Mapped[str] = mapped_column(Text, nullable=False, comment="多维表格 app_token")
    url: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''"), comment="训练本访问链接"
    )
    table_ids: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
        comment="各数据表 ID 与初始化进度标记 JSON"
        "（训练日志/身体数据/饮食记录、视图、协作者、就绪卡片）",
    )
    schema_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
        comment="训练本字段结构版本",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment=_C_CREATED_AT
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment=_C_UPDATED_AT,
    )


class DailySessionOverride(Base):
    """按日期的调课覆盖表。"""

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
        {
            "comment": "按日期的调课覆盖：只影响某一天的课表，不改周模板；来源包括准备度自动降载、"
            "用户按钮选择、周复盘减载周、当天改期"
        },
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True, comment="覆盖记录 ID")
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, comment=_C_USER_ID
    )
    local_date: Mapped[date] = mapped_column(
        Date, nullable=False, comment="被覆盖的用户当地日期"
    )
    plan_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("active_plans.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属计划 ID（计划删除时一并删除；换了新计划后旧覆盖自动失效）",
    )
    plan_version: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="写入或重算时的计划版本"
    )
    mode: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="覆盖方式：deload 降载 / active_recovery 主动恢复 / keep 保持原计划",
    )
    original_day: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, comment="周模板中当天的原始课表 JSON（所有重算都以它为基准）"
    )
    adjusted_day: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, comment="调整后的当天课表 JSON"
    )
    start_time: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="当天改期后的训练开始时间 HH:MM；为空则使用偏好训练时间"
    )
    source: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="readiness_auto",
        server_default=text("'readiness_auto'"),
        comment="来源：readiness_auto 自动评估 / morning_checkin 晨间签到 / "
        "readiness_button 用户选择 / "
        "weekly_deload 周复盘减载 / calendar_reschedule 当天改期",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment=_C_CREATED_AT
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment=_C_UPDATED_AT,
    )


class ChatTurn(Base):
    """自由对话记录表。"""

    __tablename__ = "chat_turns"
    __table_args__ = (
        CheckConstraint(
            "role IN ('user', 'assistant')",
            name="ck_chat_turns_role",
        ),
        Index("idx_chat_turns_user_created", "user_id", text("created_at DESC")),
        {"comment": "自由对话记录：每条最多 2000 字，每个用户只保留最近 50 条"},
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True, comment="消息 ID")
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, comment=_C_USER_ID
    )
    role: Mapped[str] = mapped_column(
        Text, nullable=False, comment="发言方：user 用户 / assistant 教练"
    )
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="消息内容")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), comment=_C_CREATED_AT
    )
