import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select

from app.channels.base import CoachCard
from app.channels.feishu import FeishuChannelAdapter
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.models import (
    ActivePlan,
    AsyncJob,
    EventIdempotencyLog,
    ProjectionMap,
    User,
)
from app.core.repository import (
    activate_approved_plan,
    ensure_user,
    get_or_create_thread_run,
    update_active_plan_with_optimistic_lock,
    upsert_feishu_workbook,
    upsert_projection_map,
    upsert_user_profile,
)
from app.projections.calendar import (
    TARGET_CALENDAR,
    TARGET_CALENDAR_EVENT,
    CalendarProjector,
    register_calendar_handlers,
)
from app.projections.calendar_client import CalendarEventInput
from app.projections.capabilities import (
    ENTITY_TYPE_CAPABILITY,
    STATUS_UNAVAILABLE,
    TARGET_CAPABILITY,
    CapabilityUnavailable,
    is_capability_unavailable_error,
)
from app.projections.outbox import OutboxWorker, compute_next_daily_trigger_utc, enqueue_projection
from app.projections.pin import TARGET_PIN, PinProjector, register_pin_handlers
from app.projections.workbook import WorkbookProjector, register_workbook_handlers
from app.schemas.fitness import DailyWorkout, DietPlan, ExerciseItem, UserProfile, WorkoutPlan
from app.tools.metabolism import build_goal_policy
from tests.test_m2a_workbook_outbox import _FakeBitableClient


class _FakeCalendarClient:
    """零网络依赖的内存飞书日历测试替身。"""

    def __init__(self) -> None:
        self.calendars: dict[str, str] = {}
        self.events: dict[tuple[str, str], CalendarEventInput] = {}
        self.attendees: dict[tuple[str, str], list[tuple[str, bool]]] = {}
        self.create_calendar_calls = 0
        self.create_event_calls = 0
        self.update_event_calls = 0
        self.delete_event_calls = 0
        self.add_attendee_calls = 0
        self.unavailable_error: CapabilityUnavailable | None = None
        self._idempotency: dict[tuple[str, str], str] = {}
        self._seq = 0

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq}"

    async def create_calendar(self, summary: str, *, description: str = "") -> str:
        if self.unavailable_error is not None:
            raise self.unavailable_error
        self.create_calendar_calls += 1
        cid = self._next_id("cal")
        self.calendars[cid] = summary
        return cid

    async def create_event(
        self,
        calendar_id: str,
        event: CalendarEventInput,
        *,
        idempotency_key: str | None = None,
    ) -> str:
        if self.unavailable_error is not None:
            raise self.unavailable_error
        if idempotency_key and (calendar_id, idempotency_key) in self._idempotency:
            return self._idempotency[(calendar_id, idempotency_key)]
        self.create_event_calls += 1
        eid = self._next_id("evt")
        self.events[(calendar_id, eid)] = event
        if idempotency_key:
            self._idempotency[(calendar_id, idempotency_key)] = eid
        return eid

    async def update_event(
        self,
        calendar_id: str,
        event_id: str,
        event: CalendarEventInput,
    ) -> None:
        if self.unavailable_error is not None:
            raise self.unavailable_error
        self.update_event_calls += 1
        self.events[(calendar_id, event_id)] = event

    async def delete_event(self, calendar_id: str, event_id: str) -> None:
        if self.unavailable_error is not None:
            raise self.unavailable_error
        self.delete_event_calls += 1
        self.events.pop((calendar_id, event_id), None)

    async def add_attendee(
        self,
        calendar_id: str,
        event_id: str,
        open_id: str,
        *,
        need_notification: bool = False,
    ) -> None:
        if self.unavailable_error is not None:
            raise self.unavailable_error
        self.add_attendee_calls += 1
        self.attendees.setdefault((calendar_id, event_id), []).append((open_id, need_notification))


class _FakePinClient:
    """零网络依赖的内存飞书置顶客户端测试替身。"""

    def __init__(self) -> None:
        self.sent_cards: list[tuple[str, str, CoachCard]] = []
        self.pinned: list[str] = []
        self.unpinned: list[str] = []
        self.unavailable_error: CapabilityUnavailable | None = None
        self.transient_pin_failures_remaining: int = 0
        self._seq = 0

    async def send_card(self, target_id: str, card: CoachCard) -> str | None:
        self._seq += 1
        msg_id = f"om_pin_{self._seq}"
        self.sent_cards.append((target_id, msg_id, card))
        return msg_id

    async def pin_message(self, message_id: str) -> None:
        if self.unavailable_error is not None:
            raise self.unavailable_error
        if self.transient_pin_failures_remaining > 0:
            self.transient_pin_failures_remaining -= 1
            raise ConnectionError("模拟置顶接口瞬时网络中断")
        self.pinned.append(message_id)

    async def unpin_message(self, message_id: str) -> None:
        self.unpinned.append(message_id)


