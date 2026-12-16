import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.graphs.vision_diet import evaluate_daily_budget
from app.core.database import AsyncSessionLocal
from app.core.models import ActivePlan, EventIdempotencyLog
from app.core.repository import (
    claim_idempotency_key,
    get_active_plan,
    get_daily_diet_logs,
    get_effective_day,
    get_idempotent_response,
    get_recent_diet_logs,
    get_recent_workout_logs,
    get_safety_blocked_day,
    get_user_profile,
    get_workout_log_on_date,
    has_any_biometric_on_date,
    list_active_non_sandbox_users,
    upsert_idempotent_response,
)
from app.core.weekly_adapt import run_weekly_adapt_service, serialize_weekly_review_snapshot
from app.projections.docs import (
    DocsProjector,
    build_monthly_report_card,
    compute_monthly_report_data,
    format_year_month,
    previous_year_month,
)
from app.projections.outbox import OutboxWorker
from app.schemas.telemetry import HeartbeatEvent, HeartbeatResult, ProactiveEventType

QUIET_START_TIME = (22, 30)
QUIET_END_TIME = (7, 30)
MAX_DAILY_PROACTIVE_MESSAGES = 3
INACTIVITY_DAYS_THRESHOLD = 3

_DEFAULT_TIMEZONE = "Asia/Shanghai"
logger = logging.getLogger(__name__)

# 返回非空 message_id / True 视为发送成功；返回 None / False 视为发送失败（绝不写冷却键）
ProactiveNotifyFn = Callable[
    [str, ProactiveEventType, str, dict[str, Any]],
    Awaitable[str | bool | None],
]

PreEveningReadbackFn = Callable[[AsyncSession, str, date], Awaitable[Any]]
FreebusySuggesterFn = Callable[..., Awaitable[Any]]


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


async def _claim_proactive_cooldown(
    cooldown_key: str,
    event_type: ProactiveEventType,
    message: str,
    payload: dict[str, Any],
) -> bool:
    """独立短事务原子占位冷却键（status=pending），杜绝多协程并发重复发送。"""
    async with AsyncSessionLocal() as claim_session:
        claimed = await claim_idempotency_key(
            claim_session,
            idempotency_key=cooldown_key,
            event_type=f"proactive_{event_type}",
            snapshot={"status": "pending", "message": message, "payload": payload},
        )
        await claim_session.commit()
        return claimed


async def _finalize_proactive_cooldown(
    cooldown_key: str,
    event_type: ProactiveEventType,
    message: str,
    payload: dict[str, Any],
) -> None:
    """发送成功后将冷却键状态更新为 sent。"""
    async with AsyncSessionLocal() as fin_session:
        await upsert_idempotent_response(
            fin_session,
            idempotency_key=cooldown_key,
            event_type=f"proactive_{event_type}",
            snapshot={"status": "sent", "message": message, "payload": payload},
        )
        await fin_session.commit()


async def _release_proactive_cooldown(cooldown_key: str) -> None:
    """发送失败或抛错时删除 pending 占位键，确保下次触发可正常重试补发。"""
    async with AsyncSessionLocal() as rel_session:
        await rel_session.execute(
            delete(EventIdempotencyLog).where(EventIdempotencyLog.idempotency_key == cooldown_key)
        )
        await rel_session.commit()


