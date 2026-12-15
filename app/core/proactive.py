from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.models import ActivePlan, EventIdempotencyLog
from app.core.repository import (
    get_active_plan,
    get_idempotent_response,
    get_recent_biometric_logs,
    get_recent_diet_logs,
    get_recent_workout_logs,
    get_user_profile,
    has_completed_workout_on_date,
    list_active_non_sandbox_users,
    save_idempotent_response,
)
from app.schemas.fitness import GoalPolicy, UserProfile
from app.schemas.telemetry import HeartbeatEvent, HeartbeatResult
from app.tools.metabolism import build_goal_policy
from app.tools.progression import evaluate_weekly_adaptation

QUIET_START_TIME = (22, 30)
QUIET_END_TIME = (7, 30)
MAX_DAILY_PROACTIVE_MESSAGES = 3
INACTIVITY_DAYS_THRESHOLD = 3

_DEFAULT_TIMEZONE = "Asia/Shanghai"
_ProactiveEventType = Literal["morning_readiness", "inactivity_care", "weekly_digest"]


def _resolve_timezone(timezone_name: str) -> ZoneInfo:
    """解析 IANA 时区，非法或空串统一回退至 Asia/Shanghai。"""
    tz_key = (timezone_name or "").strip() or _DEFAULT_TIMEZONE
    try:
        return ZoneInfo(tz_key)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return ZoneInfo(_DEFAULT_TIMEZONE)


def _normalize_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def is_quiet_hours(timezone_name: str, now_utc: datetime | None = None) -> bool:
    """判断用户当地当前时间是否处于免打扰静默窗口（22:30 至次日 07:30）。"""
    effective_utc = _normalize_utc(now_utc)
    local_now = effective_utc.astimezone(_resolve_timezone(timezone_name))
    current_hm = (local_now.hour, local_now.minute)
    return current_hm >= QUIET_START_TIME or current_hm < QUIET_END_TIME


async def count_daily_proactive_sent(
    session: AsyncSession,
    user_id: str,
    local_date: date,
) -> int:
    """统计用户在指定当地自然日内已发出的主动式关怀消息条数（复用幂等表，零新建表）。"""
    prefix = f"proactive:{user_id}:{local_date.isoformat()}:%"
    stmt = (
        select(func.count())
        .select_from(EventIdempotencyLog)
        .where(EventIdempotencyLog.idempotency_key.like(prefix))
    )
    count = (await session.execute(stmt)).scalar_one()
    return int(count or 0)


def _is_plan_eligible_for_inactivity(
    active_plan: ActivePlan | None,
    effective_now: datetime,
    *,
    explicit_now: bool,
) -> bool:
    """判断生效计划是否满足连续断更关怀条件（线上需创建满 3 天，指定时间评估时放行）。"""
    if active_plan is None:
        return False
    created_at = active_plan.created_at
    if created_at is None:
        return True
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    if (effective_now - created_at) >= timedelta(days=INACTIVITY_DAYS_THRESHOLD):
        return True
    return explicit_now


def _resolve_goal_policy(active_plan: ActivePlan, profile: UserProfile) -> GoalPolicy | None:
    if active_plan.goal_policy:
        try:
            return GoalPolicy.model_validate(active_plan.goal_policy)
        except Exception:
            pass
    if profile.goal is not None and profile.weight_kg is not None and profile.height_cm is not None:
        policy, _ = build_goal_policy(profile)
        return policy
    return None


