import asyncio
import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.ext.asyncio import AsyncSession

from app.channels.base import CoachCard
from app.core.repository import (
    delete_projection_maps,
    get_active_plan,
    get_daily_session_override,
    get_effective_day,
    get_feishu_workbook,
    get_projection_map,
    get_user_profile,
    list_daily_session_overrides,
    list_projection_maps,
    resolve_effective_day_from_plan,
    resolve_local_date,
    upsert_projection_map,
)
from app.projections.calendar_client import BusyInterval, CalendarClient, CalendarEventInput
from app.projections.capabilities import (
    CapabilityUnavailable,
    CardNotifier,
    is_capability_unavailable,
    mark_capability_unavailable,
)
from app.projections.outbox import OutboxWorker
from app.schemas.fitness import DailyWorkout, ExerciseItem, WorkoutPlan

logger = logging.getLogger(__name__)

CALENDAR_WINDOW_DAYS = 14
DEFAULT_TRAINING_TIME = "19:00"
DEFAULT_SESSION_MINUTES = 60
DEFAULT_REMINDER_MINUTES = 30

TARGET_CALENDAR = "feishu_calendar"
TARGET_CALENDAR_EVENT = "feishu_calendar_event"
TARGET_CALENDAR_EVENT_META = "feishu_calendar_event_meta"

_CALENDAR_IDEMPOTENCY_NS = UUID("91a7c0b4-28d2-4d35-b55c-84a2f0e91377")

_RESCHEDULE_WINDOW_START = (7, 0)
_RESCHEDULE_WINDOW_END = (22, 0)
_QUIET_END_LOCAL = (7, 30)
_QUIET_START_LOCAL = (22, 30)
_RESCHEDULE_STEP_MINUTES = 30
_MIN_RESCHEDULE_LEAD_MINUTES = 15
MAX_RESCHEDULE_CANDIDATES = 2


@dataclass(frozen=True)
class RescheduleSuggestion:
    """当日训练日程与主日历忙闲冲突时的改期建议（最多 2 个候选时段）。"""

    original_time: str
    candidates: tuple[str, ...]


def _in_quiet_window(slot_start: datetime, slot_end: datetime) -> bool:
    """判断候选训练时段是否落入当地静默时段（22:30 至次日 07:30）。"""
    start_hm = (slot_start.hour, slot_start.minute)
    end_hm = (slot_end.hour, slot_end.minute)
    if start_hm < _QUIET_END_LOCAL or start_hm >= _QUIET_START_LOCAL:
        return True
    if slot_end.date() != slot_start.date() or end_hm > _QUIET_START_LOCAL:
        return True
    return False