async def _dispatch_proactive_event(
    session: AsyncSession,
    *,
    user_id: str,
    today: date,
    event_type: ProactiveEventType,
    message: str,
    payload: dict[str, Any],
    notify_fn: ProactiveNotifyFn | None,
    sent_today: int | None = None,
) -> HeartbeatEvent:
    """统一下发主动事件：每日上限 → 原子占位（防并发重发）→ 发送 → 成功转 sent / 失败删占位。"""
    current_sent = (
        sent_today
        if sent_today is not None
        else await count_daily_proactive_sent(session, user_id, today)
    )
    if current_sent >= MAX_DAILY_PROACTIVE_MESSAGES:
        return HeartbeatEvent(
            user_id=user_id,
            event_type=event_type,
            sent=False,
            reason="daily_cap_reached",
        )

    cooldown_key = f"proactive:{user_id}:{today.isoformat()}:{event_type}"
    if await get_idempotent_response(session, cooldown_key) is not None:
        return HeartbeatEvent(
            user_id=user_id,
            event_type=event_type,
            sent=False,
            reason="cooldown",
        )

    claimed = await _claim_proactive_cooldown(cooldown_key, event_type, message, payload)
    if not claimed:
        return HeartbeatEvent(
            user_id=user_id,
            event_type=event_type,
            sent=False,
            reason="cooldown",
        )

    # 先占位再发送；返回 None / False 或抛错时立即删除占位键，保证下次可重试补发
    send_result: str | bool | None = None
    if notify_fn is not None:
        try:
            send_result = await notify_fn(user_id, event_type, message, payload)
        except Exception:
            await _release_proactive_cooldown(cooldown_key)
            raise
        if not send_result:
            await _release_proactive_cooldown(cooldown_key)
            return HeartbeatEvent(
                user_id=user_id,
                event_type=event_type,
                sent=False,
                reason="send_failed",
            )

    await _finalize_proactive_cooldown(cooldown_key, event_type, message, payload)
    # 07:30 晨间问候若附带忙闲改期候选，按发送卡片 message_id 缓存在服务端供回调安全取回
    if (
        event_type == "morning_checkin"
        and isinstance(send_result, str)
        and send_result
        and payload.get("reschedule_candidates")
    ):
        async with AsyncSessionLocal() as cache_session:
            await upsert_idempotent_response(
                cache_session,
                idempotency_key=f"feishu_reschedule_candidates:{send_result}",
                event_type="feishu_reschedule_candidates",
                snapshot={
                    "local_date": payload.get("local_date"),
                    "original_time": payload.get("reschedule_original_time"),
                    "candidates": list(payload["reschedule_candidates"]),
                },
            )
            await cache_session.commit()
    # 周日复盘卡片若含可采纳建议，按发送卡片 message_id 缓存复盘快照供「采纳」按钮安全读取
    if (
        event_type == "weekly_review"
        and isinstance(send_result, str)
        and send_result
        and payload.get("actionable")
    ):
        async with AsyncSessionLocal() as cache_session:
            await upsert_idempotent_response(
                cache_session,
                idempotency_key=f"feishu_weekly_review:{send_result}",
                event_type="feishu_weekly_review",
                snapshot=dict(payload),
            )
            await cache_session.commit()
    return HeartbeatEvent(
        user_id=user_id,
        event_type=event_type,
        sent=True,
        reason="dispatched",
        message=message,
    )


