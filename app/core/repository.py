import logging
import secrets
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import case, delete, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import AppException, ErrorCode
from app.common.security import hash_webhook_token, verify_webhook_token
from app.core.config import settings
from app.core.models import (
    ActivePlan,
    BiometricLog,
    ChatTurn,
    CoachMemory,
    DailySessionOverride,
    DietLog,
    EventIdempotencyLog,
    FeishuWorkbook,
    ProjectionMap,
    ThreadRun,
    User,
    UserProfileModel,
    WorkoutLog,
)
from app.projections.outbox import enqueue_projection
from app.schemas.diet import LoggingPrecision, MealFoodEstimate
from app.schemas.fitness import ConfidenceLevel, DailyWorkout, MealType, UserProfile, WorkoutPlan
from app.schemas.telemetry import BiometricInput, MemoryCategory, OverrideMode, WorkoutLogStatus

_DEFAULT_TIMEZONE = "Asia/Shanghai"
_USER_THREAD_TTL = timedelta(hours=24)
_SANDBOX_TTL = timedelta(hours=1)
logger = logging.getLogger(__name__)


def _should_enqueue_workbook(user_id: str) -> bool:
    """仅对 feishu_ 前缀用户、且飞书长连接与训练本投影开关均开启时写入 Outbox。"""
    return bool(
        user_id.startswith("feishu_")
        and settings.feishu_enable_ws
        and settings.feishu_workbook_enabled
    )


def _should_enqueue_calendar(user_id: str) -> bool:
    """仅对 feishu_ 前缀用户、且飞书长连接与日历投影开关均开启时写入 Outbox。"""
    return bool(
        user_id.startswith("feishu_")
        and settings.feishu_enable_ws
        and settings.feishu_calendar_enabled
    )


def _should_enqueue_pin(user_id: str) -> bool:
    """仅对 feishu_ 前缀用户、且飞书长连接与置顶课表开关均开启时写入 Outbox。"""
    return bool(
        user_id.startswith("feishu_") and settings.feishu_enable_ws and settings.feishu_pin_enabled
    )


def _should_enqueue_docs(user_id: str) -> bool:
    """仅对 feishu_ 前缀用户、且飞书长连接与云文档开关均开启时写入 Outbox。"""
    return bool(
        user_id.startswith("feishu_") and settings.feishu_enable_ws and settings.feishu_docs_enabled
    )


async def ensure_user(session: AsyncSession, user_id: str, *, is_sandbox: bool) -> None:
    """幂等确保 users 主记录存在；匿名沙盒用户自动打上 1 小时过期 TTL。"""
    expires_at = datetime.now(UTC) + _SANDBOX_TTL if is_sandbox else None
    stmt = (
        pg_insert(User)
        .values(id=user_id, is_sandbox=is_sandbox, expires_at=expires_at)
        .on_conflict_do_nothing(index_elements=[User.id])
    )
    await session.execute(stmt)


async def upsert_user_profile(
    session: AsyncSession,
    user_id: str,
    profile: UserProfile,
) -> None:
    """将最新用户画像原子 Upsert 写入 user_profiles（热字段同步拆列）。"""
    values = {
        "user_id": user_id,
        "profile_json": profile.model_dump(mode="json"),
        "timezone": profile.timezone or "Asia/Shanghai",
        "parq_confirmed": bool(profile.parq_confirmed),
        "goal": profile.goal,
        "updated_at": datetime.now(UTC),
    }
    stmt = (
        pg_insert(UserProfileModel)
        .values(**values)
        .on_conflict_do_update(
            index_elements=[UserProfileModel.user_id],
            set_={
                "profile_json": values["profile_json"],
                "timezone": values["timezone"],
                "parq_confirmed": values["parq_confirmed"],
                "goal": values["goal"],
                "updated_at": values["updated_at"],
            },
        )
    )
    await session.execute(stmt)


async def get_thread_run(session: AsyncSession, thread_id: str) -> ThreadRun | None:
    """按主键查询编排会话元数据。"""
    return await session.get(ThreadRun, thread_id)


async def get_or_create_thread_run(
    session: AsyncSession,
    *,
    thread_id: str,
    owner_user_id: str,
    is_sandbox: bool,
) -> ThreadRun:
    """查询已有会话或创建新会话（正式 24h TTL / 沙盒 1h TTL）。"""
    existing = await session.get(ThreadRun, thread_id)
    if existing is not None:
        return existing

    await ensure_user(session, owner_user_id, is_sandbox=is_sandbox)
    ttl = _SANDBOX_TTL if is_sandbox else _USER_THREAD_TTL
    run = ThreadRun(
        thread_id=thread_id,
        owner_user_id=owner_user_id,
        status="running",
        plan_version=0,
        expires_at=datetime.now(UTC) + ttl,
    )
    session.add(run)
    await session.flush()
    return run


async def update_thread_run_status(
    session: AsyncSession,
    thread_id: str,
    status: str,
) -> None:
    """持久化更新会话最新运行状态。"""
    await session.execute(
        update(ThreadRun)
        .where(ThreadRun.thread_id == thread_id)
        .values(status=status, updated_at=datetime.now(UTC))
    )