def find_reschedule_candidates(
    *,
    local_date: date,
    tz_name: str,
    planned_time: str | None,
    session_minutes: int | None,
    busy_intervals: list[BusyInterval],
    own_event_id: str | None = None,
    exclude_own_exact_match: bool = False,
    now_utc: datetime | None = None,
) -> RescheduleSuggestion | None:
    """纯函数：检测时段冲突，在当地 07:00-22:00 按 30min 步长选 ≥ now+15min 的最近 ≤2 空闲段。"""
    tz = _resolve_tz(tz_name)
    hour, minute = _parse_hhmm(planned_time)
    duration = (
        session_minutes if (session_minutes and session_minutes > 0) else DEFAULT_SESSION_MINUTES
    )
    planned_start = datetime(
        local_date.year, local_date.month, local_date.day, hour, minute, tzinfo=tz
    )
    planned_end = planned_start + timedelta(minutes=duration)
    planned_start_utc = planned_start.astimezone(UTC)
    planned_end_utc = planned_end.astimezone(UTC)
    min_start_utc: datetime | None = None
    if now_utc is not None:
        norm_now = now_utc.astimezone(UTC) if now_utc.tzinfo else now_utc.replace(tzinfo=UTC)
        min_start_utc = norm_now + timedelta(minutes=_MIN_RESCHEDULE_LEAD_MINUTES)

    # 过滤用户自己的训练日程（按 event_id 匹配，或已同步日程的时间完全一致最多排除一条）
    effective_busy: list[tuple[datetime, datetime]] = []
    exact_excluded = False
    for iv in busy_intervals:
        iv_start = iv.start.astimezone(UTC) if iv.start.tzinfo else iv.start.replace(tzinfo=UTC)
        iv_end = iv.end.astimezone(UTC) if iv.end.tzinfo else iv.end.replace(tzinfo=UTC)
        if iv_end <= iv_start:
            continue
        if own_event_id and iv.event_id and iv.event_id == own_event_id:
            continue
        if (
            exclude_own_exact_match
            and not exact_excluded
            and iv.event_id is None
            and iv_start == planned_start_utc
            and iv_end == planned_end_utc
        ):
            exact_excluded = True
            continue
        effective_busy.append((iv_start, iv_end))

    has_conflict = any(
        b_start < planned_end_utc and b_end > planned_start_utc for b_start, b_end in effective_busy
    )
    if not has_conflict:
        return None

    win_start = datetime(
        local_date.year,
        local_date.month,
        local_date.day,
        _RESCHEDULE_WINDOW_START[0],
        _RESCHEDULE_WINDOW_START[1],
        tzinfo=tz,
    )
    win_end = datetime(
        local_date.year,
        local_date.month,
        local_date.day,
        _RESCHEDULE_WINDOW_END[0],
        _RESCHEDULE_WINDOW_END[1],
        tzinfo=tz,
    )

    valid_slots: list[datetime] = []
    cursor = win_start
    step = timedelta(minutes=_RESCHEDULE_STEP_MINUTES)
    dur_delta = timedelta(minutes=duration)
    while cursor + dur_delta <= win_end:
        slot_end = cursor + dur_delta
        if cursor != planned_start and not _in_quiet_window(cursor, slot_end):
            slot_start_utc = cursor.astimezone(UTC)
            slot_end_utc = slot_end.astimezone(UTC)
            if (min_start_utc is None or slot_start_utc >= min_start_utc) and not any(
                b_start < slot_end_utc and b_end > slot_start_utc
                for b_start, b_end in effective_busy
            ):
                valid_slots.append(cursor)
        cursor += step

    if not valid_slots:
        return None

    valid_slots.sort(key=lambda dt: (abs((dt - planned_start).total_seconds()), dt))
    picked = tuple(dt.strftime("%H:%M") for dt in valid_slots[:MAX_RESCHEDULE_CANDIDATES])
    return RescheduleSuggestion(
        original_time=f"{hour:02d}:{minute:02d}",
        candidates=picked,
    )


def build_calendar_unavailable_card() -> CoachCard:
    """日历权限不可用时的降级说明卡片（仅发送一次）。"""
    return CoachCard(
        title="飞书日历同步暂未开通",
        theme="orange",
        markdown_body=(
            "当前机器人缺少飞书日历相关权限，已自动跳过训练日程同步（不影响对话与多维表格训练本）。\n\n"
            "如需开启原生训练日程提醒，请在飞书开发者后台开通日历相关权限并重新发布应用版本，"
            "开通后直接在此窗口发送 **「重新同步日历」** 即可自动恢复。"
        ),
    )


def _resolve_tz(timezone_name: str) -> ZoneInfo:
    key = (timezone_name or "").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return ZoneInfo("Asia/Shanghai")


def _parse_hhmm(raw_time: str | None) -> tuple[int, int]:
    text = (raw_time or "").strip()
    if ":" in text:
        parts = text.split(":", 1)
        try:
            hour = int(parts[0])
            minute = int(parts[1])
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return hour, minute
        except ValueError:
            pass
    return 19, 0


def _format_exercise_line(ex: ExerciseItem) -> str:
    if ex.duration_seconds:
        base = f"- {ex.name}：{ex.sets} 组 × {ex.duration_seconds} 秒"
    else:
        base = f"- {ex.name}：{ex.sets} 组 × {ex.reps_min}-{ex.reps_max} 次"
    extras: list[str] = []
    if ex.target_weight_kg is not None:
        extras.append(f"目标 {ex.target_weight_kg:g} kg")
    if ex.target_note:
        extras.append(ex.target_note.strip())
    if extras:
        return f"{base}（{'；'.join(extras)}）"
    return base