async def dispatch_morning_checkin(
    session: AsyncSession,
    *,
    user_id: str,
    now_utc: datetime | None = None,
    notify_fn: ProactiveNotifyFn | None = None,
    freebusy_suggester: FreebusySuggesterFn | None = None,
) -> HeartbeatEvent | None:
    """晨间主动问候（07:30）：仅今日为训练日且尚无今日体征记录时发出，按需附日历冲突改期建议。"""
    effective_now = _normalize_utc(now_utc)
    profile = await get_user_profile(session, user_id)
    tz_name = profile.timezone if (profile and profile.timezone) else _DEFAULT_TIMEZONE
    if is_quiet_hours(tz_name, effective_now):
        return HeartbeatEvent(
            user_id=user_id,
            event_type="morning_checkin",
            sent=False,
            reason="quiet_hours",
        )

    today = effective_now.astimezone(_resolve_timezone(tz_name)).date()
    if await get_safety_blocked_day(session, user_id, today) is not None:
        return None
    active_plan = await get_active_plan(session, user_id)
    effective_day = await get_effective_day(session, user_id, today, active_plan=active_plan)
    if effective_day is None:
        return None
    if await has_any_biometric_on_date(session, user_id, today):
        return None

    message = (
        f"早安！今日训练安排：{effective_day.focus}。"
        "花 10 秒填写晨间状态签到，我来帮你确认今天是否需要微调。"
    )
    payload: dict[str, Any] = {
        "local_date": today.isoformat(),
        "today_focus": effective_day.focus,
    }
    if freebusy_suggester is not None:
        try:
            suggestion = await freebusy_suggester(
                session,
                user_id,
                today,
                now_utc=effective_now,
            )
        except Exception:
            logger.warning(
                "07:30 晨间问候忙闲查询异常（已忽略）: user_id=%s date=%s",
                user_id,
                today.isoformat(),
                exc_info=True,
            )
            suggestion = None
        if suggestion is not None and getattr(suggestion, "candidates", None):
            payload["reschedule_original_time"] = suggestion.original_time
            payload["reschedule_candidates"] = list(suggestion.candidates)

    return await _dispatch_proactive_event(
        session,
        user_id=user_id,
        today=today,
        event_type="morning_checkin",
        message=message,
        payload=payload,
        notify_fn=notify_fn,
    )


async def dispatch_inactivity_care(
    session: AsyncSession,
    *,
    user_id: str,
    now_utc: datetime | None = None,
    explicit_now: bool = False,
    notify_fn: ProactiveNotifyFn | None = None,
) -> HeartbeatEvent | None:
    """连续断更温和关怀（12:00）：近 3 天无训练且无饮食记录、且存在满足条件的生效计划时发出。"""
    effective_now = _normalize_utc(now_utc)
    profile = await get_user_profile(session, user_id)
    tz_name = profile.timezone if (profile and profile.timezone) else _DEFAULT_TIMEZONE
    if is_quiet_hours(tz_name, effective_now):
        return HeartbeatEvent(
            user_id=user_id,
            event_type="inactivity_care",
            sent=False,
            reason="quiet_hours",
        )

    today = effective_now.astimezone(_resolve_timezone(tz_name)).date()
    active_plan = await get_active_plan(session, user_id)
    if not _is_plan_eligible_for_inactivity(
        active_plan,
        effective_now,
        explicit_now=explicit_now,
    ):
        return None

    recent_workouts = await get_recent_workout_logs(
        session,
        user_id,
        end_date=today,
        days=INACTIVITY_DAYS_THRESHOLD,
    )
    recent_diets = await get_recent_diet_logs(
        session,
        user_id,
        end_date=today,
        days=INACTIVITY_DAYS_THRESHOLD,
    )
    if recent_workouts or recent_diets:
        return None

    care_msg = (
        "最近几天比较忙吗？偶尔中断完全没关系，不需要有心理负担。"
        "随时可以从一次 15 分钟轻松热身或拍一餐饭重新开启节奏，我一直在这儿陪你。"
    )
    return await _dispatch_proactive_event(
        session,
        user_id=user_id,
        today=today,
        event_type="inactivity_care",
        message=care_msg,
        payload={"local_date": today.isoformat()},
        notify_fn=notify_fn,
    )