async def activate_approved_plan(
    session: AsyncSession,
    *,
    thread_id: str,
    user_id: str,
    expected_version: int,
    approved: bool,
    state_values: dict[str, Any],
) -> tuple[int, ActivePlan | None]:
    """在同一事务内执行乐观锁校验、旧计划归档与新计划生效落库（SSOT 核心事务）。"""
    next_version = expected_version + 1 if approved else expected_version
    next_status = "completed"

    lock_stmt = (
        update(ThreadRun)
        .where(
            ThreadRun.thread_id == thread_id,
            ThreadRun.owner_user_id == user_id,
            ThreadRun.plan_version == expected_version,
        )
        .values(
            status=next_status,
            plan_version=next_version,
            updated_at=datetime.now(UTC),
        )
    )
    res = await session.execute(lock_stmt)
    if res.rowcount == 0:
        raise AppException(
            ErrorCode.PLAN_VERSION_CONFLICT,
            f"版本冲突：期望版本 {expected_version} 已过期，请刷新后重试",
        )

    if not approved:
        return next_version, None

    # 归档该用户此前的生效计划，满足数据库部分唯一索引 uq_active_plan_per_user
    await session.execute(
        update(ActivePlan)
        .where(ActivePlan.user_id == user_id, ActivePlan.status == "active")
        .values(status="archived", updated_at=datetime.now(UTC))
    )

    profile = state_values.get("user_profile")
    if isinstance(profile, UserProfile):
        await upsert_user_profile(session, user_id, profile)

    goal_policy = state_values.get("goal_policy")
    workout_plan = state_values.get("workout_plan")
    diet_plan = state_values.get("diet_plan")
    bmr = state_values.get("bmr")
    tdee_target = state_values.get("tdee_target")

    plan = ActivePlan(
        id=f"pln_{uuid4().hex[:12]}",
        user_id=user_id,
        thread_id=thread_id,
        status="active",
        plan_version=next_version,
        is_fallback=bool(state_values.get("is_fallback", False)),
        goal_policy=goal_policy.model_dump(mode="json") if goal_policy else {},
        workout_plan=workout_plan.model_dump(mode="json") if workout_plan else {},
        diet_plan=diet_plan.model_dump(mode="json") if diet_plan else {},
        bmr=Decimal(str(round(bmr, 1))) if bmr is not None else None,
        tdee_target=Decimal(str(round(tdee_target, 1))) if tdee_target is not None else None,
    )
    session.add(plan)
    await session.flush()
    if _should_enqueue_workbook(user_id):
        await enqueue_projection(
            session,
            job_type="workbook_sync_plan",
            entity_ref={
                "user_id": user_id,
                "entity_type": "active_plan",
                "entity_id": plan.id,
            },
            dedupe_key=f"workbook_sync_plan:{user_id}",
        )
    if _should_enqueue_calendar(user_id):
        await enqueue_projection(
            session,
            job_type="calendar_sync_plan",
            entity_ref={
                "user_id": user_id,
                "entity_type": "active_plan",
                "entity_id": plan.id,
            },
            dedupe_key=f"calendar_sync_plan:{user_id}",
        )
    if _should_enqueue_pin(user_id):
        await enqueue_projection(
            session,
            job_type="pin_refresh",
            entity_ref={
                "user_id": user_id,
                "entity_type": "weekly_plan",
                "entity_id": plan.id,
                "trigger": "plan_activated",
            },
            dedupe_key=f"pin_refresh:{user_id}",
        )
    if _should_enqueue_docs(user_id):
        await enqueue_projection(
            session,
            job_type="docs_sync_exercise_manual",
            entity_ref={
                "user_id": user_id,
                "entity_type": "active_plan",
                "entity_id": plan.id,
            },
            dedupe_key=f"docs_sync_exercise_manual:{user_id}",
        )
    return next_version, plan