def _sample_profile(
    *,
    tz: str = "Asia/Shanghai",
    preferred_time: str | None = None,
    session_minutes: int | None = None,
) -> UserProfile:
    return UserProfile(
        gender="male",
        age=28,
        height_cm=175.0,
        weight_kg=75.0,
        goal="fat_loss",
        days_per_week=3,
        equipment=["dumbbell", "yoga_mat"],
        injuries=[],
        medical_red_flags=[],
        parq_confirmed=True,
        timezone=tz,
        preferred_training_time=preferred_time,
        session_minutes=session_minutes,
    )


def _sample_workout_plan(
    *,
    weekdays: tuple[int, ...] = (1, 3, 5),
    focus_prefix: str = "抗阻训练",
    sets: int = 3,
) -> WorkoutPlan:
    return WorkoutPlan(
        summary="减脂抗阻计划",
        weekly_schedule=[
            DailyWorkout(
                day_index=d,
                focus=f"Day {d} {focus_prefix}",
                exercises=[
                    ExerciseItem(
                        exercise_id="dumbbell_bench_press",
                        name="哑铃卧推",
                        target_muscles=["chest"],
                        sets=sets,
                        reps_min=8,
                        reps_max=12,
                        rest_seconds=60,
                    ),
                    ExerciseItem(
                        exercise_id="goblet_squat",
                        name="高脚杯深蹲",
                        target_muscles=["quads"],
                        sets=sets,
                        reps_min=10,
                        reps_max=12,
                        rest_seconds=90,
                    ),
                ],
            )
            for d in weekdays
        ],
    )


async def _seed_user_plan(
    user_id: str,
    *,
    tz: str = "Asia/Shanghai",
    preferred_time: str | None = None,
    session_minutes: int | None = None,
    weekdays: tuple[int, ...] = (1, 3, 5),
    focus_prefix: str = "抗阻训练",
) -> str:
    profile = _sample_profile(
        tz=tz,
        preferred_time=preferred_time,
        session_minutes=session_minutes,
    )
    policy, _ = build_goal_policy(profile)
    workout_plan = _sample_workout_plan(weekdays=weekdays, focus_prefix=focus_prefix)
    diet_plan = DietPlan(
        target_calories=2000.0,
        actual_calories=2000.0,
        protein_g=140.0,
        carbs_g=200.0,
        fat_g=60.0,
        meals=[],
    )
    plan_id = f"pln_m2b_{uuid4().hex[:10]}"
    async with AsyncSessionLocal() as session:
        await ensure_user(session, user_id, is_sandbox=True)
        await upsert_user_profile(session, user_id, profile)
        session.add(
            ActivePlan(
                id=plan_id,
                user_id=user_id,
                thread_id=f"thr_m2b_{uuid4().hex[:8]}",
                status="active",
                plan_version=1,
                is_fallback=False,
                goal_policy=policy.model_dump(mode="json"),
                workout_plan=workout_plan.model_dump(mode="json"),
                diet_plan=diet_plan.model_dump(mode="json"),
                bmr=Decimal("1680.0"),
                tdee_target=Decimal("2000.0"),
            )
        )
        await session.commit()
    return plan_id


async def _cleanup_m2b_user(
    user_id: str,
    *,
    extra_idempotency_keys: list[str] | None = None,
) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(delete(AsyncJob).where(AsyncJob.dedupe_key.like(f"%:{user_id}%")))
        await session.execute(
            delete(EventIdempotencyLog).where(
                EventIdempotencyLog.idempotency_key.like(f"pin_done:{user_id}:%")
                | EventIdempotencyLog.idempotency_key.like(f"pin_sent:{user_id}:%")
                | EventIdempotencyLog.idempotency_key.like(f"capability_notice:{user_id}:%")
                | EventIdempotencyLog.idempotency_key.like(f"outbox_daily_%:{user_id}:%")
                | EventIdempotencyLog.idempotency_key.like(f"outbox_monday_pin:{user_id}:%")
            )
        )
        if extra_idempotency_keys:
            await session.execute(
                delete(EventIdempotencyLog).where(
                    EventIdempotencyLog.idempotency_key.in_(extra_idempotency_keys)
                )
            )
        await session.execute(delete(User).where(User.id == user_id))
        await session.commit()