async def dispatch_evening_check(
    session: AsyncSession,
    *,
    user_id: str,
    now_utc: datetime | None = None,
    notify_fn: ProactiveNotifyFn | None = None,
    pre_evening_readback: PreEveningReadbackFn | None = None,
) -> HeartbeatEvent | None:
    """晚间合并卡片（21:00）：先回读当天训练本，再决定问打卡、仅问 RPE 或发饮食小结。"""
    effective_now = _normalize_utc(now_utc)
    profile = await get_user_profile(session, user_id)
    tz_name = profile.timezone if (profile and profile.timezone) else _DEFAULT_TIMEZONE
    if is_quiet_hours(tz_name, effective_now):
        return HeartbeatEvent(
            user_id=user_id,
            event_type="evening_check",
            sent=False,
            reason="quiet_hours",
        )

    today = effective_now.astimezone(_resolve_timezone(tz_name)).date()
    if pre_evening_readback is not None:
        try:
            await pre_evening_readback(session, user_id, today)
        except Exception:
            logger.warning(
                "21:00 晚间检查前回读训练本失败（已降级继续）: user_id=%s date=%s",
                user_id,
                today.isoformat(),
                exc_info=True,
            )

    safety_blocked_today = await get_safety_blocked_day(session, user_id, today) is not None
    active_plan = await get_active_plan(session, user_id)
    effective_day = await get_effective_day(session, user_id, today, active_plan=active_plan)
    today_wlog = await get_workout_log_on_date(session, user_id, today)

    need_workout_checkin = (
        not safety_blocked_today and effective_day is not None and today_wlog is None
    )
    rpe_only_checkin = (
        not safety_blocked_today
        and effective_day is not None
        and today_wlog is not None
        and today_wlog.status == "completed"
        and bool(today_wlog.sets_detail)
        and today_wlog.rpe_score is None
    )

    today_diets = await get_daily_diet_logs(session, user_id, today)
    diet_summary: str | None = None
    if today_diets:
        budget, _ = evaluate_daily_budget(
            local_date=today,
            timezone_name=tz_name,
            daily_logs=today_diets,
            active_plan=active_plan,
        )
        if budget.budget_status == "no_plan" or budget.remaining_calories is None:
            diet_summary = (
                f"**今日饮食小结：**已记录摄入 **{budget.consumed_calories:.0f} kcal**"
                f"（蛋白 {budget.consumed_protein_g:.1f}g）。"
            )
        else:
            diet_summary = (
                f"**今日饮食小结：**目标 {budget.target_calories:.0f} kcal，"
                f"已记录摄入 **{budget.consumed_calories:.0f} kcal**"
                f"（蛋白 {budget.consumed_protein_g:.1f}g），"
                f"剩余 **{budget.remaining_calories:.0f} kcal**。"
            )

    if not need_workout_checkin and not rpe_only_checkin and diet_summary is None:
        return None

    parts: list[str] = []
    if need_workout_checkin and effective_day is not None:
        parts.append(f"今天练了吗（{effective_day.focus}）？")
    elif rpe_only_checkin:
        parts.append("已同步你的今日训练组次，补选一个整体 RPE（1~10）即可完成今日记录。")
    if diet_summary:
        parts.append(diet_summary)
    message = "\n".join(parts)

    payload = {
        "local_date": today.isoformat(),
        "need_workout_checkin": need_workout_checkin,
        "rpe_only_checkin": rpe_only_checkin,
        "today_focus": effective_day.focus if effective_day is not None else None,
        "diet_summary": diet_summary,
    }
    return await _dispatch_proactive_event(
        session,
        user_id=user_id,
        today=today,
        event_type="evening_check",
        message=message,
        payload=payload,
        notify_fn=notify_fn,
    )


async def dispatch_weekly_review(
    session: AsyncSession,
    *,
    user_id: str,
    now_utc: datetime | None = None,
    notify_fn: ProactiveNotifyFn | None = None,
) -> HeartbeatEvent | None:
    """周日晚间复盘（当地周日 20:00）：复用周级复盘服务，安全熔断日静默顺延至下周日。"""
    effective_now = _normalize_utc(now_utc)
    profile = await get_user_profile(session, user_id)
    tz_name = profile.timezone if (profile and profile.timezone) else _DEFAULT_TIMEZONE
    if is_quiet_hours(tz_name, effective_now):
        return HeartbeatEvent(
            user_id=user_id,
            event_type="weekly_review",
            sent=False,
            reason="quiet_hours",
        )

    today = effective_now.astimezone(_resolve_timezone(tz_name)).date()
    if await get_safety_blocked_day(session, user_id, today) is not None:
        return None

    active_plan = await get_active_plan(session, user_id)
    if profile is None or active_plan is None:
        return None

    result, _, _ = await run_weekly_adapt_service(
        session,
        user_id=user_id,
        evaluated_date=today,
        now_utc=effective_now,
    )
    snapshot = serialize_weekly_review_snapshot(result, created_at_utc=effective_now)
    message = f"【周日复盘】{result.summary_message}"
    return await _dispatch_proactive_event(
        session,
        user_id=user_id,
        today=today,
        event_type="weekly_review",
        message=message,
        payload=snapshot,
        notify_fn=notify_fn,
    )


