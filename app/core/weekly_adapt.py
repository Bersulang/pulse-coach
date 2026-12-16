from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graphs.adaptive_loops import build_weekly_adaptation_graph
from app.common.exceptions import AppException, ErrorCode
from app.core.daily_adapt import serialize_biometrics
from app.core.models import ActivePlan, DailySessionOverride
from app.core.repository import (
    get_active_plan,
    get_recent_biometric_logs,
    get_recent_diet_logs,
    get_recent_workout_logs,
    get_user_profile,
    resolve_local_date,
    update_active_plan_with_optimistic_lock,
    upsert_daily_session_override,
    upsert_idempotent_response,
)
from app.schemas.fitness import GoalPolicy, UserProfile, WorkoutPlan
from app.schemas.telemetry import OverrideMode, WeeklyAdaptResult
from app.tools.metabolism import build_goal_policy
from app.tools.progression import apply_weekly_progress_to_plan
from app.tools.readiness import build_deload_day, compute_daily_override

WEEKLY_REVIEW_EXPIRY_DAYS = 7
_DEFAULT_TIMEZONE = "Asia/Shanghai"

_weekly_graph = build_weekly_adaptation_graph()


@dataclass(frozen=True)
class WeeklyAdoptOutcome:
    """周复盘「采纳」执行结果摘要。"""

    applied: bool
    expired: bool = False
    diet_break_manual: bool = False
    plan_version_bumped: bool = False
    new_plan_version: int | None = None
    tdee_updated: bool = False
    new_tdee_target: float | None = None
    progress_changes: tuple[str, ...] = ()
    deload_dates: tuple[str, ...] = ()
    recomputed_overrides: int = 0
    summary: str = ""


def _resolve_tz(timezone_name: str) -> ZoneInfo:
    key = (timezone_name or "").strip() or _DEFAULT_TIMEZONE
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return ZoneInfo(_DEFAULT_TIMEZONE)


def _normalize_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _resolve_goal_policy(active_plan: ActivePlan, profile: UserProfile) -> GoalPolicy:
    if active_plan.goal_policy:
        try:
            return GoalPolicy.model_validate(active_plan.goal_policy)
        except ValidationError:
            pass
    policy, _ = build_goal_policy(profile)
    return policy


def is_weekly_review_actionable(review: WeeklyAdaptResult | dict[str, Any]) -> bool:
    """判断周复盘是否包含可采纳的变更建议（maintain 且 TDEE 未调时为纯信息卡，不带按钮）。"""
    if isinstance(review, WeeklyAdaptResult):
        return bool(review.tdee_adjusted or review.progression_action != "maintain")
    tdee_adjusted = bool(review.get("tdee_adjusted", False))
    action = str(review.get("progression_action") or "maintain")
    return bool(tdee_adjusted or action != "maintain")


def serialize_weekly_review_snapshot(
    result: WeeklyAdaptResult,
    *,
    created_at_utc: datetime | None = None,
) -> dict[str, Any]:
    """将周复盘结果序列化为卡片渲染与服务端缓存通用的 JSON 快照。"""
    snapshot = result.model_dump(mode="json")
    snapshot["actionable"] = is_weekly_review_actionable(result)
    snapshot["created_at_utc"] = _normalize_utc(created_at_utc).isoformat()
    return snapshot


