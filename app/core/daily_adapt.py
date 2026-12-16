from datetime import date, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graphs import build_daily_autoregulation_graph
from app.core.models import BiometricLog
from app.core.repository import (
    ensure_user,
    get_active_plan,
    get_daily_session_override,
    get_effective_day,
    get_recent_biometric_logs,
    get_recent_workout_logs,
    get_user_profile,
    has_completed_workout_on_date,
    mark_safety_blocked_day,
    resolve_local_date,
    upsert_biometric_log,
    upsert_daily_session_override,
)
from app.schemas.fitness import DailyWorkout, WorkoutPlan
from app.schemas.telemetry import BiometricInput, DailyAdaptResult, OverrideMode

_daily_graph = build_daily_autoregulation_graph()


def serialize_biometrics(rows: list[BiometricLog]) -> list[dict[str, Any]]:
    """将 BiometricLog ORM 行序列化为 readiness/progression 纯工具可读字典列表。"""
    return [
        {
            "local_date": row.local_date,
            "source": row.source,
            "weight_kg": float(row.weight_kg) if row.weight_kg is not None else None,
            "sleep_hours": float(row.sleep_hours) if row.sleep_hours is not None else None,
            "rhr": row.rhr,
            "hrv": float(row.hrv) if row.hrv is not None else None,
            "readiness_score": row.readiness_score,
        }
        for row in rows
    ]


def count_consecutive_red_days(rows: list[BiometricLog], local_date: date) -> int:
    """统计截止昨日（不含今日）连续出现红灯（readiness_score < 50）的自然日数。"""
    by_day: dict[date, int] = {}
    for row in rows:
        if row.local_date < local_date and row.readiness_score is not None:
            prev = by_day.get(row.local_date)
            by_day[row.local_date] = (
                row.readiness_score if prev is None else min(prev, row.readiness_score)
            )
    consecutive = 0
    cursor = local_date - timedelta(days=1)
    while by_day.get(cursor, 100) < 50:
        consecutive += 1
        cursor -= timedelta(days=1)
    return consecutive