async def dispatch_monthly_report(
    session: AsyncSession,
    *,
    user_id: str,
    now_utc: datetime | None = None,
    notify_fn: ProactiveNotifyFn | None = None,
    docs_projector: DocsProjector | None = None,
) -> HeartbeatEvent | None:
    """月度复盘报告（当地每月 1 日 09:00）：按 (user_id, 年月) 幂等，熔断日顺延至次日 09:00。"""
    effective_now = _normalize_utc(now_utc)
    profile = await get_user_profile(session, user_id)
    tz_name = profile.timezone if (profile and profile.timezone) else _DEFAULT_TIMEZONE
    if is_quiet_hours(tz_name, effective_now):
        return HeartbeatEvent(
            user_id=user_id,
            event_type="monthly_report",
            sent=False,
            reason="quiet_hours",
        )

    today = effective_now.astimezone(_resolve_timezone(tz_name)).date()
    prev_y, prev_m = previous_year_month(today)
    prev_ym = format_year_month(prev_y, prev_m)

    sent_key = f"monthly_report_sent:{user_id}:{prev_ym}"
    if await get_idempotent_response(session, sent_key) is not None:
        return HeartbeatEvent(
            user_id=user_id,
            event_type="monthly_report",
            sent=False,
            reason="cooldown",
        )

    defer_key = f"monthly_report_defer:{user_id}:{prev_ym}"
    if await get_safety_blocked_day(session, user_id, today) is not None:
        next_day = today + timedelta(days=1)
        await upsert_idempotent_response(
            session,
            idempotency_key=defer_key,
            event_type="monthly_report_defer",
            snapshot={"defer_until": next_day.isoformat(), "year_month": prev_ym},
        )
        await session.commit()
        return None

    active_plan = await get_active_plan(session, user_id)
    if active_plan is None:
        return None

    if docs_projector is not None:
        report_data, doc_url = await docs_projector.generate_monthly_report_doc(
            session,
            user_id,
            year=prev_y,
            month=prev_m,
        )
    else:
        report_data = await compute_monthly_report_data(
            session,
            user_id,
            year=prev_y,
            month=prev_m,
        )
        doc_url = None

    card = build_monthly_report_card(report_data, doc_url=doc_url)
    payload: dict[str, Any] = {
        "year": prev_y,
        "month": prev_m,
        "year_month": prev_ym,
        "doc_url": doc_url,
        "card_title": card.title,
        "card_body": card.markdown_body,
        "is_sparse": report_data.is_sparse,
        "local_date": today.isoformat(),
    }
    evt = await _dispatch_proactive_event(
        session,
        user_id=user_id,
        today=today,
        event_type="monthly_report",
        message=card.markdown_body,
        payload=payload,
        notify_fn=notify_fn,
    )
    if evt.sent:
        async with AsyncSessionLocal() as mark_session:
            await upsert_idempotent_response(
                mark_session,
                idempotency_key=sent_key,
                event_type="monthly_report_sent",
                snapshot={
                    "year_month": prev_ym,
                    "sent_date": today.isoformat(),
                    "doc_url": doc_url,
                },
            )
            await mark_session.execute(
                delete(EventIdempotencyLog).where(EventIdempotencyLog.idempotency_key == defer_key)
            )
            await mark_session.commit()
    return evt