async def run_weekly_adapt_service(
    session: AsyncSession,
    *,
    user_id: str,
    evaluated_date: date | None = None,
    history_days_override: int | None = None,
    consecutive_deficit_weeks: int = 0,
    apply_update: bool = False,
    now_utc: datetime | None = None,
) -> tuple[WeeklyAdaptResult, ActivePlan, UserProfile]:
    """共享周级自适应复盘服务：供 REST 接口、周日 20:00 主动推送与菜单入口统一调用。"""
    profile = await get_user_profile(session, user_id)
    active_plan = await get_active_plan(session, user_id)
    if profile is None or active_plan is None:
        raise AppException(
            ErrorCode.VALIDATION_ERROR,
            "当前缺少用户画像或生效计划，无法执行周级自适应复盘",
        )

    effective_now = _normalize_utc(now_utc)
    tz_name = profile.timezone or _DEFAULT_TIMEZONE
    if evaluated_date is not None:
        eval_date = evaluated_date
    elif now_utc is not None:
        eval_date = effective_now.astimezone(_resolve_tz(tz_name)).date()
    else:
        eval_date = resolve_local_date(tz_name)

    goal_policy = _resolve_goal_policy(active_plan, profile)
    diet_plan_dict = active_plan.diet_plan or {}
    current_tdee = (
        float(active_plan.tdee_target)
        if active_plan.tdee_target is not None
        else float(diet_plan_dict.get("target_calories", 2000.0))
    )
    bmr = float(active_plan.bmr) if active_plan.bmr is not None else 1500.0

    if history_days_override is not None:
        history_days = history_days_override
    elif active_plan.created_at is not None:
        created_utc = _normalize_utc(active_plan.created_at)
        history_days = max(1, (effective_now - created_utc).days + 1)
    else:
        history_days = 1

    bio_rows = await get_recent_biometric_logs(session, user_id, end_date=eval_date, days=21)
    diet_rows = await get_recent_diet_logs(session, user_id, end_date=eval_date, days=14)
    workout_rows = await get_recent_workout_logs(session, user_id, end_date=eval_date, days=14)

    graph_out = await _weekly_graph.ainvoke(
        {
            "evaluated_date": eval_date,
            "user_profile": profile,
            "goal_policy": goal_policy,
            "current_tdee_target": current_tdee,
            "bmr": bmr,
            "history_days": history_days,
            "biometric_logs": serialize_biometrics(bio_rows),
            "diet_logs": [
                {
                    "local_date": row.local_date,
                    "logging_precision": row.logging_precision,
                    "calories": float(row.calories),
                }
                for row in diet_rows
            ],
            "workout_logs": [
                {
                    "local_date": row.local_date,
                    "status": row.status,
                    "rpe_score": row.rpe_score,
                    "sets_detail": row.sets_detail,
                }
                for row in workout_rows
            ],
            "consecutive_deficit_weeks": consecutive_deficit_weeks,
        }
    )

    result: WeeklyAdaptResult = graph_out["result"]
    if apply_update and result.tdee_adjusted and result.new_tdee_target is not None:
        updated_diet_plan: dict[str, Any] | None = None
        if active_plan.diet_plan:
            updated_diet_plan = dict(active_plan.diet_plan)
            updated_diet_plan["target_calories"] = result.new_tdee_target
        await update_active_plan_with_optimistic_lock(
            session,
            plan_id=active_plan.id,
            user_id=user_id,
            expected_version=active_plan.plan_version,
            diet_plan=updated_diet_plan,
            tdee_target=result.new_tdee_target,
        )
        await session.commit()

    return result, active_plan, profile


async def _recompute_future_overrides(
    session: AsyncSession,
    *,
    user_id: str,
    plan_id: str,
    new_plan_version: int,
    updated_workout_plan: WorkoutPlan,
    after_date: date,
) -> int:
    """同 plan_id 周模板递增 plan_version 后，仅重算 local_date > today 的非周减载覆盖。"""
    stmt = (
        select(DailySessionOverride)
        .where(
            DailySessionOverride.user_id == user_id,
            DailySessionOverride.plan_id == plan_id,
            DailySessionOverride.local_date > after_date,
            DailySessionOverride.source != "weekly_deload",
        )
        .order_by(DailySessionOverride.local_date.asc())
    )
    overrides = list((await session.execute(stmt)).scalars().all())
    if not overrides:
        return 0

    schedule_by_day = {day.day_index: day for day in updated_workout_plan.weekly_schedule}
    now = datetime.now(UTC)
    recomputed = 0
    for ovr in overrides:
        template_day = schedule_by_day.get(ovr.local_date.isoweekday())
        if template_day is None:
            continue
        mode = cast(OverrideMode, ovr.mode)
        new_adjusted = compute_daily_override(template_day, mode=mode)
        ovr.plan_version = new_plan_version
        ovr.original_day = template_day.model_dump(mode="json")
        ovr.adjusted_day = new_adjusted.model_dump(mode="json")
        ovr.updated_at = now
        recomputed += 1

    if recomputed > 0:
        await session.flush()
    return recomputed


