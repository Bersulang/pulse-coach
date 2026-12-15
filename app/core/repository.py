from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import AppException, ErrorCode
from app.core.models import (
    ActivePlan,
    DietLog,
    EventIdempotencyLog,
    ThreadRun,
    User,
    UserProfileModel,
)
from app.schemas.diet import LoggingPrecision, MealFoodEstimate
from app.schemas.fitness import MealType, UserProfile

_DEFAULT_TIMEZONE = "Asia/Shanghai"
_USER_THREAD_TTL = timedelta(hours=24)
_SANDBOX_TTL = timedelta(hours=1)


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