async def run_proactive_heartbeat(
    session: AsyncSession,
    *,
    now_utc: datetime | None = None,
    user_ids: Sequence[str] | None = None,
    notify_fn: ProactiveNotifyFn | None = None,
    docs_projector: DocsProjector | None = None,
) -> HeartbeatResult:
    """执行主动式心跳扫描：与进程内 Outbox 共享静默期、每日 3 条封顶与冷却键去重。"""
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

    def _record_event(evt: HeartbeatEvent | None) -> None:
        nonlocal notifications_sent, skipped_cooldown, any_saved
        if evt is None:
            return
        events.append(evt)
        if evt.sent:
            notifications_sent += 1
            any_saved = True
        elif evt.reason == "cooldown":
            skipped_cooldown += 1

    for uid in target_user_ids:
        profile = await get_user_profile(session, uid)
        tz_name = profile.timezone if (profile and profile.timezone) else _DEFAULT_TIMEZONE

        if is_quiet_hours(tz_name, effective_now):
            skipped_quiet_hours += 1
            events.append(
                HeartbeatEvent(
                    user_id=uid,
                    event_type="morning_checkin",
                    sent=False,
                    reason="quiet_hours",
                )
            )
            continue

        local_now = effective_now.astimezone(_resolve_timezone(tz_name))

        # Trigger 1: 晨间主动问候（当地 07:30 ~ 14:59，且今日为训练日无体征记录）
        if local_now.hour < 15:
            morning_evt = await dispatch_morning_checkin(
                session,
                user_id=uid,
                now_utc=effective_now,
                notify_fn=notify_fn,
            )
            _record_event(morning_evt)

        # Trigger 2: 连续断更温和关怀（近 3 天无训练与饮食记录且存在生效计划）
        inactivity_evt = await dispatch_inactivity_care(
            session,
            user_id=uid,
            now_utc=effective_now,
            explicit_now=explicit_now,
            notify_fn=notify_fn,
        )
        _record_event(inactivity_evt)

        # Trigger 3: 晚间合并卡片（当地 21:00 及以后）
        if local_now.hour >= 21:
            evening_evt = await dispatch_evening_check(
                session,
                user_id=uid,
                now_utc=effective_now,
                notify_fn=notify_fn,
            )
            _record_event(evening_evt)

        # Trigger 4: 周日晚间复盘卡片（当地时间周日 20:00 及以后，与 Outbox 共享冷却键）
        if local_now.weekday() == 6 and local_now.hour >= 20:
            weekly_evt = await dispatch_weekly_review(
                session,
                user_id=uid,
                now_utc=effective_now,
                notify_fn=notify_fn,
            )
            _record_event(weekly_evt)

        # Trigger 5: 月度复盘报告（当地每月 1 日 09:00，或安全熔断顺延日 09:00 及以后）
        if local_now.hour >= 9:
            local_today = local_now.date()
            prev_y, prev_m = previous_year_month(local_today)
            prev_ym = format_year_month(prev_y, prev_m)
            should_run_monthly = local_today.day == 1
            if not should_run_monthly:
                defer_snap = await get_idempotent_response(
                    session,
                    f"monthly_report_defer:{uid}:{prev_ym}",
                )
                if isinstance(defer_snap, dict):
                    defer_until = str(defer_snap.get("defer_until") or "")
                    if defer_until and local_today.isoformat() >= defer_until:
                        should_run_monthly = True
            if should_run_monthly:
                monthly_evt = await dispatch_monthly_report(
                    session,
                    user_id=uid,
                    now_utc=effective_now,
                    notify_fn=notify_fn,
                    docs_projector=docs_projector,
                )
                _record_event(monthly_evt)

    if any_saved:
        await session.commit()

    return HeartbeatResult(
        checked_users=len(target_user_ids),
        notifications_sent=notifications_sent,
        skipped_quiet_hours=skipped_quiet_hours,
        skipped_cooldown=skipped_cooldown,
        events=events,
    )