async def get_active_plan(session: AsyncSession, user_id: str) -> ActivePlan | None:
    """读取用户当前唯一生效的 SSOT 计划。"""
    stmt = select(ActivePlan).where(
        ActivePlan.user_id == user_id,
        ActivePlan.status == "active",
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


def resolve_local_date(timezone_name: str, override_date: date | None = None) -> date:
    """按用户 IANA 时区解析当日自然日，非法时区自动回退至 Asia/Shanghai。"""
    if override_date is not None:
        return override_date

    tz_key = (timezone_name or "").strip() or _DEFAULT_TIMEZONE
    try:
        tz = ZoneInfo(tz_key)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        tz = ZoneInfo(_DEFAULT_TIMEZONE)
    return datetime.now(UTC).astimezone(tz).date()


async def get_user_profile(session: AsyncSession, user_id: str) -> UserProfile | None:
    """按主键读取用户画像并反序列化为 UserProfile。"""
    row = await session.get(UserProfileModel, user_id)
    if row is None:
        return None
    return UserProfile.model_validate(row.profile_json)


async def get_idempotent_response(
    session: AsyncSession,
    idempotency_key: str,
) -> dict[str, Any] | None:
    """查询全局幂等防重表，命中时返回已保存的响应快照。"""
    row = await session.get(EventIdempotencyLog, idempotency_key)
    if row is None:
        return None
    return row.response_snapshot


async def save_idempotent_response(
    session: AsyncSession,
    *,
    idempotency_key: str,
    event_type: str,
    snapshot: dict[str, Any],
) -> None:
    """幂等写入事件响应快照，重复主键冲突时静默忽略。"""
    stmt = (
        pg_insert(EventIdempotencyLog)
        .values(
            idempotency_key=idempotency_key,
            event_type=event_type,
            response_snapshot=snapshot,
        )
        .on_conflict_do_nothing(index_elements=[EventIdempotencyLog.idempotency_key])
    )
    await session.execute(stmt)


async def upsert_idempotent_response(
    session: AsyncSession,
    *,
    idempotency_key: str,
    event_type: str,
    snapshot: dict[str, Any],
) -> None:
    """覆盖写入幂等表快照（用于进行中的建档草稿与待调整状态等可变会话快照）。"""
    now = datetime.now(UTC)
    stmt = (
        pg_insert(EventIdempotencyLog)
        .values(
            idempotency_key=idempotency_key,
            event_type=event_type,
            response_snapshot=snapshot,
            processed_at=now,
        )
        .on_conflict_do_update(
            index_elements=[EventIdempotencyLog.idempotency_key],
            set_={
                "event_type": event_type,
                "response_snapshot": snapshot,
                "processed_at": now,
            },
        )
    )
    await session.execute(stmt)


async def claim_idempotency_key(
    session: AsyncSession,
    *,
    idempotency_key: str,
    event_type: str,
    snapshot: dict[str, Any],
) -> bool:
    """原子占位幂等键：首次插入返回 True，键已存在（重复事件）返回 False。"""
    stmt = (
        pg_insert(EventIdempotencyLog)
        .values(
            idempotency_key=idempotency_key,
            event_type=event_type,
            response_snapshot=snapshot,
        )
        .on_conflict_do_nothing(index_elements=[EventIdempotencyLog.idempotency_key])
        .returning(EventIdempotencyLog.idempotency_key)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none() is not None


async def insert_diet_log(
    session: AsyncSession,
    *,
    user_id: str,
    local_date: date,
    meal_type: MealType,
    logging_precision: LoggingPrecision,
    calories: float,
    protein_g: float,
    carbs_g: float,
    fat_g: float,
    items: list[MealFoodEstimate],
    client_request_id: str,
) -> DietLog:
    """新增单条饮食入账日志并 flush 返回持久化实体。"""
    log = DietLog(
        id=f"dlog_{uuid4().hex[:12]}",
        user_id=user_id,
        local_date=local_date,
        meal_type=meal_type,
        logging_precision=logging_precision,
        calories=Decimal(str(round(calories, 1))),
        protein_g=Decimal(str(round(protein_g, 1))),
        carbs_g=Decimal(str(round(carbs_g, 1))),
        fat_g=Decimal(str(round(fat_g, 1))),
        foods_json=[item.model_dump(mode="json") for item in items],
        client_request_id=client_request_id,
    )
    session.add(log)
    await session.flush()
    if _should_enqueue_workbook(user_id):
        await enqueue_projection(
            session,
            job_type="workbook_upsert_diet",
            entity_ref={
                "user_id": user_id,
                "entity_type": "diet_log",
                "entity_id": log.id,
            },
            dedupe_key=f"workbook_upsert_diet:{user_id}:{log.id}",
        )
    return log


async def get_daily_diet_logs(
    session: AsyncSession,
    user_id: str,
    local_date: date,
) -> list[DietLog]:
    """按记录时间升序查询用户指定自然日的全部饮食日志。"""
    stmt = (
        select(DietLog)
        .where(DietLog.user_id == user_id, DietLog.local_date == local_date)
        .order_by(DietLog.recorded_at.asc())
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


# =============================================================================
# Phase 3: 遥测体征、训练打卡、乐观锁演进、长期记忆与主动心跳持久化接口
# =============================================================================


async def rotate_webhook_token(
    session: AsyncSession,
    user_id: str,
    *,
    is_sandbox: bool = False,
) -> str:
    """轮换用户独立 Webhook 令牌（库内仅存 SHA-256 哈希，明文仅本次返回）。"""
    await ensure_user(session, user_id, is_sandbox=is_sandbox)
    raw_token = f"wh_{secrets.token_urlsafe(24)}"
    token_hash = hash_webhook_token(raw_token)
    await session.execute(
        update(User).where(User.id == user_id).values(webhook_token_hash=token_hash)
    )
    await session.flush()
    return raw_token


async def resolve_user_by_webhook_token(
    session: AsyncSession,
    raw_token: str,
) -> User | None:
    """通过独立 Webhook 令牌安全反查归属用户（常量时间校验防侧信道）。"""
    cleaned = (raw_token or "").strip()
    if not cleaned:
        return None
    token_hash = hash_webhook_token(cleaned)
    stmt = select(User).where(User.webhook_token_hash == token_hash)
    user = (await session.execute(stmt)).scalar_one_or_none()
    if user is None or user.webhook_token_hash is None:
        return None
    if not verify_webhook_token(cleaned, user.webhook_token_hash):
        return None
    return user


async def upsert_biometric_log(
    session: AsyncSession,
    *,
    user_id: str,
    local_date: date,
    data: BiometricInput,
    readiness_score: int | None = None,
) -> tuple[BiometricLog, int | None]:
    """按 (user_id, local_date, source) 原子 Upsert 体征日志，局部上报保留已有非空字段。"""
    existing_stmt = select(BiometricLog).where(
        BiometricLog.user_id == user_id,
        BiometricLog.local_date == local_date,
        BiometricLog.source == data.source,
    )
    existing = (await session.execute(existing_stmt)).scalar_one_or_none()
    previous_readiness_score = existing.readiness_score if existing is not None else None

    weight_kg = (
        Decimal(str(round(data.weight_kg, 2)))
        if data.weight_kg is not None
        else (existing.weight_kg if existing is not None else None)
    )
    sleep_hours = (
        Decimal(str(round(data.sleep_hours, 2)))
        if data.sleep_hours is not None
        else (existing.sleep_hours if existing is not None else None)
    )
    rhr = data.rhr if data.rhr is not None else (existing.rhr if existing is not None else None)
    hrv = (
        Decimal(str(round(data.hrv, 2)))
        if data.hrv is not None
        else (existing.hrv if existing is not None else None)
    )
    merged_doms: dict[str, Any] = dict(existing.doms_json) if existing is not None else {}
    if data.doms:
        merged_doms.update(data.doms)
    resolved_readiness = (
        readiness_score
        if readiness_score is not None
        else (existing.readiness_score if existing is not None else None)
    )
    now = datetime.now(UTC)

    insert_stmt = (
        pg_insert(BiometricLog)
        .values(
            id=f"bio_{uuid4().hex[:12]}",
            user_id=user_id,
            local_date=local_date,
            source=data.source,
            weight_kg=weight_kg,
            sleep_hours=sleep_hours,
            rhr=rhr,
            hrv=hrv,
            doms_json=merged_doms,
            readiness_score=resolved_readiness,
            recorded_at=now,
        )
        .on_conflict_do_update(
            constraint="uq_biometric_logs_day_source",
            set_={
                "weight_kg": weight_kg,
                "sleep_hours": sleep_hours,
                "rhr": rhr,
                "hrv": hrv,
                "doms_json": merged_doms,
                "readiness_score": resolved_readiness,
                "recorded_at": now,
            },
        )
        .returning(BiometricLog)
    )
    row = (
        await session.scalars(
            select(BiometricLog)
            .from_statement(insert_stmt)
            .execution_options(populate_existing=True)
        )
    ).one()
    if _should_enqueue_workbook(user_id):
        date_str = local_date.isoformat()
        await enqueue_projection(
            session,
            job_type="workbook_upsert_body",
            entity_ref={
                "user_id": user_id,
                "entity_type": "body_day",
                "entity_id": date_str,
            },
            dedupe_key=f"workbook_upsert_body:{user_id}:{date_str}",
        )
    return row, previous_readiness_score


async def get_recent_biometric_logs(
    session: AsyncSession,
    user_id: str,
    *,
    end_date: date,
    days: int = 14,
) -> list[BiometricLog]:
    """查询截止 end_date 的近 N 天体征日志（按日期与记录时间升序）。"""
    start_date = end_date - timedelta(days=max(days, 1) - 1)
    stmt = (
        select(BiometricLog)
        .where(
            BiometricLog.user_id == user_id,
            BiometricLog.local_date >= start_date,
            BiometricLog.local_date <= end_date,
        )
        .order_by(BiometricLog.local_date.asc(), BiometricLog.recorded_at.asc())
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def upsert_workout_log(
    session: AsyncSession,
    *,
    user_id: str,
    plan_id: str | None,
    day_index: int,
    local_date: date,
    status: WorkoutLogStatus,
    rpe_score: int | None,
    sets_detail: list[dict[str, Any]],
) -> tuple[WorkoutLog, bool]:
    """幂等写入训练打卡日志：同 (user_id, plan_id, day_index, local_date) 重复上报直接回放。"""
    plan_cond = WorkoutLog.plan_id.is_(None) if plan_id is None else WorkoutLog.plan_id == plan_id
    existing_stmt = select(WorkoutLog).where(
        WorkoutLog.user_id == user_id,
        plan_cond,
        WorkoutLog.day_index == day_index,
        WorkoutLog.local_date == local_date,
    )
    existing = (await session.execute(existing_stmt)).scalar_one_or_none()
    if existing is not None:
        return existing, True

    row = WorkoutLog(
        id=f"wlog_{uuid4().hex[:12]}",
        user_id=user_id,
        plan_id=plan_id,
        day_index=day_index,
        local_date=local_date,
        status=status,
        rpe_score=rpe_score,
        sets_detail=sets_detail,
    )
    session.add(row)
    await session.flush()
    return row, False


async def get_workout_log_on_date(
    session: AsyncSession,
    user_id: str,
    local_date: date,
) -> WorkoutLog | None:
    """查询用户指定自然日最新一条训练打卡日志。"""
    stmt = (
        select(WorkoutLog)
        .where(
            WorkoutLog.user_id == user_id,
            WorkoutLog.local_date == local_date,
        )
        .order_by(WorkoutLog.recorded_at.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def merge_workout_log(
    session: AsyncSession,
    *,
    user_id: str,
    plan_id: str | None,
    day_index: int,
    local_date: date,
    status: WorkoutLogStatus,
    rpe_score: int | None,
    sets_detail: list[dict[str, Any]],
    source: Literal["card", "workbook"],
) -> WorkoutLog:
    """跨渠道（卡片 ↔ 训练本）合并训练日志：卡片 RPE 优先，组次与状态互补，后提交状态覆盖。"""
    card_rpe_key = f"feishu_card_rpe:{user_id}:{local_date.isoformat()}"
    if source == "card" and rpe_score is not None:
        await upsert_idempotent_response(
            session,
            idempotency_key=card_rpe_key,
            event_type="feishu_card_rpe",
            snapshot={"rpe_score": rpe_score, "local_date": local_date.isoformat()},
        )

    plan_cond = WorkoutLog.plan_id.is_(None) if plan_id is None else WorkoutLog.plan_id == plan_id
    existing_stmt = select(WorkoutLog).where(
        WorkoutLog.user_id == user_id,
        plan_cond,
        WorkoutLog.day_index == day_index,
        WorkoutLog.local_date == local_date,
    )
    existing = (await session.execute(existing_stmt)).scalar_one_or_none()
    if existing is None:
        existing = await get_workout_log_on_date(session, user_id, local_date)

    if existing is None:
        row = WorkoutLog(
            id=f"wlog_{uuid4().hex[:12]}",
            user_id=user_id,
            plan_id=plan_id,
            day_index=day_index,
            local_date=local_date,
            status=status,
            rpe_score=rpe_score,
            sets_detail=list(sets_detail),
        )
        session.add(row)
        await session.flush()
        return row

    if existing.status != status:
        logger.info(
            "跨渠道训练日志状态合并(%s): user=%s date=%s %s -> %s",
            source,
            user_id,
            local_date.isoformat(),
            existing.status,
            status,
        )
    existing.status = status

    if source == "card":
        if rpe_score is not None:
            existing.rpe_score = rpe_score
        if sets_detail:
            existing.sets_detail = list(sets_detail)
    else:
        if sets_detail:
            existing.sets_detail = list(sets_detail)
        has_card_rpe = await get_idempotent_response(session, card_rpe_key) is not None
        if not (has_card_rpe and existing.rpe_score is not None) and rpe_score is not None:
            existing.rpe_score = rpe_score

    existing.recorded_at = datetime.now(UTC)
    await session.flush()
    return existing


async def enqueue_workout_status_writeback(
    session: AsyncSession,
    *,
    user_id: str,
    local_date: date,
    target_status: str,
) -> bool:
    """在卡片显式打卡/跳过同事务内入队训练本「完成状态」回写任务（唯一列归属例外）。"""
    if not _should_enqueue_workbook(user_id):
        return False
    date_str = local_date.isoformat()
    await enqueue_projection(
        session,
        job_type="workbook_writeback_status",
        entity_ref={
            "user_id": user_id,
            "local_date": date_str,
            "target_status": target_status,
        },
        dedupe_key=f"workbook_writeback_status:{user_id}:{date_str}",
    )
    return True


async def enqueue_workbook_readback_day(
    session: AsyncSession,
    *,
    user_id: str,
    local_date: date,
) -> bool:
    """入队单日训练本回读任务（Outbox 异步兜底）。"""
    if not _should_enqueue_workbook(user_id):
        return False
    date_str = local_date.isoformat()
    await enqueue_projection(
        session,
        job_type="workbook_readback_day",
        entity_ref={
            "user_id": user_id,
            "local_date": date_str,
        },
        dedupe_key=f"workbook_readback_day:{user_id}:{date_str}",
    )
    return True


async def has_completed_workout_on_date(
    session: AsyncSession,
    user_id: str,
    local_date: date,
) -> bool:
    """检查用户指定自然日是否已有已完成的训练打卡记录（防当日练完后计划被二次篡改）。"""
    stmt = (
        select(WorkoutLog.id)
        .where(
            WorkoutLog.user_id == user_id,
            WorkoutLog.local_date == local_date,
            WorkoutLog.status == "completed",
        )
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def has_any_workout_log_on_date(
    session: AsyncSession,
    user_id: str,
    local_date: date,
) -> bool:
    """检查用户指定自然日是否已有任意训练日志（completed/adjusted/skipped_recovery/skipped）。"""
    stmt = (
        select(WorkoutLog.id)
        .where(
            WorkoutLog.user_id == user_id,
            WorkoutLog.local_date == local_date,
        )
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def has_any_biometric_on_date(
    session: AsyncSession,
    user_id: str,
    local_date: date,
) -> bool:
    """检查用户指定自然日是否已有任意体征日志（用于晨间主动问候去重）。"""
    stmt = (
        select(BiometricLog.id)
        .where(
            BiometricLog.user_id == user_id,
            BiometricLog.local_date == local_date,
        )
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def get_latest_readiness_score_on_date(
    session: AsyncSession,
    user_id: str,
    local_date: date,
) -> int | None:
    """查询用户指定自然日最新一条体征日志的准备度分数（用于服务端红灯安全校验）。"""
    stmt = (
        select(BiometricLog.readiness_score)
        .where(
            BiometricLog.user_id == user_id,
            BiometricLog.local_date == local_date,
            BiometricLog.readiness_score.is_not(None),
        )
        .order_by(BiometricLog.recorded_at.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def mark_safety_blocked_day(
    session: AsyncSession,
    *,
    user_id: str,
    local_date: date,
    message: str,
) -> None:
    """记录用户指定自然日发生过医疗安全熔断，供按钮防线与主动关怀引擎统一读取。"""
    await upsert_idempotent_response(
        session,
        idempotency_key=f"safety_blocked_day:{user_id}:{local_date.isoformat()}",
        event_type="safety_blocked_day",
        snapshot={"message": message, "local_date": local_date.isoformat()},
    )


async def get_safety_blocked_day(
    session: AsyncSession,
    user_id: str,
    local_date: date,
) -> dict[str, Any] | None:
    """查询用户指定自然日是否发生过医疗安全熔断，命中返回快照字典。"""
    return await get_idempotent_response(
        session,
        f"safety_blocked_day:{user_id}:{local_date.isoformat()}",
    )


async def get_recent_workout_logs(
    session: AsyncSession,
    user_id: str,
    *,
    end_date: date,
    days: int = 14,
) -> list[WorkoutLog]:
    """查询截止 end_date 的近 N 天训练打卡日志（按日期与记录时间升序）。"""
    start_date = end_date - timedelta(days=max(days, 1) - 1)
    stmt = (
        select(WorkoutLog)
        .where(
            WorkoutLog.user_id == user_id,
            WorkoutLog.local_date >= start_date,
            WorkoutLog.local_date <= end_date,
        )
        .order_by(WorkoutLog.local_date.asc(), WorkoutLog.recorded_at.asc())
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_recent_diet_logs(
    session: AsyncSession,
    user_id: str,
    *,
    end_date: date,
    days: int = 14,
) -> list[DietLog]:
    """查询截止 end_date 的近 N 天饮食日志（按日期与记录时间升序）。"""
    start_date = end_date - timedelta(days=max(days, 1) - 1)
    stmt = (
        select(DietLog)
        .where(
            DietLog.user_id == user_id,
            DietLog.local_date >= start_date,
            DietLog.local_date <= end_date,
        )
        .order_by(DietLog.local_date.asc(), DietLog.recorded_at.asc())
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def update_active_plan_with_optimistic_lock(
    session: AsyncSession,
    *,
    plan_id: str,
    user_id: str,
    expected_version: int,
    workout_plan: dict[str, Any] | None = None,
    diet_plan: dict[str, Any] | None = None,
    tdee_target: float | None = None,
) -> int:
    """基于 plan_version 乐观锁原子更新生效计划，版本不匹配时抛出 409 冲突异常。"""
    values: dict[str, Any] = {
        "plan_version": ActivePlan.plan_version + 1,
        "updated_at": datetime.now(UTC),
    }
    if workout_plan is not None:
        values["workout_plan"] = workout_plan
    if diet_plan is not None:
        values["diet_plan"] = diet_plan
    if tdee_target is not None:
        values["tdee_target"] = Decimal(str(round(tdee_target, 1)))

    stmt = (
        update(ActivePlan)
        .where(
            ActivePlan.id == plan_id,
            ActivePlan.user_id == user_id,
            ActivePlan.plan_version == expected_version,
        )
        .values(**values)
    )
    res = await session.execute(stmt)
    if res.rowcount == 0:
        raise AppException(
            ErrorCode.PLAN_VERSION_CONFLICT,
            f"计划版本冲突：期望版本 {expected_version} 已过期，请刷新后重试",
        )
    if _should_enqueue_workbook(user_id):
        await enqueue_projection(
            session,
            job_type="workbook_sync_plan",
            entity_ref={
                "user_id": user_id,
                "entity_type": "active_plan",
                "entity_id": plan_id,
            },
            dedupe_key=f"workbook_sync_plan:{user_id}",
        )
    if _should_enqueue_calendar(user_id):
        await enqueue_projection(
            session,
            job_type="calendar_sync_plan",
            entity_ref={
                "user_id": user_id,
                "entity_type": "active_plan",
                "entity_id": plan_id,
            },
            dedupe_key=f"calendar_sync_plan:{user_id}",
        )
    if workout_plan is not None and _should_enqueue_docs(user_id):
        await enqueue_projection(
            session,
            job_type="docs_sync_exercise_manual",
            entity_ref={
                "user_id": user_id,
                "entity_type": "active_plan",
                "entity_id": plan_id,
            },
            dedupe_key=f"docs_sync_exercise_manual:{user_id}",
        )
    # 注意：日级调课不触发 pin_refresh，防止黄/红灯日子频繁发卡刷屏
    return expected_version + 1


async def add_coach_memory(
    session: AsyncSession,
    *,
    user_id: str,
    category: MemoryCategory,
    content: str,
    confidence: ConfidenceLevel = "medium",
) -> CoachMemory:
    """沉淀教练长期记忆：同 (user_id, category, content) 命中时自动去重并刷新时间戳。"""
    cleaned = content.strip()
    existing_stmt = select(CoachMemory).where(
        CoachMemory.user_id == user_id,
        CoachMemory.category == category,
        CoachMemory.content == cleaned,
    )
    existing = (await session.execute(existing_stmt)).scalar_one_or_none()
    if existing is not None:
        existing.confidence = confidence
        existing.updated_at = datetime.now(UTC)
        await session.flush()
        return existing

    row = CoachMemory(
        id=f"mem_{uuid4().hex[:12]}",
        user_id=user_id,
        category=category,
        content=cleaned,
        confidence=confidence,
    )
    session.add(row)
    await session.flush()
    return row


async def list_coach_memories(
    session: AsyncSession,
    user_id: str,
    *,
    limit: int = 15,
) -> list[CoachMemory]:
    """按更新时间倒序读取用户近期教练长期记忆。"""
    stmt = (
        select(CoachMemory)
        .where(CoachMemory.user_id == user_id)
        .order_by(CoachMemory.updated_at.desc())
        .limit(limit)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def list_coach_memories_ranked(
    session: AsyncSession,
    user_id: str,
    *,
    categories: Sequence[str] | None = None,
    limit: int = 10,
) -> list[CoachMemory]:
    """按置信度（high > medium > baseline）与更新时间倒序读取用户长期记忆。"""
    conf_rank = case(
        {"high": 3, "medium": 2, "baseline": 1},
        value=CoachMemory.confidence,
        else_=0,
    )
    stmt = select(CoachMemory).where(CoachMemory.user_id == user_id)
    if categories:
        stmt = stmt.where(CoachMemory.category.in_(list(categories)))
    stmt = stmt.order_by(conf_rank.desc(), CoachMemory.updated_at.desc()).limit(limit)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def list_active_non_sandbox_users(session: AsyncSession) -> list[User]:
    """列出全部未过期的正式（非沙盒）用户，供主动式心跳批量扫描。"""
    now = datetime.now(UTC)
    stmt = (
        select(User)
        .where(
            User.is_sandbox.is_(False),
            or_(User.expires_at.is_(None), User.expires_at > now),
        )
        .order_by(User.created_at.asc())
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


# =============================================================================
# M2a: 飞书多维表格训练本登记与投影映射表仓储接口
# =============================================================================


async def get_feishu_workbook(
    session: AsyncSession,
    user_id: str,
) -> FeishuWorkbook | None:
    """按用户主键查询已登记的飞书多维表格训练本。"""
    return await session.get(FeishuWorkbook, user_id)


async def upsert_feishu_workbook(
    session: AsyncSession,
    *,
    user_id: str,
    app_token: str,
    url: str,
    table_ids: dict[str, Any],
    schema_version: int = 1,
) -> FeishuWorkbook:
    """幂等登记或更新用户训练本元数据及分步初始化进度。"""
    now = datetime.now(UTC)
    stmt = (
        pg_insert(FeishuWorkbook)
        .values(
            user_id=user_id,
            app_token=app_token,
            url=url,
            table_ids=table_ids,
            schema_version=schema_version,
            updated_at=now,
        )
        .on_conflict_do_update(
            index_elements=[FeishuWorkbook.user_id],
            set_={
                "app_token": app_token,
                "url": url,
                "table_ids": table_ids,
                "schema_version": schema_version,
                "updated_at": now,
            },
        )
        .returning(FeishuWorkbook)
    )
    return (
        await session.scalars(
            select(FeishuWorkbook).from_statement(stmt).execution_options(populate_existing=True)
        )
    ).one()


async def get_projection_map(
    session: AsyncSession,
    *,
    user_id: str,
    entity_type: str,
    entity_id: str,
    target: str,
) -> ProjectionMap | None:
    """查询单个 PG 实体在指定外部投影目标上的映射记录。"""
    stmt = select(ProjectionMap).where(
        ProjectionMap.user_id == user_id,
        ProjectionMap.entity_type == entity_type,
        ProjectionMap.entity_id == entity_id,
        ProjectionMap.target == target,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_projection_maps(
    session: AsyncSession,
    *,
    user_id: str,
    target: str,
    entity_type: str | None = None,
) -> list[ProjectionMap]:
    """列出用户在某个投影目标下的全部映射记录。"""
    stmt = select(ProjectionMap).where(
        ProjectionMap.user_id == user_id,
        ProjectionMap.target == target,
    )
    if entity_type is not None:
        stmt = stmt.where(ProjectionMap.entity_type == entity_type)
    stmt = stmt.order_by(ProjectionMap.entity_id.asc())
    return list((await session.execute(stmt)).scalars().all())


async def upsert_projection_map(
    session: AsyncSession,
    *,
    user_id: str,
    entity_type: str,
    entity_id: str,
    target: str,
    target_id: str,
) -> None:
    """幂等写入或更新 PG 实体到外部投影 ID（record_id / event_id / message_id）的映射。"""
    now = datetime.now(UTC)
    stmt = (
        pg_insert(ProjectionMap)
        .values(
            id=f"pmap_{uuid4().hex[:12]}",
            user_id=user_id,
            entity_type=entity_type,
            entity_id=entity_id,
            target=target,
            target_id=target_id,
            updated_at=now,
        )
        .on_conflict_do_update(
            constraint="uq_projection_map_entity_target",
            set_={"target_id": target_id, "updated_at": now},
        )
    )
    await session.execute(stmt)


async def delete_projection_maps(
    session: AsyncSession,
    *,
    user_id: str,
    target: str,
    entity_ids: list[str],
) -> None:
    """按实体 ID 批量删除投影映射记录。"""
    if not entity_ids:
        return
    await session.execute(
        delete(ProjectionMap).where(
            ProjectionMap.user_id == user_id,
            ProjectionMap.target == target,
            ProjectionMap.entity_id.in_(entity_ids),
        )
    )


# =============================================================================
# M3a: 按自然日存储的日级调课覆盖表与生效课表单一读取真相源
# =============================================================================


async def get_daily_session_override(
    session: AsyncSession,
    user_id: str,
    local_date: date,
) -> DailySessionOverride | None:
    """查询用户指定自然日的日级调课覆盖记录。"""
    stmt = select(DailySessionOverride).where(
        DailySessionOverride.user_id == user_id,
        DailySessionOverride.local_date == local_date,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_daily_session_overrides(
    session: AsyncSession,
    user_id: str,
    *,
    start_date: date,
    end_date: date,
) -> dict[date, DailySessionOverride]:
    """批量查询用户在指定自然日区间内的全部日级调课覆盖，按 local_date 索引。"""
    stmt = (
        select(DailySessionOverride)
        .where(
            DailySessionOverride.user_id == user_id,
            DailySessionOverride.local_date >= start_date,
            DailySessionOverride.local_date <= end_date,
        )
        .order_by(DailySessionOverride.local_date.asc())
    )
    rows = list((await session.execute(stmt)).scalars().all())
    return {row.local_date: row for row in rows}


def resolve_effective_day_from_plan(
    workout_plan: WorkoutPlan,
    local_date: date,
    override: DailySessionOverride | None,
    *,
    active_plan_id: str | None = None,
) -> DailyWorkout | None:
    """按统一规则解析指定日期的生效课表：命中同计划非 keep 覆盖则返回覆盖课表，否则回落周模板。"""
    template_day = next(
        (day for day in workout_plan.weekly_schedule if day.day_index == local_date.isoweekday()),
        None,
    )
    if override is not None and (active_plan_id is None or override.plan_id == active_plan_id):
        if override.mode == "keep":
            return template_day
        return DailyWorkout.model_validate(override.adjusted_day)
    return template_day


async def get_effective_day(
    session: AsyncSession,
    user_id: str,
    local_date: date,
    *,
    active_plan: ActivePlan | None = None,
) -> DailyWorkout | None:
    """单一真相源：读取用户某自然日的生效训练课表（覆盖优先，否则回落周模板）。"""
    plan = active_plan if active_plan is not None else await get_active_plan(session, user_id)
    if plan is None or not plan.workout_plan:
        return None
    workout_plan = WorkoutPlan.model_validate(plan.workout_plan)
    override = await get_daily_session_override(session, user_id, local_date)
    return resolve_effective_day_from_plan(
        workout_plan,
        local_date,
        override,
        active_plan_id=plan.id,
    )


async def upsert_daily_session_override(
    session: AsyncSession,
    *,
    user_id: str,
    local_date: date,
    plan_id: str,
    plan_version: int,
    mode: OverrideMode,
    original_day: DailyWorkout,
    adjusted_day: DailyWorkout,
    source: str = "readiness_auto",
    start_time: str | None = None,
    update_start_time: bool = False,
) -> DailySessionOverride:
    """按 (user_id, local_date) 原子写入日级调课覆盖，并在同一事务内入队训练本/日历投影。"""
    now = datetime.now(UTC)
    original_dump = original_day.model_dump(mode="json")
    adjusted_dump = adjusted_day.model_dump(mode="json")
    update_fields: dict[str, Any] = {
        "plan_id": plan_id,
        "plan_version": plan_version,
        "mode": mode,
        "original_day": original_dump,
        "adjusted_day": adjusted_dump,
        "source": source,
        "updated_at": now,
    }
    if update_start_time:
        update_fields["start_time"] = start_time

    stmt = (
        pg_insert(DailySessionOverride)
        .values(
            id=f"ovr_{uuid4().hex[:12]}",
            user_id=user_id,
            local_date=local_date,
            plan_id=plan_id,
            plan_version=plan_version,
            mode=mode,
            original_day=original_dump,
            adjusted_day=adjusted_dump,
            start_time=start_time if update_start_time else None,
            source=source,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_update(
            constraint="uq_daily_session_overrides_user_date",
            set_=update_fields,
        )
        .returning(DailySessionOverride)
    )
    row = (
        await session.scalars(
            select(DailySessionOverride)
            .from_statement(stmt)
            .execution_options(populate_existing=True)
        )
    ).one()

    # 同事务入队训练本与日历同步；日级调课不递增 plan_version，也不触发 pin_refresh
    if _should_enqueue_workbook(user_id):
        await enqueue_projection(
            session,
            job_type="workbook_sync_plan",
            entity_ref={
                "user_id": user_id,
                "entity_type": "daily_override",
                "entity_id": local_date.isoformat(),
            },
            dedupe_key=f"workbook_sync_plan:{user_id}",
        )
    if _should_enqueue_calendar(user_id):
        await enqueue_projection(
            session,
            job_type="calendar_sync_plan",
            entity_ref={
                "user_id": user_id,
                "entity_type": "daily_override",
                "entity_id": local_date.isoformat(),
            },
            dedupe_key=f"calendar_sync_plan:{user_id}",
        )
    return row


async def upsert_daily_start_time_override(
    session: AsyncSession,
    *,
    user_id: str,
    local_date: date,
    start_time: str,
) -> DailySessionOverride | None:
    """按自然日写入当日训练改期时间（不影响长期 preferred_training_time），同事务入队日历同步。"""
    active_plan = await get_active_plan(session, user_id)
    if active_plan is None or not active_plan.workout_plan:
        return None

    existing = await get_daily_session_override(session, user_id, local_date)
    now = datetime.now(UTC)
    if existing is not None and existing.plan_id == active_plan.id:
        existing.start_time = start_time
        existing.updated_at = now
        await session.flush()
        row = existing
    else:
        workout_plan = WorkoutPlan.model_validate(active_plan.workout_plan)
        template_day = next(
            (
                day
                for day in workout_plan.weekly_schedule
                if day.day_index == local_date.isoweekday()
            ),
            None,
        )
        if template_day is None:
            return None
        row = await upsert_daily_session_override(
            session,
            user_id=user_id,
            local_date=local_date,
            plan_id=active_plan.id,
            plan_version=active_plan.plan_version,
            mode="keep",
            original_day=template_day,
            adjusted_day=template_day,
            source="calendar_reschedule",
            start_time=start_time,
            update_start_time=True,
        )
        return row

    if _should_enqueue_calendar(user_id):
        await enqueue_projection(
            session,
            job_type="calendar_sync_plan",
            entity_ref={
                "user_id": user_id,
                "entity_type": "daily_override_time",
                "entity_id": local_date.isoformat(),
            },
            dedupe_key=f"calendar_sync_plan:{user_id}",
        )
    return row


# =============================================================================
# M4b: 自由对话历史（chat_turns）、每日配额与最近周复盘读取
# =============================================================================

CHAT_TURN_MAX_CONTENT_LEN = 2000
CHAT_TURNS_RETENTION_LIMIT = 50


async def append_chat_turn(
    session: AsyncSession,
    *,
    user_id: str,
    role: Literal["user", "assistant"],
    content: str,
    created_at: datetime | None = None,
) -> ChatTurn:
    """追加单条自由对话记录（内容截断至 2000 字），并清理超出最近 50 条的旧记录。"""
    trimmed = content.strip()[:CHAT_TURN_MAX_CONTENT_LEN]
    row = ChatTurn(
        id=f"ct_{uuid4().hex[:12]}",
        user_id=user_id,
        role=role,
        content=trimmed,
        created_at=created_at or datetime.now(UTC),
    )
    session.add(row)
    await session.flush()

    keep_ids_subq = (
        select(ChatTurn.id)
        .where(ChatTurn.user_id == user_id)
        .order_by(ChatTurn.created_at.desc(), ChatTurn.id.desc())
        .limit(CHAT_TURNS_RETENTION_LIMIT)
    )
    await session.execute(
        delete(ChatTurn).where(
            ChatTurn.user_id == user_id,
            ChatTurn.id.not_in(keep_ids_subq),
        )
    )
    return row


async def list_recent_chat_turns(
    session: AsyncSession,
    user_id: str,
    *,
    limit: int = 12,
) -> list[ChatTurn]:
    """查询用户最近 N 条自由对话记录，并按时间升序返回供上下文拼接。"""
    stmt = (
        select(ChatTurn)
        .where(ChatTurn.user_id == user_id)
        .order_by(ChatTurn.created_at.desc(), ChatTurn.id.desc())
        .limit(limit)
    )
    rows = list((await session.execute(stmt)).scalars().all())
    rows.reverse()
    return rows


async def get_daily_free_chat_count(
    session: AsyncSession,
    user_id: str,
    local_date: date,
) -> int:
    """读取用户指定当地自然日已使用的自由对话模型调用次数。"""
    snap = await get_idempotent_response(
        session,
        f"free_chat_quota:{user_id}:{local_date.isoformat()}",
    )
    if not isinstance(snap, dict):
        return 0
    try:
        return int(snap.get("count", 0))
    except (TypeError, ValueError):
        return 0


async def increment_daily_free_chat_count(
    session: AsyncSession,
    user_id: str,
    local_date: date,
) -> int:
    """原子递增用户指定当地自然日的自由对话调用次数并返回最新计数。"""
    key = f"free_chat_quota:{user_id}:{local_date.isoformat()}"
    stmt = (
        select(EventIdempotencyLog)
        .where(EventIdempotencyLog.idempotency_key == key)
        .with_for_update()
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        new_count = 1
        await upsert_idempotent_response(
            session,
            idempotency_key=key,
            event_type="free_chat_quota",
            snapshot={"count": new_count, "local_date": local_date.isoformat()},
        )
        return new_count

    prev = 0
    if isinstance(row.response_snapshot, dict):
        try:
            prev = int(row.response_snapshot.get("count", 0))
        except (TypeError, ValueError):
            prev = 0
    new_count = prev + 1
    row.response_snapshot = {"count": new_count, "local_date": local_date.isoformat()}
    row.processed_at = datetime.now(UTC)
    await session.flush()
    return new_count


async def get_latest_weekly_review_summary(
    session: AsyncSession,
    user_id: str,
) -> dict[str, Any] | None:
    """读取用户最近一次周复盘快照（兼容主动推送冷却记录与菜单触发缓存）。"""
    stmt = (
        select(EventIdempotencyLog)
        .where(
            or_(
                EventIdempotencyLog.idempotency_key == f"latest_weekly_review:{user_id}",
                EventIdempotencyLog.idempotency_key.like(f"proactive:{user_id}:%:weekly_review"),
            )
        )
        .order_by(EventIdempotencyLog.processed_at.desc())
        .limit(1)
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None or not isinstance(row.response_snapshot, dict):
        return None
    snap = row.response_snapshot
    if isinstance(snap.get("payload"), dict):
        return dict(snap["payload"])
    return dict(snap)