# =============================================================================
# 1. 日历投影：14 天窗口、内容哈希增量、过去日程保护、参与人一次添加、LA 时区偏好时间与时长
# =============================================================================


async def test_m2b_calendar_sync_window_content_hash_past_guard_and_la_timezone() -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_cal_{suffix}"
    user_id = f"feishu_{open_id}"
    la_tz = "America/Los_Angeles"
    today = date(2026, 5, 4)  # 周一（14 天内周一/三/五共 6 天）
    cal_client = _FakeCalendarClient()
    projector = CalendarProjector(cal_client)

    try:
        plan_id = await _seed_user_plan(
            user_id,
            tz=la_tz,
            preferred_time="07:30",
            session_minutes=45,
            weekdays=(1, 3, 5),
            focus_prefix="力量训练",
        )
        # 登记训练本以验证描述附带训练本链接
        wb_url = f"https://feishu.cn/base/bascn_cal_{suffix}"
        async with AsyncSessionLocal() as session:
            await upsert_feishu_workbook(
                session,
                user_id=user_id,
                app_token=f"bascn_cal_{suffix}",
                url=wb_url,
                table_ids={"workout": "tbl_w"},
            )
            await session.commit()

        # 1. 首次同步 -> 创建 1 个日历 + 6 个日程 + 6 次静默添加参与人
        async with AsyncSessionLocal() as session:
            await projector.sync_plan(session, user_id, today_override=today)
            await session.commit()

        assert cal_client.create_calendar_calls == 1
        assert cal_client.create_event_calls == 6
        assert cal_client.update_event_calls == 0
        assert cal_client.add_attendee_calls == 6
        assert len(cal_client.events) == 6

        # 验证 LA 时区时间、偏好时间 07:30、时长 45 分钟、提醒 30 分钟与训练本链接
        cal_id = next(iter(cal_client.calendars.keys()))
        first_event = next(iter(cal_client.events.values()))
        assert first_event.timezone == la_tz
        assert first_event.reminder_minutes == 30
        assert first_event.end_timestamp - first_event.start_timestamp == 45 * 60
        start_local = datetime.fromtimestamp(first_event.start_timestamp, tz=ZoneInfo(la_tz))
        assert (start_local.hour, start_local.minute) == (7, 30)
        assert first_event.summary.startswith("训练：")
        assert wb_url in first_event.description
        for att_list in cal_client.attendees.values():
            assert att_list == [(open_id, False)]

        # 2. 内容未变重复同步 -> 0 新建、0 更新、0 重复添加参与人
        async with AsyncSessionLocal() as session:
            await projector.sync_plan(session, user_id, today_override=today)
            await session.commit()

        assert cal_client.create_calendar_calls == 1
        assert cal_client.create_event_calls == 6
        assert cal_client.update_event_calls == 0
        assert cal_client.add_attendee_calls == 6

        # 3. 写入一条过去日期（昨日 2026-05-03）的日程映射 -> 验证计划变更时过去日程一律不动
        past_event_id = "evt_past_untouched"
        cal_client.events[(cal_id, past_event_id)] = first_event
        async with AsyncSessionLocal() as session:
            await upsert_projection_map(
                session,
                user_id=user_id,
                entity_type="calendar_event",
                entity_id="2026-05-03",
                target=TARGET_CALENDAR_EVENT,
                target_id=past_event_id,
            )
            await session.commit()

        # 4. 变更计划：改为仅周一/周三且更换 focus -> 更新 4 未来日程、删 2 周五日程、过去日程不动
        new_plan = _sample_workout_plan(weekdays=(1, 3), focus_prefix="体能强化", sets=4)
        async with AsyncSessionLocal() as session:
            await update_active_plan_with_optimistic_lock(
                session,
                plan_id=plan_id,
                user_id=user_id,
                expected_version=1,
                workout_plan=new_plan.model_dump(mode="json"),
            )
            await session.commit()

        async with AsyncSessionLocal() as session:
            await projector.sync_plan(session, user_id, today_override=today)
            await session.commit()

        assert cal_client.update_event_calls == 4
        assert cal_client.delete_event_calls == 2
        assert cal_client.add_attendee_calls == 6  # 已有日程绝不重复添加参与人
        assert (cal_id, past_event_id) in cal_client.events
        assert len(cal_client.events) == 5  # 4 个未来 + 1 个过去
    finally:
        await _cleanup_m2b_user(user_id)