def _parse_job_now_utc(payload: dict[str, Any]) -> datetime:
    raw = str(payload.get("now_utc") or "").strip()
    if raw:
        try:
            return _normalize_utc(datetime.fromisoformat(raw))
        except ValueError:
            pass
    return datetime.now(UTC)


def register_proactive_handlers(
    worker: OutboxWorker,
    *,
    notify_fn: ProactiveNotifyFn,
    pre_evening_readback: PreEveningReadbackFn | None = None,
    freebusy_suggester: FreebusySuggesterFn | None = None,
    docs_projector: DocsProjector | None = None,
) -> None:
    """将进程内主动关怀任务（晨间/断更/晚间/周复盘/月报）注册到 OutboxWorker。"""

    async def _handle_morning_checkin(session: AsyncSession, payload: dict[str, Any]) -> None:
        user_id = str(payload.get("user_id") or "").strip()
        if not user_id:
            return
        evt = await dispatch_morning_checkin(
            session,
            user_id=user_id,
            now_utc=_parse_job_now_utc(payload),
            notify_fn=notify_fn,
            freebusy_suggester=freebusy_suggester,
        )
        if evt is not None and evt.reason == "send_failed":
            raise RuntimeError("晨间主动问候卡片发送失败")

    async def _handle_inactivity_check(session: AsyncSession, payload: dict[str, Any]) -> None:
        user_id = str(payload.get("user_id") or "").strip()
        if not user_id:
            return
        evt = await dispatch_inactivity_care(
            session,
            user_id=user_id,
            now_utc=_parse_job_now_utc(payload),
            explicit_now=bool(payload.get("explicit_now", False)),
            notify_fn=notify_fn,
        )
        if evt is not None and evt.reason == "send_failed":
            raise RuntimeError("连续断更关怀卡片发送失败")

    async def _handle_evening_check(session: AsyncSession, payload: dict[str, Any]) -> None:
        user_id = str(payload.get("user_id") or "").strip()
        if not user_id:
            return
        evt = await dispatch_evening_check(
            session,
            user_id=user_id,
            now_utc=_parse_job_now_utc(payload),
            notify_fn=notify_fn,
            pre_evening_readback=pre_evening_readback,
        )
        if evt is not None and evt.reason == "send_failed":
            raise RuntimeError("晚间打卡与饮食小结卡片发送失败")

    async def _handle_weekly_review(session: AsyncSession, payload: dict[str, Any]) -> None:
        user_id = str(payload.get("user_id") or "").strip()
        if not user_id:
            return
        evt = await dispatch_weekly_review(
            session,
            user_id=user_id,
            now_utc=_parse_job_now_utc(payload),
            notify_fn=notify_fn,
        )
        if evt is not None and evt.reason == "send_failed":
            raise RuntimeError("周日复盘卡片发送失败")

    async def _handle_monthly_report(session: AsyncSession, payload: dict[str, Any]) -> None:
        user_id = str(payload.get("user_id") or "").strip()
        if not user_id:
            return
        evt = await dispatch_monthly_report(
            session,
            user_id=user_id,
            now_utc=_parse_job_now_utc(payload),
            notify_fn=notify_fn,
            docs_projector=docs_projector,
        )
        if evt is not None and evt.reason == "send_failed":
            raise RuntimeError("月度复盘卡片发送失败")

    worker.register_handler("proactive_morning_checkin", _handle_morning_checkin)
    worker.register_handler("proactive_inactivity_check", _handle_inactivity_check)
    worker.register_handler("proactive_evening_check", _handle_evening_check)
    worker.register_handler("proactive_weekly_review", _handle_weekly_review)
    worker.register_handler("proactive_monthly_report", _handle_monthly_report)