def _build_event_input(
    *,
    local_date: date,
    daily: DailyWorkout,
    tz_name: str,
    preferred_time: str | None,
    session_minutes: int | None,
    workbook_url: str | None,
) -> CalendarEventInput:
    tz = _resolve_tz(tz_name)
    hour, minute = _parse_hhmm(preferred_time)
    duration = (
        session_minutes if (session_minutes and session_minutes > 0) else DEFAULT_SESSION_MINUTES
    )
    start_dt = datetime(local_date.year, local_date.month, local_date.day, hour, minute, tzinfo=tz)
    end_dt = start_dt + timedelta(minutes=duration)

    desc_lines = [_format_exercise_line(ex) for ex in daily.exercises]
    if workbook_url:
        desc_lines.append("")
        desc_lines.append(f"打开训练本：{workbook_url}")

    return CalendarEventInput(
        summary=f"训练：{daily.focus}",
        description="\n".join(desc_lines),
        start_timestamp=int(start_dt.timestamp()),
        end_timestamp=int(end_dt.timestamp()),
        timezone=tz.key,
        reminder_minutes=DEFAULT_REMINDER_MINUTES,
    )


def _hash_event_content(event: CalendarEventInput) -> str:
    canonical = json.dumps(
        {
            "summary": event.summary,
            "description": event.description,
            "start": event.start_timestamp,
            "end": event.end_timestamp,
            "tz": event.timezone,
            "reminder": event.reminder_minutes,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _encode_meta(content_hash: str, attendee_added: bool) -> str:
    return f"{content_hash}|{'1' if attendee_added else '0'}"


def _decode_meta(raw: str | None) -> tuple[str, bool]:
    if not raw or "|" not in raw:
        return "", False
    h, flag = raw.split("|", 1)
    return h, flag == "1"


def _make_event_idempotency_key(user_id: str, local_date_str: str, content_hash: str) -> str:
    """结合内容哈希生成幂等键，避免日程被删除后重新变为训练日时命中已删除的旧日程 ID。"""
    return str(uuid5(_CALENDAR_IDEMPOTENCY_NS, f"{user_id}|{local_date_str}|{content_hash}"))


class CalendarProjector:
    """飞书训练日历投影器：懒建共享日历、14 天窗口按内容哈希增量更新、无权限自动降级。"""

    def __init__(
        self,
        calendar_client: CalendarClient,
        *,
        notifier: CardNotifier | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._client = calendar_client
        self._notifier = notifier
        self._clock = clock or (lambda: datetime.now(UTC))
        self._user_locks: dict[str, asyncio.Lock] = {}

    def _lock_for_user(self, user_id: str) -> asyncio.Lock:
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        return lock

    async def ensure_calendar(
        self,
        session: AsyncSession,
        user_id: str,
    ) -> str:
        """懒加载创建共享日历「Pulse-Coach 训练」并立即持久化映射。"""
        existing = await get_projection_map(
            session,
            user_id=user_id,
            entity_type="calendar",
            entity_id="main",
            target=TARGET_CALENDAR,
        )
        if existing is not None and existing.target_id:
            return existing.target_id

        calendar_id = await self._client.create_calendar(
            "Pulse-Coach 训练",
            description="Pulse-Coach 自动同步的个人训练日程",
        )
        await upsert_projection_map(
            session,
            user_id=user_id,
            entity_type="calendar",
            entity_id="main",
            target=TARGET_CALENDAR,
            target_id=calendar_id,
        )
        await session.commit()
        return calendar_id

    async def sync_plan(
        self,
        session: AsyncSession,
        user_id: str,
        *,
        today_override: date | None = None,
    ) -> None:
        """同步生效计划未来 14 天训练日程（仅变更内容时更新，过去日程不动，无权限自动降级）。"""
        async with self._lock_for_user(user_id):
            if await is_capability_unavailable(session, user_id, "calendar"):
                logger.info("日历能力已标记不可用，跳过同步: user_id=%s", user_id)
                return

            active_plan = await get_active_plan(session, user_id)
            if active_plan is None or not active_plan.workout_plan:
                return

            try:
                await self._sync_plan_inner(
                    session,
                    user_id=user_id,
                    active_plan_id=active_plan.id,
                    workout_plan=WorkoutPlan.model_validate(active_plan.workout_plan),
                    today_override=today_override,
                )
            except CapabilityUnavailable as exc:
                logger.warning("日历能力不可用，执行优雅降级: user_id=%s err=%s", user_id, exc)
                await mark_capability_unavailable(
                    session,
                    user_id,
                    "calendar",
                    notifier=self._notifier,
                    notice_card=build_calendar_unavailable_card(),
                )

    async def _sync_plan_inner(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        active_plan_id: str,
        workout_plan: WorkoutPlan,
        today_override: date | None,
    ) -> None:
        calendar_id = await self.ensure_calendar(session, user_id)
        profile = await get_user_profile(session, user_id)
        tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
        preferred_time = profile.preferred_training_time if profile else None
        session_minutes = profile.session_minutes if profile else None

        wb = await get_feishu_workbook(session, user_id)
        workbook_url = wb.url if (wb is not None and wb.url) else None

        today = resolve_local_date(tz_name, today_override)
        overrides_by_date = await list_daily_session_overrides(
            session,
            user_id,
            start_date=today,
            end_date=today + timedelta(days=CALENDAR_WINDOW_DAYS - 1),
        )
        open_id = user_id.removeprefix("feishu_")

        desired_events: dict[str, tuple[CalendarEventInput, str]] = {}
        for offset in range(CALENDAR_WINDOW_DAYS):
            cur_date = today + timedelta(days=offset)
            override = overrides_by_date.get(cur_date)
            day_plan = resolve_effective_day_from_plan(
                workout_plan,
                cur_date,
                override,
                active_plan_id=active_plan_id,
            )
            if day_plan is None:
                continue
            effective_time = (
                override.start_time
                if (
                    override is not None
                    and override.plan_id == active_plan_id
                    and override.start_time
                )
                else preferred_time
            )
            ev_input = _build_event_input(
                local_date=cur_date,
                daily=day_plan,
                tz_name=tz_name,
                preferred_time=effective_time,
                session_minutes=session_minutes,
                workbook_url=workbook_url,
            )
            desired_events[cur_date.isoformat()] = (ev_input, _hash_event_content(ev_input))

        existing_event_maps = await list_projection_maps(
            session,
            user_id=user_id,
            target=TARGET_CALENDAR_EVENT,
            entity_type="calendar_event",
        )
        existing_meta_maps = await list_projection_maps(
            session,
            user_id=user_id,
            target=TARGET_CALENDAR_EVENT_META,
            entity_type="calendar_event",
        )
        event_by_date = {m.entity_id: m.target_id for m in existing_event_maps}
        meta_by_date = {m.entity_id: _decode_meta(m.target_id) for m in existing_meta_maps}

        # 1. 创建或按内容哈希更新 14 天窗口内的训练日程
        for date_str, (ev_input, content_hash) in desired_events.items():
            existing_event_id = event_by_date.get(date_str)
            if existing_event_id is None:
                event_id = await self._client.create_event(
                    calendar_id,
                    ev_input,
                    idempotency_key=_make_event_idempotency_key(user_id, date_str, content_hash),
                )
                await upsert_projection_map(
                    session,
                    user_id=user_id,
                    entity_type="calendar_event",
                    entity_id=date_str,
                    target=TARGET_CALENDAR_EVENT,
                    target_id=event_id,
                )
                await upsert_projection_map(
                    session,
                    user_id=user_id,
                    entity_type="calendar_event",
                    entity_id=date_str,
                    target=TARGET_CALENDAR_EVENT_META,
                    target_id=_encode_meta(content_hash, attendee_added=False),
                )
                await session.commit()

                if open_id:
                    await self._client.add_attendee(
                        calendar_id,
                        event_id,
                        open_id,
                        need_notification=False,
                    )
                    await upsert_projection_map(
                        session,
                        user_id=user_id,
                        entity_type="calendar_event",
                        entity_id=date_str,
                        target=TARGET_CALENDAR_EVENT_META,
                        target_id=_encode_meta(content_hash, attendee_added=True),
                    )
                    await session.commit()
            else:
                stored_hash, attendee_added = meta_by_date.get(date_str, ("", False))
                meta_changed = False
                if stored_hash != content_hash:
                    await self._client.update_event(calendar_id, existing_event_id, ev_input)
                    stored_hash = content_hash
                    meta_changed = True
                if not attendee_added and open_id:
                    await self._client.add_attendee(
                        calendar_id,
                        existing_event_id,
                        open_id,
                        need_notification=False,
                    )
                    attendee_added = True
                    meta_changed = True
                if meta_changed:
                    await upsert_projection_map(
                        session,
                        user_id=user_id,
                        entity_type="calendar_event",
                        entity_id=date_str,
                        target=TARGET_CALENDAR_EVENT_META,
                        target_id=_encode_meta(stored_hash, attendee_added),
                    )
                    await session.commit()

        # 2. 删除计划变更后不再是训练日的未来日程（local_date >= today）；过去日程一律不动
        removed_future_dates: list[str] = []
        for date_str, event_id in event_by_date.items():
            if date_str in desired_events:
                continue
            try:
                mapped_date = date.fromisoformat(date_str)
            except ValueError:
                continue
            if mapped_date < today:
                continue
            await self._client.delete_event(calendar_id, event_id)
            removed_future_dates.append(date_str)

        if removed_future_dates:
            await delete_projection_maps(
                session,
                user_id=user_id,
                target=TARGET_CALENDAR_EVENT,
                entity_ids=removed_future_dates,
            )
            await delete_projection_maps(
                session,
                user_id=user_id,
                target=TARGET_CALENDAR_EVENT_META,
                entity_ids=removed_future_dates,
            )
            await session.commit()

    async def suggest_reschedule_for_day(
        self,
        session: AsyncSession,
        user_id: str,
        local_date: date,
        *,
        now_utc: datetime | None = None,
    ) -> RescheduleSuggestion | None:
        """查询用户当日主日历忙闲；若与训练时段冲突则返回 ≤2 个改期候选，无权限静默跳过。"""
        if await is_capability_unavailable(session, user_id, "calendar"):
            return None
        if await is_capability_unavailable(session, user_id, "freebusy"):
            return None

        active_plan = await get_active_plan(session, user_id)
        if active_plan is None or not active_plan.workout_plan:
            return None
        effective_day = await get_effective_day(
            session,
            user_id,
            local_date,
            active_plan=active_plan,
        )
        if effective_day is None:
            return None

        open_id = user_id.removeprefix("feishu_")
        if not open_id:
            return None

        profile = await get_user_profile(session, user_id)
        tz_name = profile.timezone if (profile and profile.timezone) else "Asia/Shanghai"
        preferred_time = profile.preferred_training_time if profile else None
        session_minutes = profile.session_minutes if profile else None

        override = await get_daily_session_override(session, user_id, local_date)
        planned_time = (
            override.start_time
            if (override is not None and override.plan_id == active_plan.id and override.start_time)
            else preferred_time
        )

        tz = _resolve_tz(tz_name)
        day_start_utc = datetime(
            local_date.year, local_date.month, local_date.day, 0, 0, 0, tzinfo=tz
        ).astimezone(UTC)
        day_end_utc = datetime(
            local_date.year, local_date.month, local_date.day, 23, 59, 59, tzinfo=tz
        ).astimezone(UTC)

        try:
            busy_intervals = await self._client.query_freebusy(open_id, day_start_utc, day_end_utc)
        except CapabilityUnavailable as exc:
            logger.info("日历忙闲能力不可用，静默跳过改期建议: user_id=%s err=%s", user_id, exc)
            await mark_capability_unavailable(
                session,
                user_id,
                "freebusy",
                notifier=None,
                notice_card=None,
            )
            return None
        except Exception:
            logger.warning(
                "查询日历忙闲异常（已忽略，不影响主流程）: user_id=%s date=%s",
                user_id,
                local_date.isoformat(),
                exc_info=True,
            )
            return None

        existing_event_map = await get_projection_map(
            session,
            user_id=user_id,
            entity_type="calendar_event",
            entity_id=local_date.isoformat(),
            target=TARGET_CALENDAR_EVENT,
        )
        own_event_id = existing_event_map.target_id if existing_event_map is not None else None

        effective_now = now_utc if now_utc is not None else self._clock()
        return find_reschedule_candidates(
            local_date=local_date,
            tz_name=tz_name,
            planned_time=planned_time,
            session_minutes=session_minutes,
            busy_intervals=busy_intervals,
            own_event_id=own_event_id,
            exclude_own_exact_match=existing_event_map is not None,
            now_utc=effective_now,
        )

    async def handle_sync_plan_job(self, session: AsyncSession, payload: dict[str, Any]) -> None:
        user_id = str(payload.get("user_id") or "").strip()
        if user_id:
            await self.sync_plan(session, user_id)


def register_calendar_handlers(worker: OutboxWorker, projector: CalendarProjector) -> None:
    """将飞书日历投影任务处理器注册到 OutboxWorker。"""
    worker.register_handler("calendar_sync_plan", projector.handle_sync_plan_job)