async def run_daily_adapt_service(
    session: AsyncSession,
    *,
    user_id: str,
    is_sandbox: bool,
    bio: BiometricInput,
    override_source: str = "readiness_auto",
    commit: bool = True,
) -> DailyAdaptResult:
    """统一日级体征自适配服务：安全前置 → 准备度评估 → 体征入库 → 按日覆盖落库（不改周模板）。"""
    await ensure_user(session, user_id, is_sandbox=is_sandbox)
    profile = await get_user_profile(session, user_id)
    active_plan = await get_active_plan(session, user_id)

    tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
    local_date = resolve_local_date(tz_name, bio.local_date)
    today_day_index = local_date.isoweekday()

    recent_bios = await get_recent_biometric_logs(session, user_id, end_date=local_date, days=14)
    recent_workouts = await get_recent_workout_logs(session, user_id, end_date=local_date, days=14)
    already_completed = await has_completed_workout_on_date(session, user_id, local_date)
    effective_today = await get_effective_day(
        session,
        user_id,
        local_date,
        active_plan=active_plan,
    )

    previous_readiness_score: int | None = None
    for row in recent_bios:
        if row.local_date == local_date and row.readiness_score is not None:
            previous_readiness_score = row.readiness_score

    prev_workout_rpe: int | None = None
    for wlog in reversed(recent_workouts):
        if wlog.local_date < local_date and wlog.rpe_score is not None:
            prev_workout_rpe = wlog.rpe_score
            break

    active_workout_plan = (
        WorkoutPlan.model_validate(active_plan.workout_plan)
        if (active_plan is not None and active_plan.workout_plan)
        else None
    )

    graph_out = await _daily_graph.ainvoke(
        {
            "local_date": local_date,
            "today_day_index": today_day_index,
            "today_input": bio.model_copy(update={"local_date": local_date}),
            "user_profile": profile,
            "active_workout_plan": active_workout_plan,
            "effective_today_workout": effective_today,
            "history_biometrics": serialize_biometrics(recent_bios),
            "previous_readiness_score": previous_readiness_score,
            "prev_workout_rpe": prev_workout_rpe,
            "already_completed_today": already_completed,
            "consecutive_red_days": count_consecutive_red_days(recent_bios, local_date),
        }
    )

    daily_res: DailyAdaptResult = graph_out["result"]
    if daily_res.safety_blocked:
        # 持久化当日安全熔断标记，防止旧卡片按钮或主动提醒绕过医疗安全红线
        await mark_safety_blocked_day(
            session,
            user_id=user_id,
            local_date=local_date,
            message=daily_res.safety_message or daily_res.adjustment_summary,
        )
        if commit:
            await session.commit()
        return daily_res

    await upsert_biometric_log(
        session,
        user_id=user_id,
        local_date=local_date,
        data=bio.model_copy(update={"local_date": local_date}),
        readiness_score=daily_res.readiness.score if daily_res.readiness is not None else None,
    )

    original_day: DailyWorkout | None = graph_out.get("original_day")
    override_mode: OverrideMode | None = graph_out.get("override_mode")
    if (
        daily_res.plan_adjusted
        and override_mode is not None
        and original_day is not None
        and daily_res.adjusted_day is not None
        and active_plan is not None
    ):
        await upsert_daily_session_override(
            session,
            user_id=user_id,
            local_date=local_date,
            plan_id=active_plan.id,
            plan_version=active_plan.plan_version,
            mode=override_mode,
            original_day=original_day,
            adjusted_day=daily_res.adjusted_day,
            source=override_source,
        )
        # 日级调课仅写入当日覆盖表，周模板与 plan_version 保持不变
        daily_res = daily_res.model_copy(update={"plan_version": active_plan.plan_version})
    elif (
        daily_res.readiness is not None
        and daily_res.readiness.zone == "green"
        and not daily_res.already_completed_today
        and not daily_res.debounced_no_change
        and active_plan is not None
    ):
        # 重评转绿：若早先为自动降载/恢复覆盖则撤销并恢复原计划；若为用户手动按钮选择则保留
        existing_override = await get_daily_session_override(session, user_id, local_date)
        if (
            existing_override is not None
            and existing_override.plan_id == active_plan.id
            and existing_override.mode != "keep"
        ):
            if existing_override.source == "readiness_button":
                kept_day = DailyWorkout.model_validate(existing_override.adjusted_day)
                daily_res = daily_res.model_copy(
                    update={
                        "plan_adjusted": False,
                        "plan_version": active_plan.plan_version,
                        "adjusted_day": kept_day,
                        "adjustment_summary": (
                            "今日恢复度已转绿，但已保留你之前的选择，不覆盖你手动确认的今日课表。"
                        ),
                    }
                )
            else:
                restore_day = original_day or DailyWorkout.model_validate(
                    existing_override.original_day
                )
                await upsert_daily_session_override(
                    session,
                    user_id=user_id,
                    local_date=local_date,
                    plan_id=active_plan.id,
                    plan_version=active_plan.plan_version,
                    mode="keep",
                    original_day=restore_day,
                    adjusted_day=restore_day,
                    source="readiness_auto",
                )
                daily_res = daily_res.model_copy(
                    update={
                        "plan_adjusted": True,
                        "plan_version": active_plan.plan_version,
                        "adjusted_day": restore_day,
                        "adjustment_summary": (
                            "状态已恢复绿灯，已自动撤销早先的降载覆盖并恢复原定计划。"
                        ),
                    }
                )
        else:
            daily_res = daily_res.model_copy(update={"plan_version": active_plan.plan_version})
    elif active_plan is not None and daily_res.plan_version is None:
        daily_res = daily_res.model_copy(update={"plan_version": active_plan.plan_version})

    if commit:
        await session.commit()
    return daily_res
