from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exceptions import AppException, ErrorCode
from app.core.models import ActivePlan, ThreadRun, User, UserProfileModel
from app.schemas.fitness import UserProfile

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