async def run_proactive_heartbeat(
    session: AsyncSession,
    *,
    now_utc: datetime | None = None,
    user_ids: Sequence[str] | None = None,
    notify_fn: Callable[[str, str, str], Awaitable[None]] | None = None,
) -> HeartbeatResult:
    """执行主动式心跳扫描：遵守当地静默期、每日 3 条封顶与同事件 24h 冷却去重。"""
    explicit_now = now_utc is not None
    effective_now = _normalize_utc(now_utc)

    if user_ids is not None:
        target_user_ids = list(user_ids)
    else:
        users = await list_active_non_sandbox_users(session)
        target_user_ids = [u.id for u in users]

    notifications_sent = 0
    skipped_quiet_hours = 0
    skipped_cooldown = 0
    events: list[HeartbeatEvent] = []
    any_saved = False

    for uid in target_user_ids:
        profile = await get_user_profile(session, uid)
        tz_name = profile.timezone if (profile and profile.timezone) else _DEFAULT_TIMEZONE

        if is_quiet_hours(tz_name, effective_now):
            skipped_quiet_hours += 1
            events.append(
                HeartbeatEvent(
                    user_id=uid,
                    event_type="morning_readiness",
                    sent=False,
                    reason="quiet_hours",
                )
            )
            continue

        local_now = effective_now.astimezone(_resolve_timezone(tz_name))
        today = local_now.date()
        sent_today = await count_daily_proactive_sent(session, uid, today)

        async def _try_dispatch(
            event_type: _ProactiveEventType,
            message: str,
            *,
            _uid: str = uid,
            _today: date = today,
        ) -> bool:
            nonlocal sent_today, notifications_sent, skipped_cooldown, any_saved

            if sent_today >= MAX_DAILY_PROACTIVE_MESSAGES:
                events.append(
                    HeartbeatEvent(
                        user_id=_uid,
                        event_type=event_type,
                        sent=False,
                        reason="daily_cap_reached",
                    )
                )
                return False

            cooldown_key = f"proactive:{_uid}:{_today.isoformat()}:{event_type}"
            if await get_idempotent_response(session, cooldown_key) is not None:
                skipped_cooldown += 1
                events.append(
                    HeartbeatEvent(
                        user_id=_uid,
                        event_type=event_type,
                        sent=False,
                        reason="cooldown",
                    )
                )
                return False

            await save_idempotent_response(
                session,
                idempotency_key=cooldown_key,
                event_type=f"proactive_{event_type}",
                snapshot={"message": message},
            )
            any_saved = True
            if notify_fn is not None:
                await notify_fn(_uid, event_type, message)

            sent_today += 1
            notifications_sent += 1
            events.append(
                HeartbeatEvent(
                    user_id=_uid,
                    event_type=event_type,
                    sent=True,
                    reason="dispatched",
                    message=message,
                )
            )
            return True

        active_plan = await get_active_plan(session, uid)

        # Trigger 1: 早间低准备度主动关怀（今日未完成训练且准备度 < 75）
        today_bios = await get_recent_biometric_logs(session, uid, end_date=today, days=1)
        low_scores = [
            bio.readiness_score
            for bio in today_bios
            if bio.readiness_score is not None and bio.readiness_score < 75
        ]
        if low_scores and not await has_completed_workout_on_date(session, uid, today):
            min_score = min(low_scores)
            if min_score < 50:
                readiness_msg = (
                    f"早安！监测到你今日恢复准备度偏低（{min_score} 分），"
                    "建议优先安排轻松步行或动态拉伸；如果身体疲惫，直接回复我为你顺延主课。"
                )
            else:
                readiness_msg = (
                    f"早安！监测到你今日恢复准备度为 {min_score} 分（略偏疲劳），"
                    "建议今日适当缩减组数并控制强度，随时告诉我你的体感状态。"
                )
            await _try_dispatch("morning_readiness", readiness_msg)

        # Trigger 2: 连续断更温和关怀（近 3 天无训练与饮食记录且存在生效计划）
        recent_workouts = await get_recent_workout_logs(
            session,
            uid,
            end_date=today,
            days=INACTIVITY_DAYS_THRESHOLD,
        )
        recent_diets = await get_recent_diet_logs(
            session,
            uid,
            end_date=today,
            days=INACTIVITY_DAYS_THRESHOLD,
        )
        if (
            not recent_workouts
            and not recent_diets
            and _is_plan_eligible_for_inactivity(
                active_plan,
                effective_now,
                explicit_now=explicit_now,
            )
        ):
            care_msg = (
                "最近几天比较忙吗？偶尔中断完全没关系，不需要有心理负担。"
                "随时可以从一次 15 分钟轻松热身或拍一餐饭重新开启节奏，我一直在这儿陪你。"
            )
            await _try_dispatch("inactivity_care", care_msg)

        # Trigger 3: 周日晚间复盘简报（当地时间周日 19:00 及以后）
        if (
            local_now.weekday() == 6
            and local_now.hour >= 19
            and active_plan is not None
            and profile is not None
        ):
            policy = _resolve_goal_policy(active_plan, profile)
            if policy is not None:
                bio_21d = await get_recent_biometric_logs(session, uid, end_date=today, days=21)
                diet_14d = await get_recent_diet_logs(session, uid, end_date=today, days=14)
                workout_14d = await get_recent_workout_logs(session, uid, end_date=today, days=14)

                diet_plan_dict = active_plan.diet_plan or {}
                current_tdee = (
                    float(active_plan.tdee_target)
                    if active_plan.tdee_target is not None
                    else float(diet_plan_dict.get("target_calories", 2000.0))
                )
                bmr = float(active_plan.bmr) if active_plan.bmr is not None else 1500.0

                created_at = active_plan.created_at
                if created_at is not None:
                    created_utc = (
                        created_at.replace(tzinfo=UTC)
                        if created_at.tzinfo is None
                        else created_at.astimezone(UTC)
                    )
                    history_days = max(1, (effective_now - created_utc).days + 1)
                else:
                    history_days = 1

                weekly_res = evaluate_weekly_adaptation(
                    evaluated_date=today,
                    profile=profile,
                    policy=policy,
                    current_tdee_target=current_tdee,
                    bmr=bmr,
                    history_days=history_days,
                    biometric_logs=bio_21d,
                    diet_logs=diet_14d,
                    workout_logs=workout_14d,
                )
                digest_msg = f"【周日复盘简报】{weekly_res.summary_message}"
                await _try_dispatch("weekly_digest", digest_msg)

    if any_saved:
        await session.commit()

    return HeartbeatResult(
        checked_users=len(target_user_ids),
        notifications_sent=notifications_sent,
        skipped_quiet_hours=skipped_quiet_hours,
        skipped_cooldown=skipped_cooldown,
        events=events,
    )