# =============================================================================
# 2. 置顶本周课表：方案生效发送置顶+取消旧置顶、日级调课不触发、周一幂等
# =============================================================================


async def test_m2b_pin_weekly_schedule_lifecycle_idempotency_and_no_daily_spam(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_pin_{suffix}"
    user_id = f"feishu_{open_id}"
    today = date(2026, 5, 4)  # 周一（2026-W19）
    monkeypatch.setattr(settings, "feishu_enable_ws", True)
    monkeypatch.setattr(settings, "feishu_pin_enabled", True)
    monkeypatch.setattr(settings, "feishu_calendar_enabled", True)
    monkeypatch.setattr(settings, "feishu_workbook_enabled", True)

    pin_client = _FakePinClient()
    pin_projector = PinProjector(pin_client)

    try:
        # 1. 通过 activate_approved_plan 生效新方案 -> 应入队 pin_refresh（trigger=plan_activated）
        profile = _sample_profile()
        policy, _ = build_goal_policy(profile)
        workout_plan = _sample_workout_plan(weekdays=(1, 3, 5))
        diet_plan = DietPlan(
            target_calories=2000.0,
            actual_calories=2000.0,
            protein_g=140.0,
            carbs_g=200.0,
            fat_g=60.0,
            meals=[],
        )
        thread_id = f"thr_pin_{suffix}"
        async with AsyncSessionLocal() as session:
            await get_or_create_thread_run(
                session,
                thread_id=thread_id,
                owner_user_id=user_id,
                is_sandbox=True,
            )
            _ver, plan = await activate_approved_plan(
                session,
                thread_id=thread_id,
                user_id=user_id,
                expected_version=0,
                approved=True,
                state_values={
                    "user_profile": profile,
                    "goal_policy": policy,
                    "workout_plan": workout_plan,
                    "diet_plan": diet_plan,
                    "bmr": 1680.0,
                    "tdee_target": 2000.0,
                },
            )
            assert plan is not None
            await session.commit()

        async with AsyncSessionLocal() as session:
            pin_job = (
                await session.execute(
                    select(AsyncJob).where(AsyncJob.dedupe_key == f"pin_refresh:{user_id}")
                )
            ).scalar_one_or_none()
            assert pin_job is not None
            assert pin_job.payload.get("trigger") == "plan_activated"

        # 清理刚入队的 pin_refresh，随后测试日级调课不得触发 pin_refresh
        async with AsyncSessionLocal() as session:
            await session.execute(
                delete(AsyncJob).where(AsyncJob.dedupe_key == f"pin_refresh:{user_id}")
            )
            await session.commit()

        # 2. 日级调课 -> 入队日历与训练本，但绝不入队 pin_refresh
        async with AsyncSessionLocal() as session:
            await update_active_plan_with_optimistic_lock(
                session,
                plan_id=plan.id,
                user_id=user_id,
                expected_version=1,
                workout_plan=_sample_workout_plan(weekdays=(1, 3, 5), sets=2).model_dump(
                    mode="json"
                ),
            )
            await session.commit()

        async with AsyncSessionLocal() as session:
            daily_pin_job = (
                await session.execute(
                    select(AsyncJob).where(AsyncJob.dedupe_key == f"pin_refresh:{user_id}")
                )
            ).scalar_one_or_none()
            assert daily_pin_job is None
            daily_cal_job = (
                await session.execute(
                    select(AsyncJob).where(AsyncJob.dedupe_key == f"calendar_sync_plan:{user_id}")
                )
            ).scalar_one_or_none()
            assert daily_cal_job is not None

        # 3. 执行第 1 次置顶（2026-W19, v2）-> 发送并置顶 msg_1，同周同版本重复执行幂等跳过
        async with AsyncSessionLocal() as session:
            did_pin_1 = await pin_projector.refresh_weekly_pin(
                session, user_id, trigger="plan_activated", today_override=today
            )
        assert did_pin_1 is True
        assert pin_client.pinned == ["om_pin_1"]
        assert pin_client.unpinned == []
        assert "本周训练课表" in pin_client.sent_cards[0][2].title

        async with AsyncSessionLocal() as session:
            did_pin_dup = await pin_projector.refresh_weekly_pin(
                session, user_id, trigger="monday_weekly", today_override=today
            )
        assert did_pin_dup is False
        assert len(pin_client.pinned) == 1

        # 4. 下一周周一（2026-05-11, 2026-W20）触发 -> 发送 msg_2、置顶 msg_2、取消置顶旧 msg_1
        next_monday = today + timedelta(days=7)
        async with AsyncSessionLocal() as session:
            did_pin_2 = await pin_projector.refresh_weekly_pin(
                session, user_id, trigger="monday_weekly", today_override=next_monday
            )
        assert did_pin_2 is True
        assert pin_client.pinned == ["om_pin_1", "om_pin_2"]
        assert pin_client.unpinned == ["om_pin_1"]

        async with AsyncSessionLocal() as session:
            pin_map = (
                await session.execute(
                    select(ProjectionMap).where(
                        ProjectionMap.user_id == user_id,
                        ProjectionMap.target == TARGET_PIN,
                    )
                )
            ).scalar_one()
            assert pin_map.target_id == "om_pin_2"
    finally:
        await _cleanup_m2b_user(user_id)


# =============================================================================
# 3. 能力不可用降级：日历/置顶各自优雅降级、说明卡只发一次、训练本不受影响、「重新同步日历」恢复
# =============================================================================


async def test_m2b_capability_degradation_and_calendar_resync_recovery() -> None:
    suffix = uuid4().hex[:8]
    open_id = f"ou_deg_{suffix}"
    user_id = f"feishu_{open_id}"
    today = date(2026, 5, 4)  # 周一
    resync_msg_id = f"om_resync_{suffix}"

    cal_notices: list[CoachCard] = []

    async def _cal_notifier(target_open_id: str, card: CoachCard) -> str:
        cal_notices.append(card)
        return f"om_cal_notice_{len(cal_notices)}"

    cal_client = _FakeCalendarClient()
    cal_client.unavailable_error = CapabilityUnavailable("calendar", "missing scope", code=99991672)
    cal_projector = CalendarProjector(cal_client, notifier=_cal_notifier)

    pin_client = _FakePinClient()
    pin_client.unavailable_error = CapabilityUnavailable("pin", "p2p pin unsupported", code=230006)
    pin_projector = PinProjector(pin_client)

    bitable_client = _FakeBitableClient()
    wb_projector = WorkbookProjector(bitable_client)

    try:
        await _seed_user_plan(user_id, weekdays=(1, 3, 5))

        # 1. 日历遇到 CapabilityUnavailable -> 标记不可用 + 说明卡只发一次 + 后续直接跳过
        async with AsyncSessionLocal() as session:
            await cal_projector.sync_plan(session, user_id, today_override=today)
            await session.commit()

        assert len(cal_notices) == 1
        assert "重新同步日历" in cal_notices[0].markdown_body
        async with AsyncSessionLocal() as session:
            cap_row = (
                await session.execute(
                    select(ProjectionMap).where(
                        ProjectionMap.user_id == user_id,
                        ProjectionMap.entity_type == ENTITY_TYPE_CAPABILITY,
                        ProjectionMap.entity_id == "calendar",
                        ProjectionMap.target == TARGET_CAPABILITY,
                    )
                )
            ).scalar_one()
            assert cap_row.target_id == STATUS_UNAVAILABLE

        # 再次调用日历同步：直接跳过，不触发 API、不重复发说明卡
        cal_client.unavailable_error = None
        async with AsyncSessionLocal() as session:
            await cal_projector.sync_plan(session, user_id, today_override=today)
            await session.commit()
        assert cal_client.create_calendar_calls == 0
        assert len(cal_notices) == 1

        # 训练本投影完全不受日历/置顶降级影响
        async with AsyncSessionLocal() as session:
            await wb_projector.sync_plan(session, user_id, today_override=today)
            await session.commit()
        assert bitable_client.create_app_calls == 1

        # 2. 用户发送「重新同步日历」-> 清除不可用标记并入队，随后同步恢复成功
        class _ResyncAdapter(FeishuChannelAdapter):
            def __init__(self) -> None:
                self.app_id = "cli_resync"
                self._app_secret = "sec_resync"
                self.owner_open_id = open_id
                self.is_sandbox = True
                self.sent_cards: list[tuple[str, str, CoachCard]] = []
                self.updated_cards: list[tuple[str, CoachCard]] = []

            async def send_card(self, target_id: str, card: CoachCard) -> str | None:
                mid = f"om_rs_{len(self.sent_cards) + 1}"
                self.sent_cards.append((target_id, mid, card))
                return mid

            async def update_card(self, message_id: str, card: CoachCard) -> bool:
                self.updated_cards.append((message_id, card))
                return True

        adapter = _ResyncAdapter()
        await adapter.handle_feishu_message_async(
            open_id=open_id,
            message_id=resync_msg_id,
            text="重新同步日历",
        )
        assert "已触发重新同步日历" in adapter.updated_cards[-1][1].title

        # 通过 OutboxWorker 执行刚入队的 calendar_sync_plan，验证日历恢复成功
        worker = OutboxWorker(enable_daily_scheduler=False)
        register_calendar_handlers(worker, cal_projector)
        assert await worker.process_one() is True
        assert cal_client.create_calendar_calls == 1
        assert cal_client.create_event_calls == 6
        async with AsyncSessionLocal() as session:
            cal_map = (
                await session.execute(
                    select(ProjectionMap).where(
                        ProjectionMap.user_id == user_id,
                        ProjectionMap.target == TARGET_CALENDAR,
                    )
                )
            ).scalar_one_or_none()
            assert cal_map is not None

        # 3. 置顶遇到 CapabilityUnavailable -> 标记不可用 + 说明卡只发一次
        async with AsyncSessionLocal() as session:
            await pin_projector.refresh_weekly_pin(
                session, user_id, trigger="plan_activated", today_override=today
            )
        # 1 张周课表 + 1 张降级说明卡
        assert len(pin_client.sent_cards) == 2
        assert "每周一推送本周课表" in pin_client.sent_cards[1][2].title
        assert "每周一" in pin_client.sent_cards[1][2].markdown_body
        assert pin_client.pinned == []

        # 降级后：方案生效不额外发卡；下周一（monday_weekly）只发不置顶且不再发说明卡
        next_monday = today + timedelta(days=7)
        async with AsyncSessionLocal() as session:
            skipped = await pin_projector.refresh_weekly_pin(
                session, user_id, trigger="plan_activated", today_override=next_monday
            )
        assert skipped is False
        assert len(pin_client.sent_cards) == 2

        async with AsyncSessionLocal() as session:
            degraded_sent = await pin_projector.refresh_weekly_pin(
                session, user_id, trigger="monday_weekly", today_override=next_monday
            )
        assert degraded_sent is True
        assert len(pin_client.sent_cards) == 3  # 只发了本周课表，未再发说明卡
        assert pin_client.pinned == []
    finally:
        await _cleanup_m2b_user(user_id, extra_idempotency_keys=[f"feishu_msg:{resync_msg_id}"])


# =============================================================================
# 4. 日级调度优化：多时区下一次触发点计算、触发前零查询、到点入队 sync/calendar/prune/周一 pin
# =============================================================================


async def test_m2b_trigger_point_scheduler_multi_timezone_idle_and_monday_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "feishu_calendar_enabled", True)
    monkeypatch.setattr(settings, "feishu_pin_enabled", True)

    # 1. 纯算法测试：两个不同时区用户（Asia/Shanghai UTC+8 与 America/Los_Angeles UTC-7）
    # 当前 UTC 为 2026-05-03 15:00Z（周日）：
    # - Shanghai 当地为周日 23:00 -> 下一个触发点是周一 00:05 CST = 2026-05-03 16:05Z
    # - LA 当地为周日 08:00 PDT -> 下一个触发点是周一 00:05 PDT = 2026-05-04 07:05Z
    now_sun_utc = datetime(2026, 5, 3, 15, 0, tzinfo=UTC)
    cache = {
        "feishu_sh": ("Asia/Shanghai", True, True),
        "feishu_la": ("America/Los_Angeles", True, True),
    }
    first_trigger = compute_next_daily_trigger_utc(cache, now_sun_utc, include_monday_pin=True)
    assert first_trigger == datetime(2026, 5, 3, 16, 5, tzinfo=UTC)

    # 推进至 2026-05-03 23:30Z（Shanghai 已是周一 07:30 CST，LA 是周日 16:30 PDT）：
    # - Shanghai 的下一个触发点为周一 08:00 CST = 2026-05-04 00:00Z
    # - LA 的下一个触发点为周一 00:05 PDT = 2026-05-04 07:05Z
    now_mon_early_utc = datetime(2026, 5, 3, 23, 30, tzinfo=UTC)
    second_trigger = compute_next_daily_trigger_utc(
        cache, now_mon_early_utc, include_monday_pin=True
    )
    assert second_trigger == datetime(2026, 5, 4, 0, 0, tzinfo=UTC)

    # 2. 真库验证：空闲时在触发点之前零查询，到达周一 08:00 触发点后正确入队 sync/cal/prune/pin
    suffix = uuid4().hex[:8]
    uid_sh = f"feishu_ou_sch_{suffix}"
    fake_now = datetime(2026, 5, 3, 23, 30, tzinfo=UTC)  # 周一 07:30 CST（尚未到 08:00）
    claim_calls = 0
    daily_calls = 0

    class _ClockWorker(OutboxWorker):
        async def claim_next_job(self, session: Any, *, now: datetime | None = None) -> Any:
            nonlocal claim_calls
            claim_calls += 1
            return await super().claim_next_job(session, now=now)

        async def enqueue_daily_workbook_jobs(self, *, now_utc: datetime | None = None) -> int:
            nonlocal daily_calls
            daily_calls += 1
            return await super().enqueue_daily_workbook_jobs(now_utc=now_utc)

    try:
        await _seed_user_plan(uid_sh, tz="Asia/Shanghai")
        async with AsyncSessionLocal() as session:
            await upsert_feishu_workbook(
                session,
                user_id=uid_sh,
                app_token=f"bascn_sch_{suffix}",
                url=f"https://feishu.cn/base/bascn_sch_{suffix}",
                table_ids={"workout": "tbl_w", "body": "tbl_b", "diet": "tbl_d"},
            )
            await session.commit()

        worker = _ClockWorker(
            max_idle_seconds=3600,
            enable_daily_scheduler=True,
            clock=lambda: fake_now,
        )
        register_workbook_handlers(worker, WorkbookProjector(_FakeBitableClient()))
        register_calendar_handlers(worker, CalendarProjector(_FakeCalendarClient()))
        register_pin_handlers(worker, PinProjector(_FakePinClient()))

        # 07:30 CST 排空（已过 00:05 会入队 sync/cal/prune，但未到 08:00 不入队 pin）
        enq_0730 = await worker.enqueue_daily_workbook_jobs(now_utc=fake_now)
        assert enq_0730 >= 3
        async with AsyncSessionLocal() as session:
            pin_before_0800 = (
                await session.execute(
                    select(AsyncJob).where(AsyncJob.dedupe_key == f"pin_refresh:{uid_sh}")
                )
            ).scalar_one_or_none()
            assert pin_before_0800 is None

        # 验证空闲窗口内（触发点在 30 分钟后的 08:00）启动 Worker 不会反复轮询查询
        await worker.refresh_user_timezone_cache(now_utc=fake_now)
        sleep_secs = await worker.compute_idle_sleep_seconds(now=fake_now)
        assert sleep_secs <= 1800.0 + 1.0  # 距离 08:00 CST 为 30 分钟

        # 启动后等待 0.2s：因为已加载缓存且未到触发点，不会产生额外调度或轮询
        async with AsyncSessionLocal() as session:
            await session.execute(delete(AsyncJob).where(AsyncJob.dedupe_key.like(f"%:{uid_sh}%")))
            await session.commit()
        daily_before_idle = daily_calls
        claim_before_idle = claim_calls
        worker.start()
        await asyncio.sleep(0.2)
        claims_after_first = claim_calls
        assert daily_calls == daily_before_idle
        await asyncio.sleep(0.2)
        assert claim_calls == claims_after_first  # 触发点之前零额外领取查询
        assert claim_calls >= claim_before_idle + 1
        await worker.stop()

        # 3. 推进时间至周一 08:01 CST（2026-05-04 00:01Z）-> 触发周一 pin_refresh 入队
        mon_0801_utc = datetime(2026, 5, 4, 0, 1, tzinfo=UTC)
        enq_0801 = await worker.enqueue_daily_workbook_jobs(now_utc=mon_0801_utc)
        assert enq_0801 >= 1
        async with AsyncSessionLocal() as session:
            pin_after_0800 = (
                await session.execute(
                    select(AsyncJob).where(AsyncJob.dedupe_key == f"pin_refresh:{uid_sh}")
                )
            ).scalar_one_or_none()
            assert pin_after_0800 is not None
            assert pin_after_0800.payload.get("trigger") == "monday_weekly"
    finally:
        await _cleanup_m2b_user(uid_sh)