async def adopt_weekly_review_service(
    session: AsyncSession,
    *,
    user_id: str,
    review_snapshot: dict[str, Any],
    today_override: date | None = None,
) -> WeeklyAdoptOutcome:
    """在单事务内落地周复盘「采纳」建议（不自动提交，由调用方与幂等占位同事务提交）。"""
    profile = await get_user_profile(session, user_id)
    active_plan = await get_active_plan(session, user_id)
    if active_plan is None:
        return WeeklyAdoptOutcome(
            applied=False,
            summary="当前没有生效中的训练计划，无法采纳该周复盘建议。",
        )

    tz_name = profile.timezone if (profile and profile.timezone) else _DEFAULT_TIMEZONE
    today = resolve_local_date(tz_name, today_override)

    eval_date_raw = str(review_snapshot.get("evaluated_date") or "").strip()
    eval_date: date
    if eval_date_raw:
        try:
            eval_date = date.fromisoformat(eval_date_raw)
        except ValueError:
            eval_date = today
    else:
        eval_date = today

    if (today - eval_date).days > WEEKLY_REVIEW_EXPIRY_DAYS:
        return WeeklyAdoptOutcome(
            applied=False,
            expired=True,
            summary="该复盘建议已过期，请等下周复盘。",
        )

    progression_action = str(review_snapshot.get("progression_action") or "maintain")
    tdee_adjusted = bool(review_snapshot.get("tdee_adjusted", False))
    new_tdee_raw = review_snapshot.get("new_tdee_target")
    new_tdee: float | None = None
    if new_tdee_raw is not None and not isinstance(new_tdee_raw, bool):
        try:
            new_tdee = round(float(new_tdee_raw), 1)
        except (TypeError, ValueError):
            new_tdee = None

    # Diet Break 仅记录确认，不自动改动每日热量目标
    if progression_action == "diet_break":
        await upsert_idempotent_response(
            session,
            idempotency_key=f"weekly_review_adopted:{user_id}:{eval_date.isoformat()}",
            event_type="weekly_review_adopted",
            snapshot={
                "evaluated_date": eval_date.isoformat(),
                "progression_action": progression_action,
                "diet_break_manual": True,
            },
        )
        target_hint = f"（参考维持热量约 **{new_tdee:.0f} kcal**）" if new_tdee is not None else ""
        return WeeklyAdoptOutcome(
            applied=True,
            diet_break_manual=True,
            new_plan_version=active_plan.plan_version,
            summary=(
                "已记录你确认下周执行 1 周 Diet Break。"
                f"Diet Break 需要手动执行{target_hint}，系统未自动修改你的每日热量目标。"
            ),
        )

    updated_diet_plan: dict[str, Any] | None = None
    tdee_to_write: float | None = None
    tdee_updated = False
    if tdee_adjusted and new_tdee is not None:
        tdee_to_write = new_tdee
        if active_plan.diet_plan:
            updated_diet_plan = dict(active_plan.diet_plan)
            updated_diet_plan["target_calories"] = tdee_to_write
        tdee_updated = True

    updated_workout_plan_obj: WorkoutPlan | None = None
    progress_changes: list[str] = []
    if progression_action == "progress" and active_plan.workout_plan:
        workout_plan = WorkoutPlan.model_validate(active_plan.workout_plan)
        recent_workouts = await get_recent_workout_logs(
            session,
            user_id,
            end_date=eval_date,
            days=7,
        )
        candidate_plan, progress_changes = apply_weekly_progress_to_plan(
            workout_plan,
            recent_workouts,
            evaluated_date=eval_date,
        )
        if progress_changes:
            updated_workout_plan_obj = candidate_plan

    new_plan_version = active_plan.plan_version
    plan_version_bumped = False
    recomputed_overrides = 0

    if tdee_updated or updated_workout_plan_obj is not None:
        new_plan_version = await update_active_plan_with_optimistic_lock(
            session,
            plan_id=active_plan.id,
            user_id=user_id,
            expected_version=active_plan.plan_version,
            workout_plan=(
                updated_workout_plan_obj.model_dump(mode="json")
                if updated_workout_plan_obj is not None
                else None
            ),
            diet_plan=updated_diet_plan,
            tdee_target=tdee_to_write,
        )
        plan_version_bumped = True
        # 不在此入队 pin_refresh：避免周日晚采纳与次日周一 08:00 置顶刷新在 12h 内连发两张课表
        if updated_workout_plan_obj is not None:
            recomputed_overrides = await _recompute_future_overrides(
                session,
                user_id=user_id,
                plan_id=active_plan.id,
                new_plan_version=new_plan_version,
                updated_workout_plan=updated_workout_plan_obj,
                after_date=today,
            )

    deload_dates: list[str] = []
    if progression_action == "deload" and active_plan.workout_plan:
        base_workout = updated_workout_plan_obj or WorkoutPlan.model_validate(
            active_plan.workout_plan
        )
        next_monday = eval_date + timedelta(days=7 - eval_date.weekday())
        schedule_by_day = {day.day_index: day for day in base_workout.weekly_schedule}
        for offset in range(7):
            cur_date = next_monday + timedelta(days=offset)
            if cur_date < today:
                continue
            template_day = schedule_by_day.get(cur_date.isoweekday())
            if template_day is None:
                continue
            await upsert_daily_session_override(
                session,
                user_id=user_id,
                local_date=cur_date,
                plan_id=active_plan.id,
                plan_version=new_plan_version,
                mode="deload",
                original_day=template_day,
                adjusted_day=build_deload_day(template_day),
                source="weekly_deload",
            )
            deload_dates.append(cur_date.isoformat())

    lines: list[str] = []
    if tdee_updated and tdee_to_write is not None:
        prev_tdee = review_snapshot.get("previous_tdee_target")
        if prev_tdee is not None:
            lines.append(
                f"- **每日热量目标**：{float(prev_tdee):.0f} → **{tdee_to_write:.0f} kcal**"
            )
        else:
            lines.append(f"- **每日热量目标**：已更新为 **{tdee_to_write:.0f} kcal**")

    if progress_changes:
        lines.append("- **下周动作渐进已写入模板**：")
        lines.extend(f"  - {item}" for item in progress_changes)
    elif progression_action == "progress":
        lines.append(
            "- **训练渐进**：已确认下周渐进节奏；本周暂无记录到完整达标组次明细，模板参数保持不变。"
        )

    if deload_dates:
        lines.append(
            f"- **下周减载周已安排**：已为下周 {len(deload_dates)} 个训练日"
            f"（{', '.join(deload_dates)}）写入降载覆盖，不影响原有周模板。"
        )

    if plan_version_bumped:
        lines.append(f"- **计划版本**：已升级至 **v{new_plan_version}**，训练本与日历将自动同步。")
    if recomputed_overrides > 0:
        lines.append(
            f"- **未来调课同步**：已基于新模板重算 {recomputed_overrides} 条未来调课记录。"
        )

    if not lines:
        lines.append("当前复盘无须变更计划参数，已保留现有安排。")

    await upsert_idempotent_response(
        session,
        idempotency_key=f"weekly_review_adopted:{user_id}:{eval_date.isoformat()}",
        event_type="weekly_review_adopted",
        snapshot={
            "evaluated_date": eval_date.isoformat(),
            "progression_action": progression_action,
            "tdee_updated": tdee_updated,
            "new_tdee_target": tdee_to_write,
            "progress_changes": list(progress_changes),
            "deload_dates": list(deload_dates),
        },
    )

    return WeeklyAdoptOutcome(
        applied=True,
        plan_version_bumped=plan_version_bumped,
        new_plan_version=new_plan_version,
        tdee_updated=tdee_updated,
        new_tdee_target=tdee_to_write,
        progress_changes=tuple(progress_changes),
        deload_dates=tuple(deload_dates),
        recomputed_overrides=recomputed_overrides,
        summary="\n".join(lines),
    )