# =============================================================================
# 5. 配置开关：FEISHU_CALENDAR_ENABLED / FEISHU_PIN_ENABLED 关闭时不入队
# =============================================================================


async def test_m2b_calendar_and_pin_feature_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    suffix = uuid4().hex[:8]
    user_id = f"feishu_ou_flg_{suffix}"
    thread_id = f"thr_flg_{suffix}"
    monkeypatch.setattr(settings, "feishu_enable_ws", True)
    monkeypatch.setattr(settings, "feishu_workbook_enabled", True)
    monkeypatch.setattr(settings, "feishu_calendar_enabled", False)
    monkeypatch.setattr(settings, "feishu_pin_enabled", False)

    try:
        profile = _sample_profile()
        policy, _ = build_goal_policy(profile)
        workout_plan = _sample_workout_plan(weekdays=(1, 3, 5))
        diet_plan = DietPlan(
            target_calories=2000.0,
            actual_calories=2000.0,
            protein_g=140.0,
            carbs_g=200.0,
            fat_g=60.0,
            meals=[],
        )
        async with AsyncSessionLocal() as session:
            await get_or_create_thread_run(
                session,
                thread_id=thread_id,
                owner_user_id=user_id,
                is_sandbox=True,
            )
            await activate_approved_plan(
                session,
                thread_id=thread_id,
                user_id=user_id,
                expected_version=0,
                approved=True,
                state_values={
                    "user_profile": profile,
                    "goal_policy": policy,
                    "workout_plan": workout_plan,
                    "diet_plan": diet_plan,
                    "bmr": 1680.0,
                    "tdee_target": 2000.0,
                },
            )
            await session.commit()

        async with AsyncSessionLocal() as session:
            jobs = list(
                (
                    await session.execute(
                        select(AsyncJob).where(AsyncJob.dedupe_key.like(f"%:{user_id}%"))
                    )
                )
                .scalars()
                .all()
            )
            job_types = {j.job_type for j in jobs}
            assert "workbook_sync_plan" in job_types
            assert "calendar_sync_plan" not in job_types
            assert "pin_refresh" not in job_types
    finally:
        await _cleanup_m2b_user(user_id)


# =============================================================================
# 6. 第 1 轮返工回归：置顶瞬时重试不重复发卡 + 错误码判定精度 + 删后重建日程新幂等键
# =============================================================================


async def test_m2b_pin_retry_after_transient_error_does_not_resend_card() -> None:
    suffix = uuid4().hex[:8]
    user_id = f"feishu_ou_pinretry_{suffix}"
    today = date(2026, 5, 4)

    pin_client = _FakePinClient()
    pin_client.transient_pin_failures_remaining = 1
    pin_projector = PinProjector(pin_client)

    try:
        await _seed_user_plan(user_id, weekdays=(1, 3, 5))
        async with AsyncSessionLocal() as session:
            await enqueue_projection(
                session,
                job_type="pin_refresh",
                entity_ref={
                    "user_id": user_id,
                    "entity_type": "weekly_plan",
                    "entity_id": "v1",
                    "trigger": "plan_activated",
                },
                dedupe_key=f"pin_refresh:{user_id}",
            )
            await session.commit()

        async def _pin_fixed_today(s: Any, payload: dict[str, Any]) -> None:
            await pin_projector.refresh_weekly_pin(
                s,
                str(payload["user_id"]),
                trigger=str(payload.get("trigger") or "plan_activated"),
                today_override=today,
            )

        worker = OutboxWorker(
            handlers={"pin_refresh": _pin_fixed_today},
            base_backoff_seconds=5,
            enable_daily_scheduler=False,
        )

        # 第 1 次：send_card 成功并落库 pin_sent，随后 pin_message 抛 ConnectionError -> 退避重试
        t0 = datetime.now(UTC) + timedelta(seconds=1)
        assert await worker.process_one(now=t0) is True
        assert len(pin_client.sent_cards) == 1
        assert pin_client.pinned == []

        # 第 2 次重试：复用已发 message_id 完成置顶，send_card 总调用次数仍严格为 1
        assert await worker.process_one(now=t0 + timedelta(seconds=10)) is True
        assert len(pin_client.sent_cards) == 1
        assert pin_client.pinned == [pin_client.sent_cards[0][1]]

        # 校验错误码精准判定：99991663 / 190002 / 宽泛 forbidden 不得误判为能力不可用
        assert is_capability_unavailable_error(99991663, "invalid access token") is False
        assert is_capability_unavailable_error(190002, "invalid parameters in request") is False
        assert is_capability_unavailable_error(500, "gateway forbidden") is False
        assert is_capability_unavailable_error(99991672, "Access denied") is True
        assert is_capability_unavailable_error(230006, "Bot ability is not activated") is True
        assert is_capability_unavailable_error(191002, "no calendar access_role") is True
    finally:
        await _cleanup_m2b_user(user_id)
